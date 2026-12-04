import actions_api
import pvp_team_api
from connection import State

from tests.test_actions_api import H, env  # noqa: F401

SPECIES = {
    4: {"pokeId": 4, "name": "Charmander", "type1": "FIRE", "looktype": 60004,
        "evolvesToId": 5, "evolveLevel": 40, "baseHp": 39, "baseAtk": 52,
        "baseDef": 43, "baseSpAtk": 60, "baseSpDef": 50, "baseSpeed": 65},
    5: {"pokeId": 5, "name": "Charmeleon", "type1": "FIRE", "looktype": 60005,
        "evolvesToId": 6, "evolveLevel": 80, "baseHp": 58, "baseAtk": 64,
        "baseDef": 58, "baseSpAtk": 80, "baseSpDef": 65, "baseSpeed": 80},
    6: {"pokeId": 6, "name": "Charizard", "type1": "FIRE", "type2": "FLYING", "looktype": 60006,
        "evolvesToId": 0, "evolveLevel": 0, "baseHp": 78, "baseAtk": 84,
        "baseDef": 78, "baseSpAtk": 109, "baseSpDef": 85, "baseSpeed": 100},
    133: {"pokeId": 133, "name": "Eevee", "type1": "NORMAL", "looktype": 60133,
          "evolvesToId": 134, "evolveLevel": 80, "baseHp": 55, "baseAtk": 55,
          "baseDef": 50, "baseSpAtk": 45, "baseSpDef": 65, "baseSpeed": 55},
    134: {"pokeId": 134, "name": "Vaporeon", "type1": "WATER", "looktype": 60134,
          "evolvesToId": 0, "evolveLevel": 0, "baseHp": 130, "baseAtk": 65,
          "baseDef": 60, "baseSpAtk": 110, "baseSpDef": 95, "baseSpeed": 65},
    135: {"pokeId": 135, "name": "Jolteon", "type1": "ELECTRIC", "looktype": 60135,
          "evolvesToId": 0, "evolveLevel": 0, "baseHp": 65, "baseAtk": 65,
          "baseDef": 60, "baseSpAtk": 110, "baseSpDef": 95, "baseSpeed": 130},
    2050: {"pokeId": 2050, "name": "Furious Scizor", "type1": "BUG", "type2": "STEEL", "looktype": 60212,
           "evolvesToId": 0, "evolveLevel": 0, "baseHp": 70, "baseAtk": 130,
           "baseDef": 100, "baseSpAtk": 55, "baseSpDef": 80, "baseSpeed": 65},
}

PEDRAS = {
    "FIRE": {"itemId": 53, "tipo": "FIRE", "nome": "Fire Stone"},
    "WATER": {"itemId": 142, "tipo": "WATER", "nome": "Water Stone"},
    "ELECTRIC": {"itemId": 133, "tipo": "ELECTRIC", "nome": "Thunder Stone"},
    "NORMAL": {"itemId": 209, "tipo": "NORMAL", "nome": "Sun Stone"},
}


def _setup_catalog(monkeypatch):
    async def fake_catalog():
        return {"full": SPECIES, "compact": {}}

    monkeypatch.setattr(actions_api, "load_catalog", fake_catalog)
    monkeypatch.setattr(pvp_team_api, "load_catalog", fake_catalog)


def test_roster_exposes_evolution_eligibility(env, monkeypatch):  # noqa: F811
    c, conn, acc_id, _ = env
    _setup_catalog(monkeypatch)
    conn.pedras_evolucao = dict(PEDRAS)
    conn.estado["items"] = {"53": 2}
    conn.estado["pokemons"] = [
        {"id": 101, "speciesId": 4, "nome": "Charmander", "level": 288, "tipos": ["FIRE"], "slot": 0},
        {"id": 102, "speciesId": 4, "nome": "Charmander", "level": 20, "tipos": ["FIRE"], "slot": None},
        {"id": 103, "speciesId": 2050, "nome": "Furious Scizor", "level": 100, "tipos": ["BUG", "STEEL"], "slot": None},
    ]

    r = c.get(f"/api/pvp/{acc_id}/roster", headers=H)
    assert r.status_code == 200
    by_id = {it["id"]: it for it in r.json()["items"]}

    assert by_id[101]["canEvolve"] is True
    opt = by_id[101]["evolution"]["options"][0]
    assert opt["speciesId"] == 5
    assert opt["name"] == "Charmeleon"
    assert opt["level"] == 40
    assert opt["stoneItemId"] == 53
    assert opt["stoneQty"] == 2
    assert opt["eligible"] is True

    assert by_id[102]["canEvolve"] is False
    assert by_id[102]["evolution"]["options"][0]["hasLevel"] is False
    assert by_id[102]["evolution"]["options"][0]["eligible"] is False

    assert by_id[103]["canEvolve"] is False
    assert by_id[103]["evolution"] is None


def test_evolve_route_sends_ws_and_confirms(env, monkeypatch):  # noqa: F811
    c, conn, acc_id, _ = env
    _setup_catalog(monkeypatch)
    monkeypatch.setattr(actions_api, "EVOLVE_CONFIRM_TIMEOUT_S", 1.0)
    conn.pedras_evolucao = dict(PEDRAS)
    conn.estado["items"] = {"53": 1}
    pk = {"id": 254916023, "speciesId": 4, "nome": "Charmander", "level": 288, "tipos": ["FIRE"], "slot": 0}
    conn.estado["pokemons"] = [pk]
    orig = conn.hunt._ws.send

    async def reply(raw):
        await orig(raw)
        pk["speciesId"] = 5
        pk["nome"] = "Charmeleon"
        conn._on_battle_events({
            "t": "batalha",
            "ev": [{
                "k": "evolucao",
                "id": 254916023,
                "de": "Charmander",
                "nome": "Charmeleon",
                "pedra": "Fire Stone",
                "level": 291,
            }],
        })

    conn.hunt._ws.send = reply
    r = c.post(f"/api/accounts/{acc_id}/pokemon/evolve",
               json={"pokemon_id": 254916023}, headers=H)
    assert r.status_code == 200
    body = r.json()
    assert body["ok"] is True
    assert body["confirmed"] is True
    assert body["pokemonId"] == 254916023
    assert body["fromSpeciesId"] == 4
    assert body["speciesId"] == 5
    assert body["name"] == "Charmeleon"
    assert body["event"]["pedra"] == "Fire Stone"
    assert body["event"]["level"] == 291
    assert conn.hunt._ws.sent == [
        {"t": "pokemon.evoluir", "pokemonId": 254916023, "alvoId": 5}
    ]


def test_evolve_route_uses_event_when_pokemons_state_lags(env, monkeypatch):  # noqa: F811
    """Real smoke shape: `batalha.ev` (`k == 'evolucao'`) arrives before `estado.pokemons` refreshes."""
    c, conn, acc_id, _ = env
    _setup_catalog(monkeypatch)
    monkeypatch.setattr(actions_api, "EVOLVE_CONFIRM_TIMEOUT_S", 1.0)
    conn.pedras_evolucao = dict(PEDRAS)
    conn.estado["items"] = {"53": 2}
    pk = {"id": 254916023, "speciesId": 4, "nome": "Charmander", "level": 291, "tipos": ["FIRE"], "slot": 0}
    conn.estado["pokemons"] = [pk]
    orig = conn.hunt._ws.send

    async def reply(raw):
        await orig(raw)
        # Note: estado.pokemons intentionally NOT updated yet (still speciesId=4 / Charmander)
        conn._on_battle_events({
            "t": "batalha",
            "ev": [{
                "k": "evolucao",
                "id": 254916023,
                "de": "Charmander",
                "nome": "Charmeleon",
                "pedra": "Fire Stone",
                "level": 291,
            }],
        })

    conn.hunt._ws.send = reply
    r = c.post(f"/api/accounts/{acc_id}/pokemon/evolve",
               json={"pokemon_id": 254916023}, headers=H)
    assert r.status_code == 200
    body = r.json()
    assert body["ok"] is True
    assert body["confirmed"] is True
    assert body["fromSpeciesId"] == 4
    assert body["speciesId"] == 5
    assert body["name"] == "Charmeleon"
    assert body["event"] == {
        "k": "evolucao",
        "id": 254916023,
        "de": "Charmander",
        "nome": "Charmeleon",
        "pedra": "Fire Stone",
        "level": 291,
    }


def test_evolve_route_rejections(env, monkeypatch):  # noqa: F811
    c, conn, acc_id, _ = env
    _setup_catalog(monkeypatch)
    conn.pedras_evolucao = dict(PEDRAS)
    conn.estado["items"] = {}
    conn.estado["pokemons"] = [
        {"id": 101, "speciesId": 4, "nome": "Charmander", "level": 288, "tipos": ["FIRE"]},
        {"id": 102, "speciesId": 4, "nome": "Charmander", "level": 10, "tipos": ["FIRE"]},
        {"id": 103, "speciesId": 133, "nome": "Eevee", "level": 100, "tipos": ["NORMAL"]},
        {"id": 104, "speciesId": 6, "nome": "Charizard", "level": 100, "tipos": ["FIRE", "FLYING"]},
    ]
    # Missing stone
    assert c.post(f"/api/accounts/{acc_id}/pokemon/evolve", json={"pokemon_id": 101}, headers=H).status_code == 400
    # Level too low
    conn.estado["items"] = {"53": 1, "142": 1, "133": 1}
    assert c.post(f"/api/accounts/{acc_id}/pokemon/evolve", json={"pokemon_id": 102}, headers=H).status_code == 400
    # Branching without target_species_id
    assert c.post(f"/api/accounts/{acc_id}/pokemon/evolve", json={"pokemon_id": 103}, headers=H).status_code == 400
    # Final evolution
    assert c.post(f"/api/accounts/{acc_id}/pokemon/evolve", json={"pokemon_id": 104}, headers=H).status_code == 400
    # Unknown pokemon
    assert c.post(f"/api/accounts/{acc_id}/pokemon/evolve", json={"pokemon_id": 999999}, headers=H).status_code == 404
    # Offline
    conn.state = State.DISCONNECTED
    assert c.post(f"/api/accounts/{acc_id}/pokemon/evolve", json={"pokemon_id": 101}, headers=H).status_code == 409
    assert c.post("/api/accounts/99/pokemon/evolve", json={"pokemon_id": 101}, headers=H).status_code == 404
