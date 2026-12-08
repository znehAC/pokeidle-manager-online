"""Telemetria em tempo real: snapshot das contas + servidor FastAPI.

Endpoints:
    GET /healthz          liveness (sem auth)
    GET /api/telemetry    snapshot atual (JSON)
    WS  /ws/telemetry     snapshot a cada TELEMETRY_INTERVAL_S segundos

Autenticação (auth.py): cookie de sessão (painel) ou TELEMETRY_TOKEN por
`Authorization: Bearer <token>` / `?token=` (scripts). O WebSocket usa o cookie ou `?token=`.

Nunca expõe token/proxy/device_id das contas. As rotas de gestão ficam em admin_api.py.
"""
from __future__ import annotations

from battle_pass import passe_publico
from maps import REGION_LABELS, region_of_hunt
from session_stats import hunt_is_outland
from sprite_outfit import look_of

import asyncio
import json
import os
import time
from typing import TYPE_CHECKING, Callable

from fastapi import FastAPI, Query, Request, WebSocket, WebSocketDisconnect
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse

import config
import idempotency
from connection import State
from game_data import ball_name, item_meta
from item_labels import display_name, is_zmove_item, item_icon_path, item_name

if TYPE_CHECKING:
    from connection import AccountConnection

_STATUS = {
    State.ONLINE: "online",
    State.PAUSED_COOLDOWN: "paused_cooldown",
    State.BLOCKED: "blocked",
}  # o resto (DISCONNECTED/CONNECTING/AUTHENTICATING) -> "offline"


def _count(raw: dict, ids: set[int] | None = None) -> int:
    total = 0
    for k, v in (raw or {}).items():
        try:
            if ids is None or int(k) in ids:
                total += int(v)
        except (TypeError, ValueError):
            continue
    return total


SITE = "https://pokeidle.io"
BALL_ICONS = {1: "/assets/site/assets/ui/ball-poke.png", 2: "/assets/site/assets/ui/ball-great.png",
              3: "/img/ball-super.png", 4: "/assets/site/assets/ui/ball-ultra.png", 5: "/img/ball-beast.png"}


# Nomes em português para itens raros que o jogo envia em inglês.
PT_NAMES = {70011: "Fragmento de Chave", 70012: "Fragmento de Shiny Stone", 70013: "Fragmento de Bicicleta"}

NOT_RARE_CATEGORIES = frozenset({"stone", "heal", "revive"})


def _abs(path: str | None) -> str | None:
    if not path:
        return None
    return SITE + (path if path.startswith("/") else f"/assets/{path}")


def item_rows(c: "AccountConnection") -> list[dict]:
    """Itens da conta com nome/categoria/raro/ícone. Itens só do servidor (70xxx)
    vêm do `welcome.itensNossos`; os demais das tabelas de game_data."""
    rows = []
    for raw_id, qty in (c.estado.get("items") or {}).items():
        try:
            iid, qty = int(raw_id), int(qty)
        except (TypeError, ValueError):
            continue
        nos = c.itens_nossos.get(iid)
        if nos:
            name, cat, rare, icon = nos.get("name", item_name(iid)), nos.get("category", "special"), bool(nos.get("rare")), nos.get("icon")
        else:
            name = item_name(iid)
            cat, rare = item_meta(iid)
            icon = item_icon_path(iid)
        name = PT_NAMES.get(iid, display_name(name))
        if is_zmove_item(iid):
            rare = True
        if cat in NOT_RARE_CATEGORIES:  # pedras e poções não contam como raros, mesmo que o jogo marque
            rare = False
        rows.append({"id": iid, "name": name, "qty": qty, "category": cat, "rare": rare, "icon": _abs(icon)})
    rows.sort(key=lambda r: -r["qty"])
    return rows


def ball_rows(c: "AccountConnection") -> list[dict]:
    return [{"id": i, "name": n, "qty": q, "icon": _abs(BALL_ICONS.get(i))} for i, n, q in c.inventory.balls()]


def pokemon_rows(c: "AccountConnection") -> list[dict]:
    """Lista compacta de Pokémons da conta (servida sob demanda em /api/pokemons)."""
    acc_id = f"acc{c.acc.index}"
    rows = []
    for p in c.inventory.pokemons():
        ivs = p.get("ivs") or {}
        rows.append({
            "id": p.get("id"), "account": acc_id, "speciesId": p.get("speciesId"),
            "name": p.get("nome"), "types": p.get("tipos") or [], "level": p.get("level"),
            "shiny": bool(p.get("shiny")), "quality": p.get("quality"), "power": p.get("poder"),
            "grade": p.get("nota"), "slot": p.get("slot"), "ivTotal": sum(v for v in ivs.values() if isinstance(v, (int, float))),
            "caughtAt": p.get("caughtAt"), "looktype": look_of(p), "potency": p.get("potencia"),
        })
    return rows


ATLAS_TTL_S = 300   # curto: o jogo troca o atlas a cada atualização e posições velhas + imagem nova embaralham os retratos


def atlas_payload(j: dict) -> dict:
    """Índice de retratos do jogo. A imagem sempre leva `?v=<versão>`: sem isso o navegador reaproveita a
    imagem antiga (cache de horas) com as posições novas."""
    image = j.get("image") or "/assets/site/assets/maps/marker-atlas.png"
    version = str(j.get("version") or "")
    if version and "v=" not in image:
        image += ("&" if "?" in image else "?") + "v=" + version
    return {"cell": j.get("cell", 64), "cols": j.get("cols", 16), "rows": j.get("rows", 1),
            "version": version, "image": SITE + image, "slots": j.get("slots", {})}


def equipped_rows(c: "AccountConnection") -> dict:
    """Poção e Ball equipadas no momento (com quantidade), p/ os cards do dashboard."""
    from shop import KNOWN_POTION_IDS  # evita ciclo em import-time

    est = c.estado
    pk = c.hunt.active_pokemon()
    auto = est.get("automation") or {}

    held = pk.get("heldItemId") if pk else None
    # A automação do jogo é a verdade (o jogador pode trocar a poção lá): só cai na escolha guardada se ela vier vazia.
    potion_id = next((i for i in auto.get("potionIds", []) if i in KNOWN_POTION_IDS), None)
    potion_id = potion_id or c.acc.potion_id or (held if held in KNOWN_POTION_IDS else None)
    potion = None
    if potion_id is not None:
        nos = c.itens_nossos.get(potion_id) or {}
        icon = nos.get("icon") or item_icon_path(potion_id)
        potion = {"id": potion_id, "name": nos.get("name") or item_name(potion_id),
                  "qty": int((est.get("items") or {}).get(str(potion_id), 0) or 0), "icon": _abs(icon)}

    ball_id = c.acc.ball_id or next(iter(auto.get("ballIds", [])), None) or next(iter(c.acc.ball_priority), None)
    ball = None
    if ball_id is not None:
        ball = {"id": ball_id, "name": ball_name(ball_id),
                "qty": int((est.get("balls") or {}).get(str(ball_id), 0) or 0), "icon": _abs(BALL_ICONS.get(ball_id))}
    # Opções do seletor do card (clicar na poção/bola): todas as poções e bolas do jogo, com o estoque da conta.
    def _potion_opt(i: int) -> dict:
        nos = c.itens_nossos.get(i) or {}
        return {"id": i, "name": nos.get("name") or item_name(i),
                "qty": int((est.get("items") or {}).get(str(i), 0) or 0), "icon": _abs(nos.get("icon") or item_icon_path(i))}

    options = {
        "potion": [_potion_opt(i) for i in sorted(KNOWN_POTION_IDS)],
        "ball": [{"id": i, "name": ball_name(i), "qty": int((est.get("balls") or {}).get(str(i), 0) or 0),
                  "icon": _abs(BALL_ICONS.get(i))} for i in sorted(BALL_ICONS)],
    }
    return {"potion": potion, "ball": ball, "options": options}


def _pending_hunt(c: "AccountConnection") -> dict | None:
    slug = c.pending_hunt
    if not slug:
        return None
    name = next((h.get("nome") for h in c.hunts if isinstance(h, dict) and h.get("slug") == slug), None)
    return {"slug": slug, "name": name or slug}


def _map_info(c: "AccountConnection", slug: str | None) -> dict | None:
    """Mapa onde a conta caça (região) e, em Outland, o nível dela. O painel mostra isso no card."""
    hunt = next((h for h in c.hunts if isinstance(h, dict) and h.get("slug") == slug), None)
    region = region_of_hunt(hunt)
    if region is None:
        return None
    info: dict = {"region": region, "label": REGION_LABELS.get(region) or region.capitalize(), "outland": None}
    if region == "outland":
        t = c.outland_tier()
        info["outland"] = {"tier": t["tier"], "label": t["rotulo"], "mult": t["mult"]}
        info["label"] = t["rotulo"]
    return info


def _loja_public(est: dict) -> dict | None:
    """`estado.loja.boosts`/`vipAte` para o Brief: sem isso ele fica cego no custo
    dos multiplicadores de XP (só `vip` saía). `None` quando o welcome não trouxe loja."""
    loja = est.get("loja")
    if not isinstance(loja, dict):
        return None
    boosts = loja.get("boosts")
    pausados = loja.get("boostsPausados")
    return {
        "boosts": boosts if isinstance(boosts, dict) else {},
        "boostsPausados": pausados if isinstance(pausados, dict) else {},
        "vipAte": loja.get("vipAte") or 0,
    }


def _raid_bonus_public(c: "AccountConnection") -> dict | None:
    """Bônus de Raid: junta o bônus ativo em `estado.bonusXp.partes` e a tabela de `boss.raid.bonus`."""
    active = None
    bx = c.estado.get("bonusXp")
    if isinstance(bx, dict):
        for parte in (bx.get("partes") or []):
            if isinstance(parte, dict) and parte.get("id") == "raid":
                active = dict(parte)
                break
    raid = c.boss.raid if isinstance(c.boss.raid, dict) else None
    bonus = raid.get("bonus") if isinstance(raid, dict) and isinstance(raid.get("bonus"), dict) else None
    if active is None and bonus is None:
        return None
    if active is not None and bonus is not None:
        return {**bonus, "active": active}
    return active if active is not None else dict(bonus)


def _pvp_public(c: "AccountConnection", lvl: int) -> dict:
    pv = c.pvp
    r = pv.rank if isinstance(pv.rank, dict) else {}
    vitorias = r.get("vitorias")
    derrotas = r.get("derrotas")
    partidas = r.get("partidas")
    if (partidas is None
            and isinstance(vitorias, (int, float)) and not isinstance(vitorias, bool)
            and isinstance(derrotas, (int, float)) and not isinstance(derrotas, bool)):
        partidas = int(vitorias) + int(derrotas)
    blocker = pv.blocker(lvl) if c.can_send else "offline"
    return {
        "auto": bool(pv.auto),
        "nativeAuto": bool(pv.native_auto),
        "blocker": blocker,
        "teamIds": list(pv.team),
        "queueOn": bool((pv.queue or {}).get("na")),
        "rank": {
            "pontos": r.get("pontos"),
            "tierId": r.get("tierId"),
            "vitorias": vitorias,
            "derrotas": derrotas,
            "partidas": partidas,
        },
    }


def _boss_public(c: "AccountConnection") -> dict:
    bm = c.boss
    arena = bm.arena
    r = bm.raid if isinstance(bm.raid, dict) else None
    if r is not None:
        ed = r.get("edicao") if isinstance(r.get("edicao"), dict) else {}
        eu = r.get("eu") if isinstance(r.get("eu"), dict) else {}
        raid = {
            "edicaoId": ed.get("id"),
            "fase": ed.get("fase"),
            "inscricoesAte": ed.get("inscricoesAte"),
            "inscrito": bool(eu.get("inscrito")),
            "equipeIds": list(eu.get("equipeIds") or []),
        }
    else:
        raid = None
    return {
        "auto": bool(bm.auto),
        "autoKey": bm.auto_key,
        "arena": {"key": arena.get("key"), "name": arena.get("nome") or arena.get("name")} if arena else None,
        "revives": bm.stock(205),
        "buyRevive": bool(bm.buy_revive),
        "wins": bm.victories(),
        "raid": raid,
    }


def _bicicleta_public(raw: object) -> dict | None:
    if not isinstance(raw, dict):
        return None
    lista_raw = raw.get("lista")
    lista = [
        {
            "id": item.get("id"),
            "rar": item.get("rar"),
            "anunciada": bool(item.get("anunciada")),
        }
        for item in (lista_raw if isinstance(lista_raw, list) else [])
        if isinstance(item, dict)
    ]
    intervalo = raw.get("intervaloTrocaMs")
    return {
        "equipada": raw.get("equipada"),
        "equipadaRar": raw.get("equipadaRar"),
        "trocaLiberaEm": raw.get("trocaLiberaEm"),
        "intervaloTrocaMs": intervalo if intervalo is not None else 300000,
        "lista": lista,
    }


def _extras_public(est: dict) -> dict:
    return {
        "bicicleta": _bicicleta_public(est.get("bicicleta")),
        "ginasios": est.get("ginasios"),
        "ginasiosPodio": est.get("ginasiosPodio"),
        "chocadeira": est.get("chocadeira"),
        "safari": est.get("safari"),
        "topCatch": est.get("topCatch"),
    }


def account_snapshot(c: "AccountConnection") -> dict:
    from inventory import POTION_NAMES  # evita ciclo em import-time

    est = c.estado
    pk = c.hunt.active_pokemon()
    s = c.hunt.session
    inv = c.inventory
    summary = inv.pokemon_summary()
    slug = s.slug if s else est.get("huntSlug")
    outland = hunt_is_outland(c.hunts, slug)
    snap = {
        "id": f"acc{c.acc.index}",
        "nick": c.acc.nick,
        "level": est.get("level") or 0,
        "status": _STATUS.get(c.state, "offline"),
        "state": c.state.value,  # estado detalhado, p/ debug
        "blocked": c.block,      # {kind, detail} quando o jogo recusou a conta
        "lastReason": c.last_reason,
        "pokemon": {
            "name": pk.get("nome", "?"),
            "hp": pk.get("hp", 0),
            "maxHp": pk.get("maxHp", 0),
            "level": pk.get("level"),
            "xp": {"atual": pk.get("xp"), "nivel": pk.get("xpNivel"), "proximo": pk.get("xpProximo")},
            "looktype": look_of(pk),
            "shiny": bool(pk.get("shiny")),
        } if pk else None,
        "xpPerHour": round(s.xp_por_hora) if s else 0,
        "goldPerHour": round(s.gold_por_hora) if s else 0,
        "xp": {"atual": est.get("xp"), "nivel": est.get("xpNivel"), "proximo": est.get("xpProximo")},
        "hunt": {"slug": s.slug, "kills": s.kills, "minutes": round(s.elapsed_h * 60, 1)} if s else None,
        "vip": (est.get("loja") or {}).get("vipAte", 0) > (est.get("servidorAgora") or 0),
        # Twitch/Kick: `eu.twitch`/`eu.kick` do jogo (vinculado, login, pct,
        # minutos, recompensas[{tipo,custo}], bonus{tipo:epoch_ms}) + o que chegou
        # no socket (`recusa`, bônus em tempo real); `oficiais` vai sem espectadores.
        "twitch": c.lives_public("twitch"),
        "kick": c.lives_public("kick"),
        "huntName": s.nome if s else None,
        "map": _map_info(c, slug),
        "pass": passe_publico(est.get("passe")),
        # Em combate a conta não troca de hunt: tempo restante e a hunt que está na fila (se houver).
        "combatLockMs": c.combat_lock_ms(),
        "huntPending": _pending_hunt(c),
        "session": {
            "startedAt": int(c.session_started * 1000) if c.session_started else None,
            "items": dict(c.session_items.gained),
            "shinies": {"seen": c.shinies.seen, "captured": c.shinies.captured},
            "outland": outland,   # o painel mostra shinies fora de Outland e itens raros em Outland
        },
        "equipped": equipped_rows(c),
        "gold": est.get("gold") or 0,
        "gems": est.get("orbs") or 0,
        "diamonds": est.get("diamonds") or 0,
        "potions": _count(est.get("items"), set(POTION_NAMES)),
        "balls": _count(est.get("balls")),
        "captured": {
            "session": c.balls.caught,
            "failed": c.balls.failed,
            "total": summary["total"],
            "shiny": summary["shiny"],
        },
        "inventory": {
            "balls": ball_rows(c),
            "items": item_rows(c),
            "pokedexSpecies": inv.pokedex_species_count(),
        },
        "evento": dict(est["evento"]) if isinstance(est.get("evento"), dict) else None,
        "guildBonusPct": est.get("guildBonusPct") or 0,
        "tiposBoost": list(c.tipos_boost),
        "raidBonus": _raid_bonus_public(c),
        "pvp": _pvp_public(c, int(est.get("level") or 0)),
        "boss": _boss_public(c),
        "extras": _extras_public(est),
    }
    loja = _loja_public(est)
    if loja is not None:
        snap["loja"] = loja
    return snap


def build_snapshot(conns: "list[AccountConnection]") -> dict:
    return {
        "type": "snapshot",
        "ts": int(time.time() * 1000),
        "accounts": [account_snapshot(c) for c in conns],
    }


HEARTBEAT_S = 4.0         # sem mudança nenhuma, manda só o relógio (~100 bytes); o indicador "Ao vivo" do painel exige < 5 s
HIDDEN_INTERVAL_S = 5.0   # com a aba oculta o painel só precisa de uma atualização de vez em quando


def delta_message(snap: dict, last: dict[str, dict], last_order: list[str]) -> tuple[dict, dict[str, dict], list[str], bool]:
    """Compara o snapshot novo com o último enviado e devolve (mensagem, novo 'último', nova ordem, houve mudança).
    A primeira mensagem (nada enviado ainda) leva tudo; depois cada conta leva só as chaves que mudaram."""
    order = [a["id"] for a in snap["accounts"]]
    accounts: list[dict] = []
    for a in snap["accounts"]:
        prev = last.get(a["id"])
        if prev is None:
            accounts.append(a)
        else:
            diff = {k: v for k, v in a.items() if prev.get(k) != v}
            if diff:
                accounts.append({"id": a["id"], **diff})
    msg = {"type": "snapshot", "ts": snap["ts"], "order": order, "delta": bool(last), "accounts": accounts}
    return msg, {a["id"]: a for a in snap["accounts"]}, order, bool(accounts) or order != last_order


_CSP = ("default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline' https://fonts.googleapis.com; "
        "font-src 'self' https://fonts.gstatic.com data:; img-src 'self' data: blob: https://pokeidle.io; "
        "connect-src 'self' ws: wss:; worker-src 'self'; manifest-src 'self'; object-src 'none'; "
        "base-uri 'self'; form-action 'self'; frame-ancestors 'none'")
_SECURITY_HEADERS = {
    "Content-Security-Policy": _CSP,
    "Cross-Origin-Opener-Policy": "same-origin",
}  # nosniff, Referrer-Policy, HSTS e X-Frame-Options já vêm do Caddy (não duplicar)


# O worker da "Melhor hunt" roda o motor de um site de terceiros (PokéIdle Hub). Esta CSP, entregue com o próprio
# arquivo do worker, só deixa esse código falar com o Hub: ele não alcança a nossa API nem outros sites.
HUNT_HUB = "https://pokeidleguide.io"
_WORKER_CSP = f"default-src 'none'; script-src {HUNT_HUB}; connect-src {HUNT_HUB}"
_WORKER_PATH = "/hunt-worker.js"


def _ws_origin_ok(ws: WebSocket) -> bool:
    """Bloqueia WebSocket iniciado por outro site (CSWSH): a origem precisa ser o próprio host."""
    origin = ws.headers.get("origin")
    if not origin:
        return True  # clientes que não são navegador (scripts com token) não enviam Origin
    from urllib.parse import urlparse
    return urlparse(origin).netloc == ws.headers.get("host", "")


def create_app(
    conns: "list[AccountConnection] | Callable[[], list[AccountConnection]]",
    auth,
    interval: float = 1.0,
    cors_origins: list[str] | None = None,
    manager=None,
    store=None,
    updater=None,
) -> FastAPI:
    """`conns` pode ser uma lista fixa ou uma função (contas mudam em tempo de execução).
    `auth` (auth.Auth) protege tudo. Com `manager` e `store`, registra as rotas de gestão (admin_api.py)."""
    get_conns = conns if callable(conns) else (lambda: conns)
    app = FastAPI(title="Pokeidle Manager Telemetry", docs_url=None, redoc_url=None, openapi_url=None)

    @app.middleware("http")
    async def security_headers(request: Request, call_next):
        resp = await call_next(request)
        for k, v in _SECURITY_HEADERS.items():
            resp.headers.setdefault(k, v)
        if request.url.path == _WORKER_PATH:
            resp.headers["Content-Security-Policy"] = _WORKER_CSP
        if request.url.path.startswith("/api/"):
            resp.headers.setdefault("Cache-Control", "no-store")
        return resp
    if cors_origins:
        app.add_middleware(CORSMiddleware, allow_origins=cors_origins,
                           allow_methods=["GET", "POST", "PATCH", "PUT", "DELETE"],
                           allow_headers=["Authorization", "Content-Type", "X-Idempotency-Key"])

    from auth import register_auth_routes

    register_auth_routes(app, auth)

    @app.get("/healthz")
    async def healthz():
        return {"ok": True}

    @app.get("/api/telemetry")
    async def telemetry(request: Request, tok: str | None = Query(None, alias="token")):
        if (denied := auth.read_guard(request, tok)):
            return denied
        return build_snapshot(get_conns())

    atlas_cache: dict = {}

    @app.get("/api/sprite-atlas")
    async def sprite_atlas():
        """Proxy (com cache de 1h) do índice de retratos do jogo: o site não envia CORS."""
        import aiohttp

        if atlas_cache.get("exp", 0) < time.time():
            try:
                async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=15)) as s:
                    async with s.get(f"{SITE}/assets/site/assets/maps/marker-atlas.json") as r:
                        j = json.loads(await r.text())
            except (aiohttp.ClientError, asyncio.TimeoutError, ValueError):
                if "data" not in atlas_cache:
                    return JSONResponse({"error": "atlas indisponível"}, status_code=502)
                atlas_cache["exp"] = time.time() + 60   # mantém o último bom e tenta de novo logo
            else:
                atlas_cache.update(exp=time.time() + ATLAS_TTL_S, data=atlas_payload(j))
        return JSONResponse(atlas_cache["data"], headers={"Cache-Control": f"max-age={ATLAS_TTL_S}"})

    @app.get("/api/pokemons")
    async def pokemons(request: Request, tok: str | None = Query(None, alias="token"),
                       account: str | None = None):
        if (denied := auth.read_guard(request, tok)):
            return denied
        rows: list[dict] = []
        for c in get_conns():
            if account in (None, "", f"acc{c.acc.index}"):
                rows.extend(pokemon_rows(c))
        return {"ts": int(time.time() * 1000), "pokemons": rows}

    @app.post("/api/sell-depot")
    async def sell_depot(request: Request, tok: str | None = Query(None, alias="token"),
                          account: str | None = None):
        """Vende o Depot (shop.sellAllPokemons, spec do protocolo §17) de uma conta
        ou de todas. AÇÃO IRREVERSÍVEL no jogo — a confirmação ao usuário é feita
        no dashboard antes desta chamada; aqui só se executa o comando."""
        if (denied := auth.guard(request, tok)):  # ação: exige login mesmo sem senha exigida nas leituras
            return denied

        async def _run():
            targets = [c for c in get_conns() if account in (None, "", f"acc{c.acc.index}")]
            if not targets:
                return JSONResponse({"error": "conta não encontrada"}, status_code=404)

            async def _sell_one(c: "AccountConnection") -> dict:
                acc_id = f"acc{c.acc.index}"
                try:
                    r = await c.shop.sell_all_pokemons()
                    return {"account": acc_id, "nick": c.acc.nick, "ok": True, **r}
                except RuntimeError as e:
                    return {"account": acc_id, "nick": c.acc.nick, "ok": False, "error": str(e)}

            results = await asyncio.gather(*(_sell_one(c) for c in targets))
            return {"results": results}

        # Venda do Depot é irreversível: exige X-Idempotency-Key (replay não vende de novo).
        return await idempotency.execute(request, store, idempotency.account_from_query(account), _run,
                                         required=True)

    @app.websocket("/ws/telemetry")
    async def ws_telemetry(ws: WebSocket, tok: str | None = Query(None, alias="token")):
        if not _ws_origin_ok(ws) or (auth.required() and not auth.check_ws(ws)):
            await ws.close(code=4401)  # antes do accept => HTTP 403 no handshake
            return
        await ws.accept()
        hidden = asyncio.Event()      # o navegador avisa quando a aba some (só vale no modo economia)
        wake = asyncio.Event()        # acorda o laço na hora quando a aba volta

        async def listen() -> None:
            try:
                while True:
                    msg = await ws.receive_json()
                    if isinstance(msg, dict) and msg.get("type") == "visibility":
                        (hidden.set if msg.get("hidden") else hidden.clear)()
                        wake.set()
            except (WebSocketDisconnect, RuntimeError, ValueError):
                pass

        listener = asyncio.create_task(listen())
        last: dict[str, dict] = {}    # modo economia: último estado enviado por conta; só o que mudou vai de novo
        last_order: list[str] = []
        last_sent = 0.0
        force = False
        try:
            while not listener.done():
                eco = config.economy_mode()
                snap = build_snapshot(get_conns())
                if not eco:
                    # Padrão: o estado completo a cada `interval`, como sempre foi.
                    last, last_order = {}, []
                    await ws.send_json({**snap, "economy": False})
                    await asyncio.sleep(interval)
                    continue
                msg, last, last_order, changed = delta_message(snap, last, last_order)
                now = time.monotonic()
                if changed or force or now - last_sent >= HEARTBEAT_S:   # sem mudança: só a batida, para o painel saber que está vivo
                    await ws.send_json({**msg, "economy": True})
                    last_sent = now
                wake.clear()
                force = False
                try:
                    await asyncio.wait_for(wake.wait(), timeout=max(interval, HIDDEN_INTERVAL_S) if hidden.is_set() else interval)
                    force = True      # a aba voltou (ou foi ocultada): confirma o estado na hora
                except asyncio.TimeoutError:
                    pass
        except (WebSocketDisconnect, RuntimeError):
            pass
        finally:
            listener.cancel()

    if manager is not None and store is not None:
        from admin_api import register_admin_routes
        register_admin_routes(app, manager, store, auth)
        from market_api import register_market_routes
        register_market_routes(app, manager, store, auth)
        from actions_api import register_action_routes
        register_action_routes(app, manager, store, auth)
        from chat_api import register_chat_routes
        register_chat_routes(app, manager, auth)
        from pvp_api import register_pvp_routes
        register_pvp_routes(app, manager, store, auth)
        from boss_api import register_boss_routes
        register_boss_routes(app, manager, store, auth)
        from pvp_team_api import register_pvp_team_routes
        register_pvp_team_routes(app, manager, auth)
        from pokemon_sheet_api import register_pokemon_sheet_routes
        register_pokemon_sheet_routes(app, manager, auth)
        from sprite_outfit import register_sprite_routes
        register_sprite_routes(app, auth)
    if updater is not None:
        from updater import register_update_routes
        register_update_routes(app, updater, auth)

    # Dashboard estático (build do Vite) na raiz; rotas /api e /ws acima têm prioridade.
    web_dir = os.getenv("WEB_DIR") or os.path.join(os.path.dirname(os.path.abspath(__file__)), "web_dist")
    if os.path.isdir(web_dir):
        from fastapi.staticfiles import StaticFiles
        app.mount("/", StaticFiles(directory=web_dir, html=True), name="web")

    return app
