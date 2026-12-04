from telemetry import account_snapshot

from tests.test_actions_api import env  # noqa: F401


def test_account_snapshot_exposes_multipliers(env):  # noqa: F811
    _, conn, _, _ = env
    conn._apply_welcome({
        "estado": {
            "level": 300,
            "evento": {"id": "evt-xp", "nome": "Double XP", "terminaEm": 9_999_999_999_999},
            "guildBonusPct": 15,
            "bonusXp": {
                "tr": 1.2,
                "pk": 1.2,
                "partes": [{"id": "raid", "tr": 1.2, "farm": 5, "ate": 9_999_999_999_999}],
            },
        },
        "hunts": [],
        "tiposBoost": [{"tipo": "FIRE", "mult": 1.25}],
    })
    conn.boss.raid = {"bonus": {"max": 25, "xpMax": 20, "farmMax": 5, "horas": 12}}

    snap = account_snapshot(conn)
    assert snap["evento"] == {"id": "evt-xp", "nome": "Double XP", "terminaEm": 9_999_999_999_999}
    assert snap["guildBonusPct"] == 15
    assert snap["tiposBoost"] == [{"tipo": "FIRE", "mult": 1.25}]
    assert snap["raidBonus"]["max"] == 25
    assert snap["raidBonus"]["active"]["id"] == "raid"


def test_account_snapshot_multipliers_defaults(env):  # noqa: F811
    _, conn, _, _ = env
    snap = account_snapshot(conn)
    assert snap["evento"] is None
    assert snap["guildBonusPct"] == 0
    assert snap["tiposBoost"] == []
    assert snap["raidBonus"] is None
