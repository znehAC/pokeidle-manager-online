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
    assert "bonus" not in tw, "bonus vazio é ausência: chave omitida"
    assert "recusa" not in tw and "bonusCanal" not in tw


def test_bonus_ate_zero_no_welcome_e_ausencia_no_snapshot():
    """SHOULD-FIX (a): o shape real `{xp:0,captura:0,shiny:0}` não é bônus."""
    conn = _conn(_welcome(eu={"twitch": {
        **EU_TWITCH, "bonus": {"xp": 0, "captura": 0, "shiny": -5}}}))
    tw = account_snapshot(conn)["twitch"]
    assert "bonus" not in tw, "epoch 0/negativo não pode virar bônus publicado"
    assert "bonusCanal" not in tw


def test_bonus_frame_ate_nao_positivo_nao_e_armazenado_nem_publicado():
    """SHOULD-FIX (a): frame 0/negativo é ausência, não bônus."""
    conn = _conn(_welcome(eu={"twitch": {**EU_TWITCH, "bonus": {}}}))
    _feed(conn,
          {"t": "twitchBonus", "tipo": "xp", "canal": "pokeidle", "ate": 0},
          {"t": "kickBonus", "tipo": "xp", "canal": "pokeidle", "ate": -5})
    snap = account_snapshot(conn)
    assert "bonus" not in snap["twitch"]
    assert "bonus" not in (snap["kick"] or {})
    assert conn.lives_bonus == {"twitch": {}, "kick": {}}


def test_bonus_mais_velho_nao_regride_o_mais_novo():
    """SHOULD-FIX (b): `ate` é epoch absoluto; frame atrasado não sobrescreve."""
    conn = _conn(_welcome(eu={"twitch": {**EU_TWITCH, "bonus": {}}}))
    _feed(conn,
          {"t": "twitchBonus", "tipo": "xp", "canal": "novo", "ate": ATE})
    # frame fora de ordem, mais velho: nem o epoch nem o canal regridem
    _feed(conn, {"t": "twitchBonus", "tipo": "xp", "canal": "velho",
                 "ate": ATE - 60_000})
    tw = account_snapshot(conn)["twitch"]
    assert tw["bonus"]["xp"] == ATE
    assert tw["bonusCanal"]["xp"] == "novo"
    # welcome traz o bônus real; frame atrasado anterior a ele também não regride
    conn._apply_welcome(_welcome(eu={"twitch": {
        **EU_TWITCH, "bonus": {"captura": ATE}}}))
    _feed(conn, {"t": "twitchBonus", "tipo": "captura", "canal": "velho",
                 "ate": ATE - 120_000})
    assert account_snapshot(conn)["twitch"]["bonus"]["captura"] == ATE


def test_captura_dump_off_mantem_o_snapshot_identico(monkeypatch, tmp_path):
    """Fatia A desligada não muda o caminho normal do welcome nem do handler."""
    frames = [
        {"t": "twitchBonus", "tipo": "xp", "canal": "pokeidle", "ate": ATE},
        {"t": "twitchRecusa", "motivo": "proprioCanal", "canal": "zneh_1"},
    ]
    monkeypatch.delenv(lives_capture.ENV, raising=False)
    desligada = _conn(_welcome(eu={"twitch": EU_TWITCH}))
    _feed(desligada, *frames)
    snapshot_desligada = account_snapshot(desligada)

    monkeypatch.setenv(lives_capture.ENV, "1")
    monkeypatch.setattr(lives_capture, "data_dir", lambda: str(tmp_path))
    ligada = _conn(_welcome(eu={"twitch": EU_TWITCH}))
    _feed(ligada, *frames)
    snapshot_ligada = account_snapshot(ligada)

    assert (tmp_path / lives_capture.FILE_NAME).exists(), "o dump ligado gravou"
    assert snapshot_desligada == snapshot_ligada


def test_loja_boosts_reach_the_snapshot():
    conn = _conn(_welcome(eu={"twitch": EU_TWITCH},
                          loja={"boosts": {"xp": ATE}, "boostsPausados": {},
                                "vipAte": ATE}))
    assert account_snapshot(conn)["loja"] == {
        "boosts": {"xp": ATE}, "boostsPausados": {}, "vipAte": ATE}
    sem_loja = _conn(_welcome(eu={"twitch": EU_TWITCH}))
    assert "loja" not in account_snapshot(sem_loja)


def test_lives_events_inside_batalha_ev(monkeypatch, tmp_path):
    """No servidor real (app.js aoEvento), twitchBonus/kickBonus/Recusa chegam
    dentro de `batalha.ev` com chave `k` (não como frame top-level `t`)."""
    monkeypatch.setenv(lives_capture.ENV, "1")
    monkeypatch.setattr(lives_capture, "data_dir", lambda: str(tmp_path))
    eu_twitch = {k: v for k, v in EU_TWITCH.items() if k != "bonus"}
    eu_kick = {"vinculado": True, "login": "zneh_1", "pct": 15, "minutos": 60}
    conn = _conn(_welcome(eu={"twitch": eu_twitch, "kick": eu_kick}))
    _feed(
        conn,
        {
            "t": "batalha",
            "ev": [
                {"k": "twitchBonus", "tipo": "xp", "canal": "rodil", "ate": ATE},
                {"k": "kickBonus", "tipo": "captura", "canal": "yetz", "ate": ATE + 60_000},
                {"k": "twitchRecusa", "motivo": "proprioCanal", "canal": "zneh_1"},
            ],
        },
    )
    snap = account_snapshot(conn)
    assert snap["twitch"]["bonus"] == {"xp": ATE}
    assert snap["twitch"]["bonusCanal"] == {"xp": "rodil"}
    assert snap["twitch"]["recusa"] == {"motivo": "proprioCanal", "canal": "zneh_1"}
    assert snap["kick"]["bonus"] == {"captura": ATE + 60_000}
    assert snap["kick"]["bonusCanal"] == {"captura": "yetz"}
    linhas = (tmp_path / lives_capture.FILE_NAME).read_text().splitlines()
    assert len(linhas) == 3
