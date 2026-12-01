"""Vínculo Twitch/Kick do jogo: `welcome.estado.twitch/kick` chega verbatim ao
`account_snapshot` da telemetria — e, por ele, ao `mesa_state` (o watcher grava o
frame da telemetria verbatim). Antes do primeiro welcome os dois são `null`.
"""
from config import AccountConfig, Settings
from connection import AccountConnection
from telemetry import account_snapshot, delta_message

ACC = AccountConfig(index=1, nick="Ash", token="tok_" + "a" * 20, device_id="dev-12345678", proxy=None)
SET = Settings("wss://x.example", frozenset({4001}), [])

TWITCH = {"login": "zneh_1", "vinculado": True, "pct": 15, "minutos": 60}
KICK = {"login": "zneh_1", "vinculado": True, "pct": 15, "minutos": 60}


def _conn():
    return AccountConnection(ACC, SET)


def _welcome(twitch=None, kick=None, **top):
    estado = {"level": 63, "twitch": twitch, "kick": kick}
    estado.update(top)
    return {"t": "welcome", "estado": estado, "hunts": []}


def test_links_are_null_before_any_welcome():
    snap = account_snapshot(_conn())
    assert snap["twitch"] is None
    assert snap["kick"] is None


def test_welcome_links_reach_snapshot_verbatim():
    conn = _conn()
    conn._apply_welcome(_welcome(TWITCH, KICK))
    snap = account_snapshot(conn)
    assert snap["twitch"] == TWITCH and snap["kick"] == KICK


def test_eu_is_a_fallback_when_top_level_is_absent():
    conn = _conn()
    conn._apply_welcome({"estado": {"eu": {"twitch": TWITCH, "kick": KICK}}})
    snap = account_snapshot(conn)
    assert snap["twitch"] == TWITCH and snap["kick"] == KICK


def test_reconnect_replaces_the_old_links():
    conn = _conn()
    conn._apply_welcome(_welcome(TWITCH, KICK))
    new = {"login": "zneh_9", "vinculado": True}
    conn._apply_welcome(_welcome(new, None))
    snap = account_snapshot(conn)
    assert snap["twitch"] == new
    assert snap["kick"] is None


def test_links_travel_on_the_telemetry_frame_the_watcher_persists():
    # o watcher faz Mesa.apply(account, payload) e grava o frame verbatim em
    # mesa_state: o campo precisa estar tanto no 1º frame cheio quanto no delta.
    conn = _conn()
    conn._apply_welcome(_welcome(TWITCH, KICK))
    snap = {"type": "snapshot", "ts": 1, "accounts": [account_snapshot(conn)]}

    first, last, _, _ = delta_message(snap, {}, [])
    assert first["accounts"][0]["twitch"] == TWITCH
    assert first["accounts"][0]["kick"] == KICK

    conn._apply_welcome(_welcome(None, None))
    snap2 = {"type": "snapshot", "ts": 2, "accounts": [account_snapshot(conn)]}
    delta, _, _, _ = delta_message(snap2, last, [])
    assert delta["accounts"][0]["twitch"] is None
    assert delta["accounts"][0]["kick"] is None
