"""Ações do painel sobre as contas: trocar de hunt, trocar poção/bola e o catálogo do mapa.

Tudo exige login no painel (ou o TELEMETRY_TOKEN), como em admin_api.py. Os comandos usam só frames
já confirmados do protocolo: `hunt.select` (docs/02) e `auto.set` (docs/04).
"""
from __future__ import annotations

import asyncio
import json
import time
from dataclasses import replace
from typing import TYPE_CHECKING, Any, Literal

from fastapi import FastAPI, Query, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field, StrictInt

import idempotency
from auth import Auth
from connection import (
    BICYCLE_CONFIRM_TIMEOUT_S,
    GYM_CONFIRM_TIMEOUT_S,
    HATCHERY_CONFIRM_TIMEOUT_S,
    HATCHERY_EGG_ITEMS,
    TIPOS_GINASIO_SET,
    AccountConnection,
    _validate_gym_team,
)
from evolution import evolution_info
from game_data import BALL_NAMES
from shop import BUYABLE_BALL_IDS, KNOWN_POTION_IDS
from store import Store

if TYPE_CHECKING:
    from manager import AccountManager

SITE = "https://pokeidle.io"
HUNT_CONFIRM_TIMEOUT_S = 6.0   # o jogo confirma a troca com batalha.ev[].k == "hunt"
PASS_CLAIM_TIMEOUT_S = 6.0      # o jogo confirma o resgate do passe com {"t": "passe", "resgate": ...}
EVOLVE_CONFIRM_TIMEOUT_S = 6.0  # o jogo confirma com batalha.ev[].k == "evolucao" ou update de speciesId
# Loja em diamante: allow-list fechada (só o que foi aprovado) e confirmação pelo `estado` que o servidor manda.
LOJA_BUY_ALLOW = frozenset({"vip30", "atrasados"})
LOJA_BUY_TIMEOUT_S = 15.0


class HuntIn(BaseModel):
    slug: str


class OutlandTierIn(BaseModel):
    tier: int


class EvolveIn(BaseModel):
    pokemon_id: int = Field(ge=1)
    target_species_id: int | None = Field(None, ge=1)


class HatcheryPlaceIn(BaseModel):
    slot: StrictInt = Field(ge=0, le=5)
    ovo: Literal["p2", "p3", "p4", "shiny"]


class BicycleEquipIn(BaseModel):
    bicicleta_id: StrictInt | None = Field(ge=1)


class GymSaveIn(BaseModel):
    tipo: str
    pokemon_ids: list[Any]
    casas: dict[str, Any] | None = None


class GymChallengeIn(BaseModel):
    tipo: str


class EquipIn(BaseModel):
    kind: Literal["ball", "potion"]
    id: int


class LojaBuyIn(BaseModel):
    """Compra de produto da loja em diamante (`loja.comprar`, frame do próprio cliente).

    `max_diamonds` é obrigatório: a rota nunca gasta mais do que quem chamou declarou.
    `preco_visto` é o valor que o cliente do jogo mostra no card (o `atrasados` é
    prorrateado; o servidor confere). A rota **não calcula preço** — só compara com o teto.
    """
    id: str = Field(min_length=1, max_length=64)
    max_diamonds: int = Field(ge=0, le=100_000)
    preco_visto: int | None = Field(None, ge=0, le=100_000)


def hunt_catalog(conn: AccountConnection) -> list[dict]:
    """`welcome.hunts` da conta, só com os campos que o mapa usa."""
    out = []
    for h in conn.hunts:
        if not isinstance(h, dict) or not h.get("slug"):
            continue
        out.append({
            "slug": h["slug"], "nome": h.get("nome") or h["slug"], "area": h.get("area") or "kanto",
            "nivel": h.get("nivel") or 0, "regiao": h.get("regiao"), "pixel": h.get("pixel"),
            "looktype": h.get("looktype"), "totalSpawns": h.get("totalSpawns") or 0,
            "especies": [{"pokeId": e.get("pokeId"), "nome": e.get("nome"), "pontos": e.get("pontos", 0)}
                         for e in h.get("especies") or [] if isinstance(e, dict)],
        })
    return out


# Variantes Outland (#2001+): o nome é "<prefixo> <espécie base>" e elas herdam o sprite da base.
OUTLAND_MIN, OUTLAND_MAX = 2001, 2059
OUTLAND_LEGACY_MIN, OUTLAND_LEGACY_MAX = 10501, 10548   # faixa antiga do espelho: normaliza para 2001+
ORRE_MIN, ORRE_MAX = 13000, 14000                        # clones de Orre (#13000 + dex): sprite do nacional
OUTLAND_PREFIXES = (
    "Brave ", "Tribal ", "Ancient ", "War ", "Furious ", "Charged ", "Magnetic ", "Evil ", "Freezing ", "Psy ",
    "Heavy ", "Milch-", "Roll ", "Hard ", "Brute ", "Enraged ", "Dark ", "Trickmaster ", "Banshee ",
    "Taekwondo ", "Enigmatic ", "Magma ", "Toxic ",
)
CATALOG_FILES = ("creatures.json", "creatures-novos.json", "creatures-outland-novos.json", "creatures-formas.json")


def merge_creatures(parts: list[dict], lab: dict | None = None) -> list[dict]:
    """Junta os arquivos de espécies do jogo como o cliente oficial faz: lista única, normaliza o Outland antigo,
    aplica os looktypes do lab e faz Orre e Outland herdarem o sprite da espécie base. Devolve as espécies completas."""
    creatures: list[dict] = []
    for p in parts:
        creatures.extend(c for c in (p or {}).get("creatures", []) if isinstance(c, dict) and c.get("pokeId") is not None)
    creatures = [dict(c) for c in creatures]
    for c in creatures:
        if OUTLAND_LEGACY_MIN <= int(c["pokeId"]) < OUTLAND_LEGACY_MAX:
            c["pokeId"] = int(c["pokeId"]) - (OUTLAND_LEGACY_MIN - OUTLAND_MIN)
    by_id: dict[int, dict] = {}
    for c in creatures:
        by_id.setdefault(int(c["pokeId"]), c)
    for patch in (lab or {}).get("patches", []):
        c = by_id.get(patch.get("pokeId"))
        if c is not None and patch.get("looktype"):
            c["looktype"] = patch["looktype"]
    by_name = {str(c.get("name", "")).lower(): c for c in creatures if int(c["pokeId"]) <= 1025}
    for c in creatures:
        pid = int(c["pokeId"])
        base = None
        if ORRE_MIN <= pid < ORRE_MAX:
            base = by_id.get(pid - ORRE_MIN)
        elif OUTLAND_MIN <= pid < OUTLAND_MAX:
            name = str(c.get("name", "")).strip()
            for pre in OUTLAND_PREFIXES:
                if name.startswith(pre):
                    name = name[len(pre):]
                    break
            base = by_name.get(name.lower())
        if base is not None and (base.get("looktype") or 0) > 1:
            c["looktype"] = base["looktype"]
    return creatures


def merge_catalog(parts: list[dict], lab: dict | None = None) -> dict:
    """O mesmo catálogo, no formato compacto que o navegador baixa."""
    return compact_creatures({"creatures": merge_creatures(parts, lab)})


CATALOG_TTL_S = 3600
_catalog: dict = {}


async def load_catalog() -> dict | None:
    """Baixa (cache de 1 h) os arquivos de espécies do jogo. Devolve {"compact": {...}, "full": {pokeId: espécie}}
    ou None se o site não respondeu e não há cópia anterior."""
    if _catalog.get("exp", 0) > time.time():
        return _catalog
    import aiohttp

    async def fetch(s, name: str):
        try:
            async with s.get(f"{SITE}/assets/{name}") as resp:
                return json.loads(await resp.text()) if resp.status == 200 else None
        except (aiohttp.ClientError, asyncio.TimeoutError, ValueError):
            return None  # arquivo opcional: o catálogo fica só com o que veio

    async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=30)) as s:
        *parts, lab = await asyncio.gather(*(fetch(s, n) for n in (*CATALOG_FILES, "creatures-sprites-lab.json")))
    if not parts[0]:
        return _catalog or None
    full = merge_creatures(parts, lab)
    _catalog.update(exp=time.time() + CATALOG_TTL_S, compact=compact_creatures({"creatures": full}),
                    detail=compact_creatures({"creatures": full}, detail=True),
                    full={int(c["pokeId"]): c for c in full})
    return _catalog


def compact_creatures(raw: dict, *, detail: bool = False) -> dict:
    """creatures.json do jogo -> {pokeId: {n: nome, t: [tipos], l: [nomes de loot], lk: looktype}} (leve para o navegador).
    Com `detail=True`, acrescenta `xp`, `npc` e `loot` detalhado (`[{n, c, min, max}]`)."""
    out: dict[str, dict] = {}
    for c in raw.get("creatures", []):
        if not isinstance(c, dict) or c.get("pokeId") is None:
            continue
        types = [t for t in (c.get("type1"), c.get("type2")) if t]
        raw_loot = [l for l in c.get("loot") or [] if isinstance(l, dict) and l.get("name")]
        loot = [l.get("name") for l in raw_loot]
        row = {"n": c.get("name"), "t": types, "l": loot, "lk": c.get("looktype")}
        if detail:
            row["xp"] = c.get("experience")
            row["npc"] = c.get("priceNpc")
            row["loot"] = [
                {
                    "n": l["name"],
                    "c": l.get("chance", 0),
                    "min": l.get("minCount", 1),
                    "max": l.get("maxCount", 1),
                }
                for l in raw_loot
            ]
        out[str(c["pokeId"])] = row
    return out


def register_action_routes(app: FastAPI, manager: "AccountManager", store: Store, auth: Auth) -> None:
    def guard(request: Request, tok: str | None):
        return auth.guard(request, tok)

    def conn_of(acc_id: int) -> AccountConnection | None:
        return manager.get(acc_id)

    @app.get("/api/hunts")
    async def hunts(request: Request, tok: str | None = Query(None, alias="token"), account: str | None = None):
        if (r := guard(request, tok)):
            return r
        conns = manager.connections()
        pick = next((c for c in conns if f"acc{c.acc.index}" == account), None) if account else None
        pick = pick or next((c for c in conns if c.hunts), None)
        if pick is None:
            return {"account": None, "level": 0, "current": None, "hunts": []}
        s = pick.hunt.session
        return {"account": f"acc{pick.acc.index}", "level": pick.estado.get("level") or 0,
                "current": s.slug if s else pick.estado.get("huntSlug"), "hunts": hunt_catalog(pick),
                "outland": {"tiers": pick.outland_tiers, "tier": pick.outland_tier()["tier"]}}

    @app.get("/api/creatures")
    async def creatures(request: Request, tok: str | None = Query(None, alias="token"), detail: bool = False):
        """creatures.json do jogo (tipos e loot), com cache de 1h: o site não envia CORS."""
        if (r := guard(request, tok)):
            return r
        cat = await load_catalog()
        if cat is None:
            return JSONResponse({"error": "não consegui baixar os dados do jogo"}, status_code=502)
        if detail:
            payload = cat.get("detail")
            if payload is None:
                payload = compact_creatures({"creatures": list((cat.get("full") or {}).values())}, detail=True)
            return JSONResponse(payload, headers={"Cache-Control": "max-age=3600"})
        return JSONResponse(cat["compact"], headers={"Cache-Control": "max-age=3600"})

    @app.post("/api/accounts/{acc_id}/hunt")
    async def select_hunt(acc_id: int, body: HuntIn, request: Request, tok: str | None = Query(None, alias="token")):
        if (r := guard(request, tok)):
            return r

        async def _run():
            conn = conn_of(acc_id)
            if conn is None:
                return JSONResponse({"error": "conta não encontrada ou desligada"}, status_code=404)
            if not conn.can_send:
                return JSONResponse({"error": "A conta está offline."}, status_code=409)
            if body.slug not in {h.get("slug") for h in conn.hunts if isinstance(h, dict)}:
                return JSONResponse({"error": "Hunt desconhecida para esta conta."}, status_code=400)
            # Em combate o jogo recusa a troca: entra na fila e o bot troca sozinho quando a trava acabar.
            wait = conn.combat_lock_ms()
            if wait > 0:
                conn.queue_hunt(body.slug)
                return {"ok": True, "confirmed": False, "queued": True, "waitMs": wait, "slug": body.slug}
            conn.queue_hunt(None)  # um pedido novo sem trava substitui qualquer fila antiga
            await conn.hunt.select_hunt(body.slug)
            # O envio não prova nada: quem confirma é o evento `hunt` do jogo (recusa em combate/nível não responde).
            for _ in range(int(HUNT_CONFIRM_TIMEOUT_S / 0.25)):
                await asyncio.sleep(0.25)
                s = conn.hunt.session
                if s is not None and s.slug == body.slug:
                    return {"ok": True, "confirmed": True, "slug": body.slug}
            return {"ok": True, "confirmed": False, "slug": body.slug}

        return await idempotency.execute(request, store, acc_id, _run, required=False)

    @app.post("/api/accounts/{acc_id}/outland-tier")
    async def select_outland_tier(acc_id: int, body: OutlandTierIn, request: Request,
                                  tok: str | None = Query(None, alias="token")):
        """Troca o nível de Outland da conta (como o seletor do mapa do jogo)."""
        if (r := guard(request, tok)):
            return r

        async def _run():
            conn = conn_of(acc_id)
            if conn is None:
                return JSONResponse({"error": "conta não encontrada ou desligada"}, status_code=404)
            if not conn.can_send:
                return JSONResponse({"error": "A conta está offline."}, status_code=409)
            tier = next((t for t in conn.outland_tiers if t["tier"] == body.tier), None)
            if tier is None:
                return JSONResponse({"error": "Nível de Outland desconhecido."}, status_code=400)
            level = conn.estado.get("level") or 0
            if level < tier["nivel"]:
                return JSONResponse({"error": f"{tier['rotulo']} pede nível {tier['nivel']} de treinador."}, status_code=400)
            await conn.hunt.select_outland_tier(tier["tier"])
            for _ in range(int(HUNT_CONFIRM_TIMEOUT_S / 0.25)):      # quem confirma é o `estado.outlandTier` do jogo
                await asyncio.sleep(0.25)
                if conn.outland_tier()["tier"] == tier["tier"] and conn.estado.get("outlandTier") == tier["tier"]:
                    return {"ok": True, "confirmed": True, "tier": tier["tier"]}
            return {"ok": True, "confirmed": False, "tier": tier["tier"]}

        return await idempotency.execute(request, store, acc_id, _run, required=False)

    @app.post("/api/accounts/{acc_id}/pass/claim")
    async def claim_pass(acc_id: int, request: Request, tok: str | None = Query(None, alias="token")):
        """Resgata o dia do Passe de Batalha da conta (o mesmo botão do jogo)."""
        if (r := guard(request, tok)):
            return r

        async def _run():
            conn = conn_of(acc_id)
            if conn is None:
                return JSONResponse({"error": "conta não encontrada ou desligada"}, status_code=404)
            if not conn.can_send:
                return JSONResponse({"error": "A conta está offline."}, status_code=409)
            why = conn.pass_status()
            if why == "nivel":
                return JSONResponse({"error": "O Passe de Batalha libera no nível 10 de treinador."}, status_code=400)
            if why == "ja_resgatado":
                return JSONResponse({"error": "O dia de hoje já foi resgatado. O próximo libera à meia-noite de Brasília."},
                                    status_code=409)
            seq = conn.pass_claim_seq
            await conn.claim_pass()
            for _ in range(int(PASS_CLAIM_TIMEOUT_S / 0.25)):       # quem confirma é a resposta `passe.resgate` do jogo
                await asyncio.sleep(0.25)
                if conn.pass_claim_seq != seq:
                    return {"ok": True, "confirmed": True, "claim": conn.pass_claim}
            return {"ok": True, "confirmed": False, "claim": None}

        return await idempotency.execute(request, store, acc_id, _run, required=False)

    @app.post("/api/accounts/{acc_id}/pokemon/evolve")
    async def evolve_pokemon(acc_id: int, body: EvolveIn, request: Request,
                             tok: str | None = Query(None, alias="token")):
        """Evolui um Pokémon da conta (`pokemon.evoluir`, sem gasto de 💎/dinheiro)."""
        if (r := guard(request, tok)):
            return r

        async def _run():
            conn = conn_of(acc_id)
            if conn is None:
                return JSONResponse({"error": "conta não encontrada ou desligada"}, status_code=404)
            if not conn.can_send:
                return JSONResponse({"error": "A conta está offline."}, status_code=409)
            pokemons = conn.estado.get("pokemons") or []
            pk = next((p for p in pokemons if isinstance(p, dict) and p.get("id") == body.pokemon_id), None)
            if pk is None:
                return JSONResponse({"error": "Pokémon não encontrado nesta conta."}, status_code=404)
            cat = await load_catalog()
            if cat is None:
                return JSONResponse({"error": "não consegui carregar o catálogo de espécies"}, status_code=502)
            evo = evolution_info(
                pk, cat["full"],
                items=conn.estado.get("items"),
                pedras_evolucao=conn.pedras_evolucao,
                shiny_stone=conn.shiny_stone,
                shiny_looks=conn.shiny_looks,
            )
            if evo is None or not evo["options"]:
                return JSONResponse({"error": "Este Pokémon não possui evolução disponível."}, status_code=400)
            options = evo["options"]
            if body.target_species_id is not None:
                opt = next((o for o in options if o["speciesId"] == body.target_species_id), None)
                if opt is None:
                    return JSONResponse({"error": "Espécie de destino inválida para este Pokémon."}, status_code=400)
            elif len(options) == 1:
                opt = options[0]
            else:
                return JSONResponse(
                    {"error": "Evolução ramificada exige target_species_id explícito."},
                    status_code=400,
                )
            if not opt["hasArt"]:
                return JSONResponse({"error": "Espécie de destino sem arte jogável."}, status_code=400)
            if not opt["hasShinyArt"]:
                return JSONResponse({"error": "Espécie de destino sem arte shiny."}, status_code=400)
            if not opt["hasLevel"]:
                return JSONResponse({"error": f"Nível insuficiente: requer nível {opt['level']}."}, status_code=400)
            if not opt["hasStone"]:
                stone_label = opt.get("stoneName") or f"item {opt.get('stoneItemId')}"
                return JSONResponse({"error": f"Pedra de evolução insuficiente: {stone_label}."}, status_code=400)

            before_sp = pk.get("speciesId")
            target_id = int(opt["speciesId"])
            seq = conn.evo_seq
            await conn.evolve_pokemon(body.pokemon_id, target_id)
            steps = max(1, int(EVOLVE_CONFIRM_TIMEOUT_S / 0.25))
            for _ in range(steps):
                await asyncio.sleep(0.25)
                cur = next((p for p in (conn.estado.get("pokemons") or [])
                            if isinstance(p, dict) and p.get("id") == body.pokemon_id), None)
                ev = conn.evo_result if conn.evo_seq != seq else None
                ev_match = isinstance(ev, dict) and ev.get("id") == body.pokemon_id
                sp_match = isinstance(cur, dict) and cur.get("speciesId") == target_id
                if ev_match or sp_match:
                    resolved_species = (
                        cur.get("speciesId") if sp_match and isinstance(cur, dict) else target_id
                    )
                    resolved_name = (
                        (cur.get("nome") if sp_match and isinstance(cur, dict) else None)
                        or (ev.get("nome") if ev_match else None)
                        or opt.get("name")
                    )
                    return {
                        "ok": True,
                        "confirmed": True,
                        "pokemonId": body.pokemon_id,
                        "fromSpeciesId": before_sp,
                        "speciesId": resolved_species,
                        "name": resolved_name,
                        "event": ev if ev_match else None,
                    }
            return {
                "ok": True,
                "confirmed": False,
                "pokemonId": body.pokemon_id,
                "fromSpeciesId": before_sp,
                "speciesId": before_sp,
                "name": pk.get("nome"),
                "event": None,
            }

        return await idempotency.execute(request, store, acc_id, _run, required=False)

    @app.post("/api/accounts/{acc_id}/hatchery/place")
    async def place_hatchery_egg(acc_id: int, body: HatcheryPlaceIn, request: Request,
                                 tok: str | None = Query(None, alias="token")):
        """Incuba um Mystery Egg em slot já liberado da chocadeira (`chocadeira.colocar`, custo 0)."""
        if (r := guard(request, tok)):
            return r

        async def _run():
            conn = conn_of(acc_id)
            if conn is None:
                return JSONResponse(
                    {"error": "conta não encontrada ou desligada", "code": "account_not_found"},
                    status_code=404,
                )
            if not conn.can_send:
                return JSONResponse(
                    {"error": "A conta está offline.", "code": "account_offline"},
                    status_code=409,
                )
            choc = conn.estado.get("chocadeira")
            if not isinstance(choc, dict):
                return JSONResponse(
                    {"error": "Estado da chocadeira indisponível para esta conta.", "code": "chocadeira_unavailable"},
                    status_code=409,
                )
            total = choc.get("total")
            ovos = choc.get("ovos")
            if isinstance(total, bool) or not isinstance(total, int) or total < 1 or not isinstance(ovos, list):
                return JSONResponse(
                    {"error": "Estado da chocadeira inválido para esta conta.", "code": "chocadeira_unavailable"},
                    status_code=409,
                )
            if body.slot >= total:
                return JSONResponse(
                    {
                        "error": f"Slot {body.slot} bloqueado/pago (total liberado: {total}).",
                        "code": "slot_locked",
                        "slot": body.slot,
                        "total": total,
                    },
                    status_code=400,
                )
            for item in ovos:
                if isinstance(item, dict) and not isinstance(item.get("slot"), bool) and item.get("slot") == body.slot:
                    return JSONResponse(
                        {
                            "error": f"Slot {body.slot} da chocadeira já está ocupado.",
                            "code": "slot_occupied",
                            "slot": body.slot,
                        },
                        status_code=409,
                    )
            item_id = HATCHERY_EGG_ITEMS[body.ovo]
            items = conn.estado.get("items")
            raw_qty = items.get(str(item_id), items.get(item_id, 0)) if isinstance(items, dict) else 0
            try:
                qty = int(raw_qty or 0) if not isinstance(raw_qty, bool) else 0
            except (TypeError, ValueError):
                qty = 0
            if qty < 1:
                return JSONResponse(
                    {
                        "error": f"Ovo {body.ovo} indisponível no inventário (item {item_id}).",
                        "code": "egg_unavailable",
                        "ovo": body.ovo,
                        "itemId": item_id,
                    },
                    status_code=400,
                )

            res = await conn.place_egg(body.slot, body.ovo, timeout=HATCHERY_CONFIRM_TIMEOUT_S)
            return {
                "ok": True,
                "confirmed": bool(res.get("confirmed")),
                "account": f"acc{conn.acc.index}",
                "slot": body.slot,
                "ovo": body.ovo,
                "chocadeira": res.get("chocadeira"),
            }

        return await idempotency.execute(request, store, acc_id, _run, required=False)

    @app.post("/api/accounts/{acc_id}/bicycle/equip")
    async def equip_bicycle(acc_id: int, body: BicycleEquipIn, request: Request,
                            tok: str | None = Query(None, alias="token")):
        """Equipa ou desequipa (`bicicleta_id: null`) uma bicicleta (`bicicleta.equipar`, custo 0)."""
        if (r := guard(request, tok)):
            return r

        async def _run():
            conn = conn_of(acc_id)
            if conn is None:
                return JSONResponse(
                    {"error": "conta não encontrada ou desligada", "code": "account_not_found"},
                    status_code=404,
                )
            if not conn.can_send:
                return JSONResponse(
                    {"error": "A conta está offline.", "code": "account_offline"},
                    status_code=409,
                )
            bike = conn.estado.get("bicicleta")
            if not isinstance(bike, dict):
                return JSONResponse(
                    {"error": "Estado da bicicleta indisponível para esta conta.", "code": "bicycle_unavailable"},
                    status_code=409,
                )
            current_eq = bike.get("equipada")
            if not isinstance(current_eq, bool) and body.bicicleta_id == current_eq:
                return {
                    "ok": True,
                    "confirmed": True,
                    "noop": True,
                    "account": f"acc{conn.acc.index}",
                    "bicicletaId": body.bicicleta_id,
                    "bicicleta": bike,
                }
            if body.bicicleta_id is not None:
                lista = bike.get("lista")
                if not isinstance(lista, list):
                    return JSONResponse(
                        {"error": "Lista de bicicletas indisponível para esta conta.", "code": "bicycle_unavailable"},
                        status_code=409,
                    )
                entry = next(
                    (
                        item for item in lista
                        if isinstance(item, dict)
                        and not isinstance(item.get("id"), bool)
                        and item.get("id") == body.bicicleta_id
                    ),
                    None,
                )
                if entry is None:
                    return JSONResponse(
                        {
                            "error": f"Bicicleta {body.bicicleta_id} não encontrada nesta conta.",
                            "code": "bicycle_not_found",
                            "bicicletaId": body.bicicleta_id,
                        },
                        status_code=404,
                    )
                if entry.get("anunciada"):
                    return JSONResponse(
                        {
                            "error": f"Bicicleta {body.bicicleta_id} está anunciada no mercado.",
                            "code": "bicycle_listed",
                            "bicicletaId": body.bicicleta_id,
                        },
                        status_code=409,
                    )
            troca_libera_em = bike.get("trocaLiberaEm")
            now_ms = conn.server_now_ms()
            if (isinstance(troca_libera_em, (int, float))
                    and not isinstance(troca_libera_em, bool)
                    and troca_libera_em > now_ms):
                return JSONResponse(
                    {
                        "error": "Troca de bicicleta em cooldown.",
                        "code": "bicycle_cooldown",
                        "trocaLiberaEm": int(troca_libera_em),
                        "nowMs": int(now_ms),
                        "waitMs": int(troca_libera_em - now_ms),
                    },
                    status_code=409,
                )

            res = await conn.equip_bicycle(body.bicicleta_id, timeout=BICYCLE_CONFIRM_TIMEOUT_S)
            if res.get("refused"):
                err = res.get("error") if isinstance(res.get("error"), dict) else {}
                return JSONResponse(
                    {
                        "ok": False,
                        "confirmed": False,
                        "refused": True,
                        "code": "bicycle_refused",
                        "error": err.get("msg") or err.get("chave") or "Troca de bicicleta recusada pelo servidor.",
                        "chave": err.get("chave"),
                        "params": err.get("params"),
                        "account": f"acc{conn.acc.index}",
                        "bicicletaId": body.bicicleta_id,
                        "bicicleta": res.get("bicicleta"),
                    },
                    status_code=409,
                )
            return {
                "ok": True,
                "confirmed": bool(res.get("confirmed")),
                "noop": False,
                "account": f"acc{conn.acc.index}",
                "bicicletaId": body.bicicleta_id,
                "event": res.get("event"),
                "bicicleta": res.get("bicicleta"),
            }

        return await idempotency.execute(request, store, acc_id, _run, required=False)

    @app.get("/api/accounts/{acc_id}/gyms/info")
    async def get_gyms_info(acc_id: int, request: Request, tok: str | None = Query(None, alias="token")):
        """Resumo dos 18 ginásios (`ginasio.info`, leitura)."""
        if (r := auth.read_guard(request, tok)):
            return r
        conn = conn_of(acc_id)
        if conn is None:
            return JSONResponse(
                {"error": "conta não encontrada ou desligada", "code": "account_not_found"},
                status_code=404,
            )
        if not conn.can_send:
            return JSONResponse(
                {"error": "A conta está offline.", "code": "account_offline"},
                status_code=409,
            )
        res = await conn.gym_info(timeout=GYM_CONFIRM_TIMEOUT_S)
        if res.get("refused"):
            err = res.get("error") if isinstance(res.get("error"), dict) else {}
            return JSONResponse(
                {
                    "ok": False,
                    "confirmed": False,
                    "refused": True,
                    "code": "gym_refused",
                    "error": err.get("msg") or err.get("chave") or "Consulta de ginásios recusada.",
                    "chave": err.get("chave"),
                    "params": err.get("params"),
                    "account": f"acc{conn.acc.index}",
                },
                status_code=409,
            )
        return {
            "ok": True,
            "confirmed": bool(res.get("confirmed")),
            "account": f"acc{conn.acc.index}",
            "info": res.get("info"),
        }

    @app.get("/api/accounts/{acc_id}/gyms/{tipo}/panel")
    async def get_gym_panel(acc_id: int, tipo: str, request: Request,
                            tok: str | None = Query(None, alias="token")):
        """Painel/ranking de um ginásio específico (`ginasio.painel`, leitura)."""
        if (r := auth.read_guard(request, tok)):
            return r
        if tipo not in TIPOS_GINASIO_SET:
            return JSONResponse(
                {"error": f"Tipo de ginásio inválido: {tipo!r}.", "code": "invalid_gym_type", "tipo": tipo},
                status_code=400,
            )
        conn = conn_of(acc_id)
        if conn is None:
            return JSONResponse(
                {"error": "conta não encontrada ou desligada", "code": "account_not_found"},
                status_code=404,
            )
        if not conn.can_send:
            return JSONResponse(
                {"error": "A conta está offline.", "code": "account_offline"},
                status_code=409,
            )
        res = await conn.gym_panel(tipo, timeout=GYM_CONFIRM_TIMEOUT_S)
        if res.get("refused"):
            err = res.get("error") if isinstance(res.get("error"), dict) else {}
            return JSONResponse(
                {
                    "ok": False,
                    "confirmed": False,
                    "refused": True,
                    "code": "gym_refused",
                    "error": err.get("msg") or err.get("chave") or "Painel de ginásio recusado.",
                    "chave": err.get("chave"),
                    "params": err.get("params"),
                    "account": f"acc{conn.acc.index}",
                    "tipo": tipo,
                },
                status_code=409,
            )
        return {
            "ok": True,
            "confirmed": bool(res.get("confirmed")),
            "account": f"acc{conn.acc.index}",
            "tipo": tipo,
            "painel": res.get("painel"),
        }

    @app.post("/api/accounts/{acc_id}/gyms/save")
    async def save_gym_team(acc_id: int, body: GymSaveIn, request: Request,
                            tok: str | None = Query(None, alias="token")):
        """Salva (ou retira com `[]`) o time de defesa de um ginásio (`ginasio.salvar`, custo 0)."""
        if (r := guard(request, tok)):
            return r

        async def _run():
            if body.tipo not in TIPOS_GINASIO_SET:
                return JSONResponse(
                    {"error": f"Tipo de ginásio inválido: {body.tipo!r}.", "code": "invalid_gym_type", "tipo": body.tipo},
                    status_code=400,
                )
            try:
                clean_ids, clean_casas = _validate_gym_team(body.pokemon_ids, body.casas)
            except ValueError as exc:
                return JSONResponse(
                    {"error": str(exc), "code": "invalid_gym_team"},
                    status_code=400,
                )
            conn = conn_of(acc_id)
            if conn is None:
                return JSONResponse(
                    {"error": "conta não encontrada ou desligada", "code": "account_not_found"},
                    status_code=404,
                )
            if not conn.can_send:
                return JSONResponse(
                    {"error": "A conta está offline.", "code": "account_offline"},
                    status_code=409,
                )
            res = await conn.gym_save(body.tipo, clean_ids, clean_casas, timeout=GYM_CONFIRM_TIMEOUT_S)
            if res.get("refused"):
                err = res.get("error") if isinstance(res.get("error"), dict) else {}
                return JSONResponse(
                    {
                        "ok": False,
                        "confirmed": False,
                        "refused": True,
                        "recusado": bool(res.get("recusado")),
                        "code": "gym_refused",
                        "error": err.get("msg") or err.get("chave") or "Registro de ginásio recusado pelo servidor.",
                        "chave": err.get("chave"),
                        "params": err.get("params"),
                        "account": f"acc{conn.acc.index}",
                        "tipo": body.tipo,
                    },
                    status_code=409,
                )
            return {
                "ok": True,
                "confirmed": bool(res.get("confirmed")),
                "account": f"acc{conn.acc.index}",
                "tipo": body.tipo,
                "pokemonIds": clean_ids,
                "casas": clean_casas,
                "salvo": res.get("salvo"),
            }

        return await idempotency.execute(request, store, acc_id, _run, required=False)

    @app.post("/api/accounts/{acc_id}/gyms/challenge")
    async def challenge_gym(acc_id: int, body: GymChallengeIn, request: Request,
                            tok: str | None = Query(None, alias="token")):
        """Desafia o líder de um ginásio (`ginasio.desafiar`, custo 0)."""
        if (r := guard(request, tok)):
            return r

        async def _run():
            if body.tipo not in TIPOS_GINASIO_SET:
                return JSONResponse(
                    {"error": f"Tipo de ginásio inválido: {body.tipo!r}.", "code": "invalid_gym_type", "tipo": body.tipo},
                    status_code=400,
                )
            conn = conn_of(acc_id)
            if conn is None:
                return JSONResponse(
                    {"error": "conta não encontrada ou desligada", "code": "account_not_found"},
                    status_code=404,
                )
            if not conn.can_send:
                return JSONResponse(
                    {"error": "A conta está offline.", "code": "account_offline"},
                    status_code=409,
                )
            res = await conn.gym_challenge(body.tipo, timeout=GYM_CONFIRM_TIMEOUT_S)
            if res.get("refused"):
                err = res.get("error") if isinstance(res.get("error"), dict) else {}
                return JSONResponse(
                    {
                        "ok": False,
                        "confirmed": False,
                        "refused": True,
                        "recusado": bool(res.get("recusado")),
                        "code": "gym_refused",
                        "error": err.get("msg") or err.get("chave") or "Desafio de ginásio recusado pelo servidor.",
                        "chave": err.get("chave"),
                        "params": err.get("params"),
                        "account": f"acc{conn.acc.index}",
                        "tipo": body.tipo,
                    },
                    status_code=409,
                )
            return {
                "ok": True,
                "confirmed": bool(res.get("confirmed")),
                "account": f"acc{conn.acc.index}",
                "tipo": body.tipo,
                "desafio": res.get("desafio"),
            }

        return await idempotency.execute(request, store, acc_id, _run, required=False)

    @app.delete("/api/accounts/{acc_id}/hunt/queue")
    async def cancel_hunt_queue(acc_id: int, request: Request, tok: str | None = Query(None, alias="token")):
        if (r := guard(request, tok)):
            return r
        conn = conn_of(acc_id)
        if conn is None:
            return JSONResponse({"error": "conta não encontrada ou desligada"}, status_code=404)
        conn.queue_hunt(None)
        return {"ok": True}

    @app.get("/api/accounts/{acc_id}/sheet")
    async def pokemon_sheet(acc_id: int, request: Request, tok: str | None = Query(None, alias="token")):
        """Ficha do Pokémon equipado (o que a calculadora de hunt precisa), direto do estado do jogo."""
        if (r := guard(request, tok)):
            return r
        conn = conn_of(acc_id)
        if conn is None:
            return JSONResponse({"error": "conta não encontrada ou desligada"}, status_code=404)
        pk = conn.hunt.active_pokemon()
        if not pk or not isinstance(pk.get("stats"), dict) or not isinstance(pk.get("ivs"), dict):
            return JSONResponse({"error": "A conta não tem um Pokémon equipado com ficha completa."}, status_code=409)
        return {
            "id": pk.get("id"), "speciesId": pk.get("speciesId"), "nome": pk.get("nome"), "looktype": pk.get("looktype"),
            "level": pk.get("level") or 1, "shiny": bool(pk.get("shiny")), "quality": pk.get("quality"),
            "potencia": pk.get("potencia") or 1, "stats": pk["stats"], "ivs": pk["ivs"], "tmAoe": bool(pk.get("tmAoe")),
            "trainerLevel": conn.estado.get("level") or 1,
        }

    @app.post("/api/session/reset")
    async def reset_session(request: Request, tok: str | None = Query(None, alias="token"), account: int | None = None):
        """Zera a sessão (tempo e itens coletados) de uma conta ou de todas as ligadas."""
        if (r := guard(request, tok)):
            return r
        targets = [c for c in manager.connections() if account in (None, c.acc.index)]
        if not targets:
            return JSONResponse({"error": "conta não encontrada ou desligada"}, status_code=404)
        for c in targets:
            c.reset_session()
        return {"ok": True, "reset": [f"acc{c.acc.index}" for c in targets]}

    @app.post("/api/accounts/{acc_id}/equip")
    async def equip(acc_id: int, body: EquipIn, request: Request, tok: str | None = Query(None, alias="token")):
        if (r := guard(request, tok)):
            return r

        async def _run():
            conn = conn_of(acc_id)
            if conn is None:
                return JSONResponse({"error": "conta não encontrada ou desligada"}, status_code=404)
            if not conn.can_send:
                return JSONResponse({"error": "A conta está offline."}, status_code=409)
            is_ball = body.kind == "ball"
            if (is_ball and body.id not in BALL_NAMES) or (not is_ball and body.id not in KNOWN_POTION_IDS):
                return JSONResponse({"error": "Item inválido."}, status_code=400)
            await conn.set_automation({"ballIds": [body.id]} if is_ball else {"potionIds": [body.id]})
            # A escolha vira o alvo da reposição automática (e sobrevive a reinícios).
            field = "ball_id" if is_ball else "potion_id"
            store.update_account(acc_id, {"options": {field: body.id}})
            conn.acc = replace(conn.acc, **{field: body.id})
            bucket = "balls" if is_ball else "items"
            stock = int((conn.estado.get(bucket) or {}).get(str(body.id), 0) or 0)
            threshold = conn.acc.ball_restock_threshold if is_ball else conn.acc.potion_restock_threshold
            enabled = conn.acc.auto_ball_restock if is_ball else conn.acc.auto_potion
            buyable = (body.id in BUYABLE_BALL_IDS) if is_ball else True
            will_buy = enabled and buyable and stock < threshold
            if will_buy:
                await conn.restock_now("ball" if is_ball else "item")
            return {"ok": True, "stock": stock, "willBuy": will_buy, "restockEnabled": enabled, "buyable": buyable}

        # Equipar pode disparar reposição (compra): exige X-Idempotency-Key; o replay não repõe de novo.
        return await idempotency.execute(request, store, acc_id, _run, required=True)


    @app.post("/api/accounts/{acc_id}/loja/comprar")
    async def loja_comprar(acc_id: int, body: LojaBuyIn, request: Request,
                           tok: str | None = Query(None, alias="token")):
        """Compra UM produto da loja em diamante (`loja.comprar`, o mesmo frame do cliente).

        Falha fechado e em voz alta: allow-list fechada, teto obrigatório (`max_diamonds`),
        saldo conferido no `estado` do jogo, e NENHUM retry — uma chamada, um frame. Uma conta
        executa UMA compra por vez: outra chave com compra em voo recebe 409 `compra_em_curso`
        sem frame. A confirmação exige a evidência do produto (`vipAte` avançando, `atrasados`
        ativo) e a cobrança dentro do teto, sem saldo negativo (cobrança menor que o declarado
        vem com `cobranca_ambigua: true`); sem ela a resposta é 504
        `compra_nao_confirmada` com desfecho `unknown` (saldo não medido vem `null`, nunca 0),
        e cobrança divergente é 502 `cobranca_divergente`. Quem chamou lê o saldo antes de decidir.
        """
        if (r := guard(request, tok)):
            return r

        async def _run():
            conn = conn_of(acc_id)
            if conn is None:
                return JSONResponse({"error": "conta não encontrada ou desligada"}, status_code=404)
            if not conn.can_send:
                return JSONResponse({"error": "A conta está offline."}, status_code=409)
            if body.id not in LOJA_BUY_ALLOW:
                return JSONResponse({"error": "produto fora da allow-list",
                                     "code": "produto_nao_permitido",
                                     "allow": sorted(LOJA_BUY_ALLOW)}, status_code=409)

            est = conn.estado
            eu = est.get("eu") or {}
            # O catálogo vem no topo do welcome (`welcome.lojaProdutos`), fora do `estado`;
            # `conn.loja_produtos` é o cache dele. O `estado` só é consultado como fallback.
            produtos = (conn.loja_produtos or est.get("lojaProdutos")
                        or eu.get("lojaProdutos") or [])
            prod = next((p for p in produtos if isinstance(p, dict) and p.get("id") == body.id), None)
            if prod is None:
                return JSONResponse({"error": "produto não está no estado do jogo",
                                     "code": "produto_ausente_do_estado"}, status_code=409)
            # Preço: o do estado para o VIP; o que o card mostrou (`preco_visto`) para o prorrateado,
            # nunca acima do preço que o catálogo publica para o produto (o card é o prorrateado, o
            # catálogo é o teto). Sem preço legível, não compra.
            if body.id == "atrasados":
                visto = int(body.preco_visto or 0)
                teto_catalogo = int(prod.get("preco") or 0)
                preco = min(visto, teto_catalogo) if (visto and teto_catalogo) else visto
            else:
                preco = int(prod.get("preco") or 0)
            if not preco or preco <= 0:
                return JSONResponse({"error": "preço desconhecido; não compra às cegas",
                                     "code": "preco_indeterminado"}, status_code=409)
            if preco > body.max_diamonds:
                return JSONResponse({"error": "preço acima do teto declarado", "code": "acima_do_teto",
                                     "preco": preco, "max_diamonds": body.max_diamonds}, status_code=409)

            # `diamonds` presente e None não é zero: cai para `eu.diamonds`, como o poll faz.
            d_before = est.get("diamonds")
            if d_before is None:
                d_before = eu.get("diamonds")
            before = int(d_before or 0)
            if before < preco:
                return JSONResponse({"error": "saldo insuficiente", "code": "saldo_insuficiente",
                                     "diamonds": before, "preco": preco}, status_code=409)

            loja0 = est.get("loja") or {}
            vip0 = loja0.get("vipAte") or 0
            atr0 = loja0.get("atrasados")
            if body.id == "atrasados":
                alvo = (atr0 or {}).get("alvo") if isinstance(atr0, dict) else None
                if alvo and int(alvo) > int(est.get("level") or 0):
                    return JSONResponse({"error": "boost dos atrasados já está ativo",
                                         "code": "ja_ativo", "alvo": alvo}, status_code=409)

            frame: dict = {"t": "loja.comprar", "id": body.id}
            # Só o `atrasados` manda `precoVisto` (é o preço prorrateado que o card mostrou);
            # o frame do VIP é `{t, id}`, como no cliente do jogo.
            if body.id == "atrasados":
                frame["precoVisto"] = preco
            await conn.send_frame(frame)

            # Confirmação autoritativa: o `estado` do servidor. Um poll, sem reenvio.
            # Só certifica com a evidência do PRODUTO (vipAte avançando / atrasados ativo) E o
            # dinheiro fechando: uma cobrança exata, dentro do teto e sem saldo negativo. Mudança
            # qualquer em `diamonds`/`loja` (loot, outro efeito) não certifica compra nenhuma.
            for _ in range(int(LOJA_BUY_TIMEOUT_S / 0.25)):
                await asyncio.sleep(0.25)
                est = conn.estado
                loja = est.get("loja") or {}
                # Saldo medido ou None: um welcome parcial pode apagar `diamonds` no meio do poll,
                # e "não medido" não é zero (0 viraria uma cobrança falsa ou uma conta "zerada").
                d = est.get("diamonds")
                if d is None:
                    d = (est.get("eu") or {}).get("diamonds")
                after = int(d) if d is not None else None
                vip = loja.get("vipAte") or 0
                atr = loja.get("atrasados")
                if body.id == "vip30":
                    produto_ok = vip > vip0
                else:
                    produto_ok = isinstance(atr, dict) and bool(atr) and atr != atr0
                # Sem produto ou sem saldo medido não há o que certificar: segue no poll, sem frame novo.
                if not produto_ok or after is None or after == before:
                    continue
                spent = before - after
                if spent <= 0:
                    # O diamante não desceu: crédito/loot pode ter chegado entre a entrega do
                    # produto e o débito. Enquanto a cobrança não aparece é 504 `unknown`, nunca
                    # 502 — afirmar divergência aqui é falso positivo (regressão barrada).
                    continue
                # 502 só quando passou do autorizado (dinheiro saiu A MAIS que o contrato).
                if spent > preco or spent > body.max_diamonds or after < 0:
                    return JSONResponse({"error": "cobrança divergiu do preço declarado",
                                         "code": "cobranca_divergente", "confirmed": False,
                                         "id": body.id, "preco": preco,
                                         "diamonds_before": before, "diamonds_after": after,
                                         "spent": spent, "max_diamonds": body.max_diamonds},
                                        status_code=502)
                # 0 < spent <= preco: produto entregue e débito medido. Cobrança menor que o
                # declarado (prorrateado ou crédito concorrente) não é divergência contra nós,
                # mas não dá para distinguir — o flag diz que a cobrança é ambígua.
                resp = {"ok": True, "confirmed": True, "id": body.id, "preco": preco,
                        "diamonds_before": before, "diamonds_after": after,
                        "spent": spent, "vip_ate": vip, "atrasados": atr}
                if spent < preco:
                    resp["cobranca_ambigua"] = True
                return resp

            # Desfecho DESCONHECIDO, nunca falha da compra: o dinheiro pode ter saído sem a
            # evidência do produto ter chegado. O corpo manda reler o saldo e proíbe o reenvio;
            # o replay da mesma chave devolve este 504 gravado, sem segundo frame.
            est_final = conn.estado
            d_final = est_final.get("diamonds")
            if d_final is None:
                d_final = (est_final.get("eu") or {}).get("diamonds")
            return JSONResponse({
                "error": "o servidor não confirmou a compra (sem evidência de produto e cobrança);"
                         " releia o saldo e não reenvie",
                "code": "compra_nao_confirmada", "outcome": "unknown",
                "id": body.id, "preco": preco, "max_diamonds": body.max_diamonds,
                "diamonds_before": before,
                "diamonds_after": int(d_final) if d_final is not None else None,
                "acao": "releia o saldo (GET /api/telemetry) e não reenvie esta compra",
            }, status_code=504)

        # Gasta diamante: exige X-Idempotency-Key; o replay devolve a resposta gravada, sem novo frame.
        # `single_flight`: uma compra por conta por vez — outra chave com compra em voo → 409.
        return await idempotency.execute(request, store, acc_id, _run, required=True,
                                         single_flight=True)
