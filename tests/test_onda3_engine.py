"""Onda 3 (3.1a + 3.1b + 3.2a + 3.3): snapshot pvp/boss/extras, creatures?detail=1 e boss/auto."""
from __future__ import annotations

import actions_api
from telemetry import account_snapshot

from tests.test_actions_api import H as ACT_H, env as act_env  # noqa: F401
from tests.test_boss import H as BOSS_H, RAID, env as boss_env  # noqa: F401


def test_account_snapshot_exposes_pvp_boss_and_extras(act_env):  # noqa: F811
    _, conn, _, _ = act_env
    conn._apply_welcome({
        "estado": {
            "level": 350,
            "items": {"205": 20, "70000": 3},
            "boss": {
                "arena": {"key": "suicune", "nome": "Suicune"},
                "auto": True,
                "autoKey": "suicune",
                "vitorias": {"suicune": 4, "entei": 2},
            },
            "pvp": {
                "pontos": 1420,
                "tierId": "ouro",
                "vitorias": 7,
                "derrotas": 3,
                "partidas": 10,
            },
            "pvpTime": [101, 202, 303],
            "pvpFila": {"na": True, "desde": 1_700_000_000_000, "tamanho": 4},
            "automation": {"pvpAutoFila": True},
            "ginasios": [{"id": 1, "concluido": True}],
            "ginasiosPodio": {"rank": 12},
            "chocadeira": {"total": 1, "ovos": [{"id": 9}]},
            "safari": {"ativo": False},
            "topCatch": {"s": "2026-12-04", "n": 3, "m": 3},
            "evento": {"id": 200, "xpTreinadorPct": 100},
        },
        "hunts": [],
    })
    conn.pvp.bind(conn.hunt._ws)
    conn.pvp.auto = True
    conn.boss.buy_revive = False
    conn.boss.handle_frame({
        **RAID,
        "eu": {"inscrito": True, "equipeIds": [101, 202]},
    })

    snap = account_snapshot(conn)

    assert snap["pvp"] == {
        "auto": True,
        "nativeAuto": True,
        "blocker": None,
        "teamIds": [101, 202, 303],
        "queueOn": True,
        "rank": {
            "pontos": 1420,
            "tierId": "ouro",
            "vitorias": 7,
            "derrotas": 3,
            "partidas": 10,
        },
    }
    assert snap["boss"] == {
        "auto": True,
        "autoKey": "suicune",
        "arena": {"key": "suicune", "name": "Suicune"},
        "revives": 20,
        "buyRevive": False,
        "wins": {"suicune": 4, "entei": 2},
        "raid": {
            "edicaoId": "gx-2026-11-30",
            "fase": "inscricoes",
            "inscricoesAte": RAID["edicao"]["inscricoesAte"],
            "inscrito": True,
            "equipeIds": [101, 202],
        },
    }
    assert snap["extras"] == {
        "bicicleta": None,
        "ginasios": [{"id": 1, "concluido": True}],
        "ginasiosPodio": {"rank": 12},
        "chocadeira": {"total": 1, "ovos": [{"id": 9}]},
        "safari": {"ativo": False},
        "topCatch": {"s": "2026-12-04", "n": 3, "m": 3},
    }
    # Campos preexistentes preservados
    assert snap["evento"] == {"id": 200, "xpTreinadorPct": 100}
    assert snap["level"] == 350


def test_account_snapshot_pvp_derives_partidas_and_defaults_safely(act_env):  # noqa: F811
    _, conn, _, _ = act_env
    conn._apply_welcome({
        "estado": {
            "level": 200,
            "pvp": {"pontos": 1000, "tierId": "bronze", "vitorias": 5, "derrotas": 2},
        },
        "hunts": [],
    })
    conn.pvp.bind(conn.hunt._ws)
    snap = account_snapshot(conn)
    assert snap["pvp"]["blocker"] == "team"
    assert snap["pvp"]["teamIds"] == []
    assert snap["pvp"]["queueOn"] is False
    assert snap["pvp"]["rank"]["partidas"] == 7
    assert snap["boss"]["raid"] is None
    assert snap["boss"]["arena"] is None
    assert snap["boss"]["revives"] == 0
    assert snap["boss"]["buyRevive"] is False
    assert snap["extras"] == {
        "bicicleta": None,
        "ginasios": None,
        "ginasiosPodio": None,
        "chocadeira": None,
        "safari": None,
        "topCatch": None,
    }


def test_compact_creatures_detail_flag_and_route(act_env, monkeypatch):  # noqa: F811
    client, _, _, _ = act_env
    raw = {
        "creatures": [
            {
                "pokeId": 2050,
                "name": "Furious Scizor",
                "type1": "BUG",
                "type2": "STEEL",
                "looktype": 999,
                "experience": 13508,
                "priceNpc": 450,
                "loot": [
                    {"name": "Metal Stone", "chance": 62, "minCount": 1, "maxCount": 1},
                    {"name": "Bug Gosme", "chance": 79191.39, "minCount": 1, "maxCount": 5},
                    {"chance": 100},  # sem nome: ignorado
                ],
            }
        ]
    }
    compact = actions_api.compact_creatures(raw)
    assert compact == {
        "2050": {
            "n": "Furious Scizor",
            "t": ["BUG", "STEEL"],
            "l": ["Metal Stone", "Bug Gosme"],
            "lk": 999,
        }
    }

    detailed = actions_api.compact_creatures(raw, detail=True)
    assert detailed == {
        "2050": {
            "n": "Furious Scizor",
            "t": ["BUG", "STEEL"],
            "l": ["Metal Stone", "Bug Gosme"],
            "lk": 999,
            "xp": 13508,
            "npc": 450,
            "loot": [
                {"n": "Metal Stone", "c": 62, "min": 1, "max": 1},
                {"n": "Bug Gosme", "c": 79191.39, "min": 1, "max": 5},
            ],
        }
    }

    async def fake_load_catalog():
        return {
            "compact": compact,
            "detail": detailed,
            "full": {2050: raw["creatures"][0]},
        }

    monkeypatch.setattr(actions_api, "load_catalog", fake_load_catalog)

    r_default = client.get("/api/creatures", headers=ACT_H)
    assert r_default.status_code == 200
    assert r_default.json() == compact

    r_detail = client.get("/api/creatures?detail=true", headers=ACT_H)
    assert r_detail.status_code == 200
    assert r_detail.json() == detailed


def test_boss_auto_off_accepts_optional_key(boss_env):  # noqa: F811
    c, conn, acc_id = boss_env
    conn.estado["boss"] = {"arena": {"key": "suicune"}, "auto": True, "autoKey": "suicune"}

    r_off_empty = c.post(f"/api/bosses/{acc_id}/auto", json={"on": False, "key": ""}, headers=BOSS_H)
    assert r_off_empty.status_code == 200
    assert conn.hunt._ws.sent[-1] == {"t": "boss.auto", "ativo": False, "key": "suicune"}

    r_off_omit = c.post(f"/api/bosses/{acc_id}/auto", json={"on": False}, headers=BOSS_H)
    assert r_off_omit.status_code == 200
    assert conn.hunt._ws.sent[-1] == {"t": "boss.auto", "ativo": False, "key": "suicune"}

    # on=True continua exigindo key conhecida
    assert c.post(f"/api/bosses/{acc_id}/auto", json={"on": True, "key": ""}, headers=BOSS_H).status_code == 409
    assert c.post(f"/api/bosses/{acc_id}/auto", json={"on": True, "key": "dialga"}, headers=BOSS_H).status_code == 409
