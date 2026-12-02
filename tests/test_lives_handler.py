"""Fatia B: handler dos frames de lives no `_recv_loop` → snapshot.

Shape do bundle 1.503.6 (confirmado no app.js; **a confirmar com frame real**):
- `twitchBonus`/`kickBonus` = `{t, tipo, canal, ate}`, tipo ∈ {xp, captura, shiny};
- `twitchRecusa`/`kickRecusa` = `{t, motivo: 'proprioCanal', canal}`.

O estado do jogo (`estado.eu.twitch`) só se atualiza no próximo welcome: o que o
handler guarda é a única fonte em tempo real do bônus/recusa, e é o que o
classificador do plano de controle transforma em evento tipado no Diário.
"""
import asyncio
import json

import lives_capture
from config import AccountConfig, Settings
from connection import AccountConnection
from telemetry import account_snapshot, delta_message

ACC = AccountConfig(index=1, nick="Ash", token="tok_" + "a" * 20,
                    device_id="dev-12345678", proxy=None)
SET = Settings("wss://x.example", frozenset({4001}), [])

ATE = 1_796_200_000_000

# Shape real de `estado.eu.twitch` (app.js 42814-42875), com o placar de
# espectadores que o snapshot não publica.
EU_TWITCH = {
    "vinculado": True,
    "login": "zneh_1",
    "pct": 15,
    "minutos": 60,
    "recompensas": [{"tipo": "xp", "custo": 120},
                    {"tipo": "captura", "custo": 300},
                    {"tipo": "shiny", "custo": 900}],
    "pacotes": [{"minutos": 60, "custo": 120}],
    "oficiais": [
        {"nome": "PokeIdle", "login": "pokeidle", "aoVivo": True,
         "ativo": True, "espectadores": 12345},
        {"nome": "Outro", "login": "outro", "aoVivo": False,
         "ativo": True, "espectadores": 7},
    ],
    "bonus": {"captura": ATE},
    "streamer": {"ativo": True, "nome": "PokeIdle", "login": "pokeidle"},
}


class FakeWS:
    def __init__(self, frames):
        self._frames = frames

    def __aiter__(self):
        async def gen():
            for f in self._frames:
                yield json.dumps(f)
        return gen()


def _conn(welcome=None):
    conn = AccountConnection(ACC, SET)
    if welcome is not None:
        conn._apply_welcome(welcome)
    return conn


def _feed(conn, *frames):
    asyncio.run(conn._recv_loop(FakeWS(list(frames))))


def _welcome(**estado):
    return {"t": "welcome", "estado": estado, "hunts": []}


def test_eu_state_reaches_the_snapshot_without_espectadores():
    conn = _conn(_welcome(eu={"twitch": EU_TWITCH}))
    snap = account_snapshot(conn)
    tw = snap["twitch"]
    assert tw["vinculado"] is True and tw["login"] == "zneh_1"
    assert tw["pct"] == 15 and tw["minutos"] == 60
    assert tw["recompensas"][0] == {"tipo": "xp", "custo": 120}
    assert [o["login"] for o in tw["oficiais"]] == ["pokeidle", "outro"]
    assert all("espectadores" not in o for o in tw["oficiais"]), \
        "placar de espectadores é ~10 KB de ruído por reconnect"
    assert tw["bonus"] == {"captura": ATE}


def test_bonus_frame_updates_the_snapshot_without_waiting_for_welcome():
    conn = _conn(_welcome(eu={"twitch": EU_TWITCH}))
    _feed(conn, {"t": "twitchBonus", "tipo": "xp", "canal": "pokeidle", "ate": ATE})
    tw = account_snapshot(conn)["twitch"]
    assert tw["bonus"]["xp"] == ATE, "bônus do socket tem que sobrepor o do welcome"
    assert tw["bonusCanal"]["xp"] == "pokeidle"
    assert tw["bonus"]["captura"] == ATE, "o bônus antigo do estado continua"


def test_recusa_frame_is_recorded_with_the_reason():
    conn = _conn(_welcome(eu={"twitch": EU_TWITCH}))
    _feed(conn, {"t": "twitchRecusa", "motivo": "proprioCanal", "canal": "zneh_1"})
    assert account_snapshot(conn)["twitch"]["recusa"] == {
        "motivo": "proprioCanal", "canal": "zneh_1"}


def test_handler_runs_even_with_the_dump_off(monkeypatch):
    monkeypatch.delenv(lives_capture.ENV, raising=False)
    conn = _conn(_welcome(eu={"twitch": EU_TWITCH}))
    _feed(conn, {"t": "kickBonus", "tipo": "shiny", "canal": "pokeidle", "ate": ATE})
    assert account_snapshot(conn)["kick"]["bonus"]["shiny"] == ATE


def test_identical_repeated_bonus_changes_nothing():
    conn = _conn(_welcome(eu={"twitch": EU_TWITCH}))
    frame = {"t": "twitchBonus", "tipo": "xp", "canal": "pokeidle", "ate": ATE}
    _feed(conn, frame)
    first = account_snapshot(conn)
    _feed(conn, frame)
    second = account_snapshot(conn)
    assert first["twitch"] == second["twitch"]
    _, _, _, changed = delta_message(
        {"type": "snapshot", "ts": 1, "accounts": [first]}, {}, [])
    segunda, _, _, changed2 = delta_message(
        {"type": "snapshot", "ts": 2, "accounts": [second]},
        {first["id"]: first}, [first["id"]])
    assert changed is True and changed2 is False
    assert segunda["accounts"] == [], "frame idêntico não pode gerar delta"


def test_malformed_frames_are_ignored():
    conn = _conn(_welcome(eu={"twitch": EU_TWITCH,
                              "kick": {"vinculado": True, "login": "zneh_1"}}))
    _feed(conn,
          {"t": "twitchBonus", "tipo": "", "ate": ATE},
          {"t": "twitchBonus", "tipo": "xp"},
          {"t": "twitchRecusa"},
          {"t": "kickBonus", "tipo": "xp", "ate": True})
    tw = account_snapshot(conn)["twitch"]
    assert tw["bonus"] == {"captura": ATE}
    assert "bonusCanal" not in tw and "recusa" not in tw
    assert "bonus" not in account_snapshot(conn)["kick"]


def test_a_new_welcome_resets_what_came_from_the_socket():
    conn = _conn(_welcome(eu={"twitch": EU_TWITCH}))
    _feed(conn,
          {"t": "twitchBonus", "tipo": "xp", "canal": "pokeidle", "ate": ATE},
          {"t": "twitchRecusa", "motivo": "proprioCanal", "canal": "zneh_1"})
    conn._apply_welcome(_welcome(eu={"twitch": {**EU_TWITCH, "bonus": {}}}))
    tw = account_snapshot(conn)["twitch"]
    assert tw["bonus"] == {}
    assert "recusa" not in tw and "bonusCanal" not in tw


def test_loja_boosts_reach_the_snapshot():
    conn = _conn(_welcome(eu={"twitch": EU_TWITCH},
                          loja={"boosts": {"xp": ATE}, "boostsPausados": {},
                                "vipAte": ATE}))
    assert account_snapshot(conn)["loja"] == {
        "boosts": {"xp": ATE}, "boostsPausados": {}, "vipAte": ATE}
    sem_loja = _conn(_welcome(eu={"twitch": EU_TWITCH}))
    assert "loja" not in account_snapshot(sem_loja)
