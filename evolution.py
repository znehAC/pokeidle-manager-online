"""Elegibilidade de evolução de Pokémon (espelho de `infoEvolucao` do cliente oficial).

Usado por `GET /api/pvp/{acc_id}/roster` e `POST /api/accounts/{acc_id}/pokemon/evolve`.
"""
from __future__ import annotations

from typing import Any

from evolucoes_ramificadas import RAMIFICADAS
from pokemon_calc import _destinos, _tem_arte

OUTLAND_POKE_MIN = 2001
OUTLAND_POKE_MAX = 2059
ORRE_MIN = 13000
ORRE_MAX = 14000

# Espécies cujo tipo da pedra é forçado pelo cliente (`TIPO_DA_PEDRA_POR_ESPECIE`).
TIPO_DA_PEDRA_POR_ESPECIE: dict[int, str] = {
    16: "FLYING", 17: "FLYING", 21: "FLYING", 163: "FLYING",
    276: "FLYING", 13276: "FLYING", 333: "FLYING", 13333: "FLYING",
    396: "FLYING", 397: "FLYING", 627: "FLYING", 661: "FLYING",
    731: "FLYING", 732: "FLYING",
}

# Fallback quando `welcome.pedrasEvolucao` não está disponível (ex.: testes isolados).
DEFAULT_PEDRAS_POR_TIPO: dict[str, dict[str, Any]] = {
    "NORMAL": {"itemId": 209, "tipo": "NORMAL", "nome": "Sun Stone"},
    "FIRE": {"itemId": 53, "tipo": "FIRE", "nome": "Fire Stone"},
    "WATER": {"itemId": 142, "tipo": "WATER", "nome": "Water Stone"},
    "GRASS": {"itemId": 76, "tipo": "GRASS", "nome": "Leaf Stone"},
    "ELECTRIC": {"itemId": 133, "tipo": "ELECTRIC", "nome": "Thunder Stone"},
    "ICE": {"itemId": 71, "tipo": "ICE", "nome": "Ice Stone"},
    "FIGHTING": {"itemId": 106, "tipo": "FIGHTING", "nome": "Punch Stone"},
    "POISON": {"itemId": 139, "tipo": "POISON", "nome": "Venom Stone"},
    "GROUND": {"itemId": 40, "tipo": "GROUND", "nome": "Earth Stone"},
    "FLYING": {"itemId": 49, "tipo": "FLYING", "nome": "Feather Stone"},
    "PSYCHIC": {"itemId": 45, "tipo": "PSYCHIC", "nome": "Enigma Stone"},
    "BUG": {"itemId": 23, "tipo": "BUG", "nome": "Cocoon Stone"},
    "ROCK": {"itemId": 109, "tipo": "ROCK", "nome": "Rock Stone"},
    "GHOST": {"itemId": 31, "tipo": "GHOST", "nome": "Darkness Stone"},
    "DRAGON": {"itemId": 2, "tipo": "DRAGON", "nome": "Ancient Stone"},
    "DARK": {"itemId": 31, "tipo": "DARK", "nome": "Darkness Stone"},
    "STEEL": {"itemId": 87, "tipo": "STEEL", "nome": "Metal Stone"},
    "FAIRY": {"itemId": 66, "tipo": "FAIRY", "nome": "Heart Stone"},
}


def _dex_display(poke_id: int) -> int:
    if ORRE_MIN <= poke_id < ORRE_MAX:
        return poke_id - ORRE_MIN
    return poke_id


def _stone_type(base: dict, dest: dict | None = None) -> str | None:
    pid = int(base.get("pokeId") or 0)
    forced = TIPO_DA_PEDRA_POR_ESPECIE.get(pid)
    if forced:
        return forced
    if dest and dest.get("type1") and pid in RAMIFICADAS:
        return str(dest["type1"]).upper()
    t1 = base.get("type1")
    return str(t1).upper() if t1 else None


def _stone_for(base: dict, dest: dict | None, *, shiny: bool,
               pedras_evolucao: dict | None, shiny_stone: dict | None) -> dict | None:
    tipo = _stone_type(base, dest)
    if not tipo:
        return None
    if shiny:
        pedras = (shiny_stone or {}).get("pedras") if isinstance(shiny_stone, dict) else None
        if not isinstance(pedras, list):
            return None
        hit = next((p for p in pedras if isinstance(p, dict) and str(p.get("tipo") or "").upper() == tipo), None)
        if not hit or hit.get("itemId") is None:
            return None
        return {"itemId": int(hit["itemId"]), "tipo": tipo,
                "nome": hit.get("nome") or f"{tipo.capitalize()} Shiny Stone"}
    table = pedras_evolucao if isinstance(pedras_evolucao, dict) and pedras_evolucao else DEFAULT_PEDRAS_POR_TIPO
    raw = table.get(tipo) or table.get("NORMAL")
    if not isinstance(raw, dict) or raw.get("itemId") is None:
        return None
    return {"itemId": int(raw["itemId"]), "tipo": raw.get("tipo") or tipo, "nome": raw.get("nome")}


def _item_qty(items: dict | None, item_id: int | None) -> int:
    if not isinstance(items, dict) or item_id is None:
        return 0
    val = items.get(str(item_id), items.get(item_id, 0))
    try:
        return int(val or 0)
    except (TypeError, ValueError):
        return 0


def _shiny_look(shiny_looks: dict | None, poke_id: int) -> Any:
    if not isinstance(shiny_looks, dict):
        return None
    dex = _dex_display(poke_id)
    for k in (str(dex), dex, str(poke_id), poke_id):
        if k in shiny_looks and shiny_looks[k] is not None:
            return shiny_looks[k]
    return None


def evolution_info(
    pk: dict | None,
    species: dict[int, dict],
    *,
    items: dict | None = None,
    pedras_evolucao: dict | None = None,
    shiny_stone: dict | None = None,
    shiny_looks: dict | None = None,
) -> dict | None:
    """Devolve elegibilidade de evolução do Pokémon (`None` se não evolui ou é Outland)."""
    if not isinstance(pk, dict):
        return None
    sp_id = pk.get("speciesId")
    if not isinstance(sp_id, int) or isinstance(sp_id, bool):
        return None
    if OUTLAND_POKE_MIN <= sp_id < OUTLAND_POKE_MAX:
        return None
    esp = species.get(sp_id)
    if esp is None:
        return None
    dests = _destinos(esp, species.get)
    if not dests:
        return None

    shiny = bool(pk.get("shiny"))
    pk_level = int(pk.get("level") or 0)
    base_stone = _stone_for(esp, None, shiny=shiny, pedras_evolucao=pedras_evolucao, shiny_stone=shiny_stone)
    options: list[dict] = []
    for d in dests:
        alvo = d["especie"]
        alvo_id = int(d["pokeId"])
        req_level = int(d.get("nivel") or 0)
        has_art = _tem_arte(alvo)
        has_shiny_art = (not shiny) or (_shiny_look(shiny_looks, alvo_id) is not None)
        has_level = pk_level >= req_level
        stone = _stone_for(esp, alvo, shiny=shiny, pedras_evolucao=pedras_evolucao, shiny_stone=shiny_stone) or base_stone
        stone_id = stone["itemId"] if stone else None
        stone_name = stone.get("nome") if stone else None
        stone_qty = _item_qty(items, stone_id)
        has_stone = stone_id is not None and stone_qty >= 1
        eligible = bool(has_art and has_shiny_art and has_level and has_stone)
        options.append({
            "speciesId": alvo_id,
            "name": alvo.get("name"),
            "level": req_level,
            "stoneItemId": stone_id,
            "stoneName": stone_name,
            "stoneQty": stone_qty,
            "hasArt": has_art,
            "hasShinyArt": has_shiny_art,
            "hasLevel": has_level,
            "hasStone": has_stone,
            "eligible": eligible,
        })
    return {
        "canEvolve": any(o["eligible"] for o in options),
        "options": options,
    }
