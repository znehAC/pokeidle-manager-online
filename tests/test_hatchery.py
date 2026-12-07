"""Testes da chocadeira de Mystery Eggs (connection.place_egg + POST /api/accounts/{acc_id}/hatchery/place)."""
from __future__ import annotations

import asyncio
import json

import pytest

import actions_api
from connection import State
from tests.test_actions_api import H, env  # noqa: F401


class RespondingWS:
    """Fake WS que registra frames e executa um callback opcional ao enviar."""

    def __init__(self, on_send=None):
        self.sent: list[dict] = []
        self._on_send = on_send

    async def send(self, raw: str) -> None:
        frame = json.loads(raw)
        self.sent.append(frame)
        if self._on_send is not None:
            self._on_send(frame)


def test_connection_place_egg_validation_and_offline(env):  # noqa: F811
    _, conn, _, _ = env
    conn.estado["chocadeira"] = {"total": 1, "ovos": []}
    conn.estado["items"] = {"70091": 1}

    for bad_ovo in ("p1", "p5", "", "P2", None, 123):
        with pytest.raises(ValueError):
            asyncio.run(conn.place_egg(0, bad_ovo, timeout=0.05))
    for bad_slot in (-1, True, False, "0", 1.5):
        with pytest.raises(ValueError):
            asyncio.run(conn.place_egg(bad_slot, "p2", timeout=0.05))
    assert conn.hunt._ws.sent == []

    conn.state = State.DISCONNECTED
    with pytest.raises(RuntimeError, match="offline"):
        asyncio.run(conn.place_egg(0, "p2", timeout=0.05))


def test_connection_place_egg_confirmed_by_battle_event(env):  # noqa: F811
    _, conn, _, _ = env
    conn.estado["chocadeira"] = {"total": 1, "ovos": []}

    def on_send(frame):
        conn._on_battle_events({
            "t": "batalha",
            "ev": [{"k": "ovoColocado", "ovo": frame["ovo"], "slot": frame["slot"], "fim": 1796634000000}],
        })

    ws = RespondingWS(on_send)
    conn.hunt._ws = ws

    res = asyncio.run(conn.place_egg(0, "p2", timeout=0.2))
    assert ws.sent == [{"t": "chocadeira.colocar", "slot": 0, "ovo": "p2"}]
    assert res["ok"] is True
    assert res["confirmed"] is True
    assert res["slot"] == 0
    assert res["ovo"] == "p2"


def test_connection_place_egg_confirmed_by_estado_patch(env):  # noqa: F811
    _, conn, _, _ = env
    conn.estado["chocadeira"] = {"total": 2, "ovos": []}

    def on_send(frame):
        conn.hunt._merge_estado_patch({
            "chocadeira": {
                "total": 2,
                "ovos": [{"slot": frame["slot"], "ovo": frame["ovo"], "inicio": 100, "fim": 200}],
            }
        })

    ws = RespondingWS(on_send)
    conn.hunt._ws = ws

    res = asyncio.run(conn.place_egg(1, "shiny", timeout=0.2))
    assert ws.sent == [{"t": "chocadeira.colocar", "slot": 1, "ovo": "shiny"}]
    assert res["ok"] is True
    assert res["confirmed"] is True
    assert res["chocadeira"]["ovos"][0]["ovo"] == "shiny"


def test_connection_place_egg_timeout_and_no_false_positive(env):  # noqa: F811
    _, conn, _, _ = env
    # Mesmo se o slot já tivesse um ovo antigo antes da chamada, ignorar frame não confirma.
    conn.estado["chocadeira"] = {
        "total": 1,
        "ovos": [{"slot": 0, "ovo": "p2", "inicio": 10, "fim": 20}],
    }
    ws = RespondingWS()
    conn.hunt._ws = ws

    res = asyncio.run(conn.place_egg(0, "p2", timeout=0.06))
    assert ws.sent == [{"t": "chocadeira.colocar", "slot": 0, "ovo": "p2"}]
    assert res["ok"] is True
    assert res["confirmed"] is False


def test_connection_place_egg_server_error_breaks_without_false_positive(env):  # noqa: F811
    _, conn, _, _ = env
    conn.estado["chocadeira"] = {"total": 1, "ovos": []}

    def on_send(_frame):
        conn._check_erro({"t": "erro", "chave": "chocadeira.slotOcupado"})

    ws = RespondingWS(on_send)
    conn.hunt._ws = ws

    res = asyncio.run(conn.place_egg(0, "p2", timeout=1.0))
    assert res["ok"] is True
    assert res["confirmed"] is False


def test_connection_ovo_chocou_event_logged_without_bumping_seq(env):  # noqa: F811
    _, conn, _, _ = env
    before = conn.hatchery_seq
    conn._on_battle_events({
        "t": "batalha",
        "ev": [{
            "k": "ovoChocou",
            "ovo": "p2",
            "slot": 0,
            "pokemon": {"speciesId": 133, "nome": "Eevee", "level": 1, "shiny": False},
        }],
    })
    assert conn.hatchery_seq == before


def test_api_hatchery_place_auth_and_pydantic_validation(env):  # noqa: F811
    c, _, acc_id, _ = env
    assert c.post(f"/api/accounts/{acc_id}/hatchery/place", json={"slot": 0, "ovo": "p2"}).status_code == 401
    assert c.post(f"/api/accounts/{acc_id}/hatchery/place", json={"slot": 0, "ovo": "p1"}, headers=H).status_code == 422
    assert c.post(f"/api/accounts/{acc_id}/hatchery/place", json={"slot": -1, "ovo": "p2"}, headers=H).status_code == 422
    assert c.post(f"/api/accounts/{acc_id}/hatchery/place", json={"slot": 6, "ovo": "p2"}, headers=H).status_code == 422
    assert c.post(f"/api/accounts/{acc_id}/hatchery/place", json={"slot": True, "ovo": "p2"}, headers=H).status_code == 422


def test_api_hatchery_place_prevalidations(env):  # noqa: F811
    c, conn, acc_id, _ = env
    conn.estado["items"] = {"70091": 1, "70092": 0}

    # Conta inexistente -> 404
    r_nf = c.post("/api/accounts/999/hatchery/place", json={"slot": 0, "ovo": "p2"}, headers=H)
    assert r_nf.status_code == 404

    # Estado chocadeira ausente -> 409
    r_unavail = c.post(f"/api/accounts/{acc_id}/hatchery/place", json={"slot": 0, "ovo": "p2"}, headers=H)
    assert r_unavail.status_code == 409
    assert r_unavail.json()["code"] == "chocadeira_unavailable"

    # Slot bloqueado/pago (slot >= total) -> 400 estruturado, zero frame WS
    conn.estado["chocadeira"] = {"total": 1, "ovos": []}
    r_locked = c.post(f"/api/accounts/{acc_id}/hatchery/place", json={"slot": 1, "ovo": "p2"}, headers=H)
    assert r_locked.status_code == 400
    assert r_locked.json()["code"] == "slot_locked"

    # Slot ocupado -> 409 estruturado, zero frame WS
    conn.estado["chocadeira"] = {"total": 1, "ovos": [{"slot": 0, "ovo": "p2", "inicio": 1, "fim": 2}]}
    r_occ = c.post(f"/api/accounts/{acc_id}/hatchery/place", json={"slot": 0, "ovo": "p2"}, headers=H)
    assert r_occ.status_code == 409
    assert r_occ.json()["code"] == "slot_occupied"

    # Ovo ausente no inventário -> 400 estruturado, zero frame WS
    conn.estado["chocadeira"] = {"total": 1, "ovos": []}
    r_no_egg = c.post(f"/api/accounts/{acc_id}/hatchery/place", json={"slot": 0, "ovo": "p3"}, headers=H)
    assert r_no_egg.status_code == 400
    assert r_no_egg.json()["code"] == "egg_unavailable"

    # Conta offline -> 409
    conn.state = State.DISCONNECTED
    r_off = c.post(f"/api/accounts/{acc_id}/hatchery/place", json={"slot": 0, "ovo": "p2"}, headers=H)
    assert r_off.status_code == 409
    assert conn.hunt._ws.sent == []


def test_api_hatchery_place_confirmed_and_idempotent(env, monkeypatch):  # noqa: F811
    c, conn, acc_id, _ = env
    monkeypatch.setattr(actions_api, "HATCHERY_CONFIRM_TIMEOUT_S", 0.3)
    conn.estado["chocadeira"] = {"total": 1, "ovos": []}
    conn.estado["items"] = {"70091": 1}

    def on_send(frame):
        conn.estado["chocadeira"] = {
            "total": 1,
            "ovos": [{"slot": frame["slot"], "ovo": frame["ovo"], "inicio": 1000, "fim": 22600000}],
        }
        conn._on_battle_events({
            "t": "batalha",
            "ev": [{"k": "ovoColocado", "ovo": frame["ovo"], "slot": frame["slot"], "fim": 22600000}],
        })

    ws = RespondingWS(on_send)
    conn.hunt._ws = ws

    hdr = {**H, "X-Idempotency-Key": "hatchery-acc1-slot0-p2-0001"}
    r1 = c.post(f"/api/accounts/{acc_id}/hatchery/place", json={"slot": 0, "ovo": "p2"}, headers=hdr)
    assert r1.status_code == 200
    body1 = r1.json()
    assert body1 == {
        "ok": True,
        "confirmed": True,
        "account": f"acc{conn.acc.index}",
        "slot": 0,
        "ovo": "p2",
        "chocadeira": {
            "total": 1,
            "ovos": [{"slot": 0, "ovo": "p2", "inicio": 1000, "fim": 22600000}],
        },
    }
    assert len(ws.sent) == 1

    # Replay com a mesma X-Idempotency-Key devolve a mesma resposta sem reenviar frame WS
    r2 = c.post(f"/api/accounts/{acc_id}/hatchery/place", json={"slot": 0, "ovo": "p2"}, headers=hdr)
    assert r2.status_code == 200
    assert r2.headers.get("X-Idempotent-Replay") == "true"
    assert r2.json() == body1
    assert len(ws.sent) == 1


def test_api_hatchery_place_timeout_returns_confirmed_false(env, monkeypatch):  # noqa: F811
    c, conn, acc_id, _ = env
    monkeypatch.setattr(actions_api, "HATCHERY_CONFIRM_TIMEOUT_S", 0.08)
    conn.estado["chocadeira"] = {"total": 1, "ovos": []}
    conn.estado["items"] = {"70091": 1}
    ws = RespondingWS()
    conn.hunt._ws = ws

    r = c.post(f"/api/accounts/{acc_id}/hatchery/place", json={"slot": 0, "ovo": "p2"}, headers=H)
    assert r.status_code == 200
    body = r.json()
    assert body["ok"] is True
    assert body["confirmed"] is False
    assert body["account"] == f"acc{conn.acc.index}"
    assert body["slot"] == 0
    assert body["ovo"] == "p2"
    assert body["chocadeira"] == {"total": 1, "ovos": []}
    assert ws.sent == [{"t": "chocadeira.colocar", "slot": 0, "ovo": "p2"}]
