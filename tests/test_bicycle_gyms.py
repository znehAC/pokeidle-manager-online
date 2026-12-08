"""Testes de bicicleta e ginásios no engine (connection + telemetry + actions_api)."""
from __future__ import annotations

import asyncio
import json
import time

import pytest

import actions_api
import telemetry
from connection import TIPOS_GINASIO, State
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


def test_tipos_ginasio_exact_18():
    assert len(TIPOS_GINASIO) == 18
    assert TIPOS_GINASIO == (
        "NORMAL", "FIRE", "WATER", "GRASS", "ELECTRIC", "ICE",
        "FIGHTING", "POISON", "GROUND", "FLYING", "PSYCHIC", "BUG",
        "ROCK", "GHOST", "DRAGON", "DARK", "STEEL", "FAIRY",
    )


def test_connection_equip_bicycle_event_and_unequip(env):  # noqa: F811
    _, conn, _, _ = env
    conn.estado["bicicleta"] = {
        "equipada": None,
        "equipadaRar": None,
        "trocaLiberaEm": 0,
        "intervaloTrocaMs": 300000,
        "lista": [{"id": 42, "rar": "comum", "anunciada": False}],
    }

    def on_send(frame):
        bid = frame["bicicletaId"]
        rar = "comum" if bid == 42 else None
        conn._on_battle_events({
            "t": "batalha",
            "ev": [{"k": "bicicletaEquipada", "bicicletaId": bid, "raridade": rar}],
        })

    ws = RespondingWS(on_send)
    conn.hunt._ws = ws

    res = asyncio.run(conn.equip_bicycle(42, timeout=0.2))
    assert ws.sent == [{"t": "bicicleta.equipar", "bicicletaId": 42}]
    assert res["ok"] is True
    assert res["confirmed"] is True
    assert res["refused"] is False
    assert conn.estado["bicicleta"]["equipada"] == 42
    assert conn.estado["bicicleta"]["equipadaRar"] == "comum"

    res2 = asyncio.run(conn.equip_bicycle(None, timeout=0.2))
    assert ws.sent[-1] == {"t": "bicicleta.equipar", "bicicletaId": None}
    assert res2["confirmed"] is True
    assert conn.estado["bicicleta"]["equipada"] is None
    assert conn.estado["bicicleta"]["equipadaRar"] is None


def test_connection_equip_bicycle_estado_patch_timeout_and_erro(env):  # noqa: F811
    _, conn, _, _ = env
    conn.estado["bicicleta"] = {
        "equipada": None,
        "equipadaRar": None,
        "trocaLiberaEm": 0,
        "intervaloTrocaMs": 300000,
        "lista": [{"id": 7, "rar": "rara", "anunciada": False}],
    }

    # Confirmação via patch de estado.bicicleta
    def on_patch(frame):
        conn.hunt._merge_estado_patch({
            "bicicleta": {
                "equipada": frame["bicicletaId"],
                "equipadaRar": "rara",
                "trocaLiberaEm": 1000,
                "intervaloTrocaMs": 300000,
                "lista": [{"id": 7, "rar": "rara", "anunciada": False}],
            }
        })

    conn.hunt._ws = RespondingWS(on_patch)
    res_patch = asyncio.run(conn.equip_bicycle(7, timeout=0.2))
    assert res_patch["confirmed"] is True

    # Timeout sem resposta -> confirmed: False (mesmo se equipada já era 7, não dá falso positivo)
    conn.hunt._ws = RespondingWS()
    res_to = asyncio.run(conn.equip_bicycle(7, timeout=0.06))
    assert res_to["ok"] is True
    assert res_to["confirmed"] is False
    assert res_to["refused"] is False

    # Erro bicicleta.* -> recusa estruturada imediata
    def on_erro(_frame):
        conn._check_erro({
            "t": "erro",
            "chave": "bicicleta.cooldown",
            "params": {"ms": 12000},
            "msg": "aguarde cooldown",
        })

    conn.hunt._ws = RespondingWS(on_erro)
    res_err = asyncio.run(conn.equip_bicycle(None, timeout=1.0))
    assert res_err["confirmed"] is False
    assert res_err["refused"] is True
    assert res_err["error"] == {
        "chave": "bicicleta.cooldown",
        "params": {"ms": 12000},
        "msg": "aguarde cooldown",
    }


def test_connection_gym_coexisting_keys_in_single_frame(env):  # noqa: F811
    """`t == 'ginasio'` sem subtipo: chaves info/painel/salvo/desafio/recusado podem coexistir."""
    _, conn, _, _ = env

    async def run_all():
        sent: list[dict] = []

        class BatchWS:
            async def send(self, raw: str) -> None:
                sent.append(json.loads(raw))
                if len(sent) == 2:
                    # Entrega info + painel no MESMO frame!
                    conn._on_ginasio({
                        "t": "ginasio",
                        "info": {
                            "ginasios": [{"tipo": "FIRE", "souLider": False, "lider": None, "meuTime": None}],
                            "podeRegistrar": True,
                            "pokemonEmGinasio": [],
                            "timeMax": 5,
                        },
                        "painel": {
                            "tipo": "FIRE",
                            "ranking": [],
                            "meuTime": None,
                            "minhaPos": None,
                            "total": 0,
                            "desafioCooldownMs": 0,
                            "liderDesde": None,
                        },
                    })

        conn.hunt._ws = BatchWS()
        r_info, r_panel = await asyncio.gather(
            conn.gym_info(timeout=0.3),
            conn.gym_panel("FIRE", timeout=0.3),
        )
        return sent, r_info, r_panel

    sent, r_info, r_panel = asyncio.run(run_all())
    assert sent == [{"t": "ginasio.info"}, {"t": "ginasio.painel", "tipo": "FIRE"}]
    assert r_info["confirmed"] is True
    assert r_info["info"]["timeMax"] == 5
    assert r_panel["confirmed"] is True
    assert r_panel["painel"]["tipo"] == "FIRE"


def test_connection_gym_save_challenge_refusal_and_timeout(env):  # noqa: F811
    _, conn, _, _ = env

    # Save confirmado (inclusive retirada com pokemon_ids=[])
    def on_save(frame):
        conn._on_ginasio({
            "t": "ginasio",
            "salvo": {
                "tipo": frame["tipo"],
                "pokemonIds": frame["pokemonIds"],
                "casas": frame.get("casas") or {},
            },
        })

    ws = RespondingWS(on_save)
    conn.hunt._ws = ws
    res_save = asyncio.run(conn.gym_save("WATER", [10, 20], {"10": 0, "20": 29}, timeout=0.2))
    assert ws.sent[-1] == {"t": "ginasio.salvar", "tipo": "WATER", "pokemonIds": [10, 20], "casas": {"10": 0, "20": 29}}
    assert res_save["confirmed"] is True
    assert res_save["salvo"]["pokemonIds"] == [10, 20]

    res_clear = asyncio.run(conn.gym_save("WATER", [], timeout=0.2))
    assert ws.sent[-1] == {"t": "ginasio.salvar", "tipo": "WATER", "pokemonIds": []}
    assert res_clear["confirmed"] is True

    # Challenge confirmado com derrota (venci: False) -> confirmed: True!
    def on_loss(frame):
        conn._on_ginasio({
            "t": "ginasio",
            "desafio": {
                "tipo": frame["tipo"],
                "venci": False,
                "tomouLideranca": False,
                "lider": {"nick": "Red"},
                "replay": [],
            },
        })

    conn.hunt._ws = RespondingWS(on_loss)
    res_loss = asyncio.run(conn.gym_challenge("DRAGON", timeout=0.2))
    assert res_loss["confirmed"] is True
    assert res_loss["refused"] is False
    assert res_loss["desafio"]["venci"] is False

    # Recusado + erro gin.* (ambas as ordens)
    def on_refused(_frame):
        conn._on_ginasio({"t": "ginasio", "recusado": True})
        conn._check_erro({"t": "erro", "chave": "gin.cooldown", "params": {"s": 60}, "msg": "em cooldown"})

    conn.hunt._ws = RespondingWS(on_refused)
    res_ref = asyncio.run(conn.gym_challenge("DRAGON", timeout=0.5))
    assert res_ref["confirmed"] is False
    assert res_ref["refused"] is True
    assert res_ref["error"]["chave"] == "gin.cooldown"

    # Timeout -> confirmed: False, refused: False
    conn.hunt._ws = RespondingWS()
    res_to = asyncio.run(conn.gym_save("FIRE", [1], timeout=0.06))
    assert res_to["confirmed"] is False
    assert res_to["refused"] is False


def test_telemetry_extras_public_exposes_bicicleta():
    est = {
        "ginasios": [{"tipo": "FIRE"}],
        "ginasiosPodio": [{"tipo": "FIRE", "nick": "Ash"}],
        "bicicleta": {
            "equipada": 12,
            "equipadaRar": "rara",
            "trocaLiberaEm": 1796699999000,
            "intervaloTrocaMs": 300000,
            "lista": [
                {"id": 12, "rar": "rara", "anunciada": False, "extra": "drop"},
                {"id": 15, "rar": "comum", "anunciada": True},
            ],
        },
    }
    extras = telemetry._extras_public(est)
    assert extras["ginasios"] == est["ginasios"]
    assert extras["ginasiosPodio"] == est["ginasiosPodio"]
    assert extras["bicicleta"] == {
        "equipada": 12,
        "equipadaRar": "rara",
        "trocaLiberaEm": 1796699999000,
        "intervaloTrocaMs": 300000,
        "lista": [
            {"id": 12, "rar": "rara", "anunciada": False},
            {"id": 15, "rar": "comum", "anunciada": True},
        ],
    }
    assert telemetry._extras_public({})["bicicleta"] is None


def test_api_bicycle_equip_guards_noop_confirm_and_idempotency(env, monkeypatch):  # noqa: F811
    c, conn, acc_id, _ = env
    monkeypatch.setattr(actions_api, "BICYCLE_CONFIRM_TIMEOUT_S", 0.2)
    now_ms = int(time.time() * 1000)

    # Sem auth -> 401
    assert c.post(f"/api/accounts/{acc_id}/bicycle/equip", json={"bicicleta_id": 1}).status_code == 401

    # Estado bicicleta ausente -> 409
    r_unavail = c.post(f"/api/accounts/{acc_id}/bicycle/equip", json={"bicicleta_id": 1}, headers=H)
    assert r_unavail.status_code == 409
    assert r_unavail.json()["code"] == "bicycle_unavailable"

    conn.estado["bicicleta"] = {
        "equipada": 10,
        "equipadaRar": "comum",
        "trocaLiberaEm": now_ms + 60_000,
        "intervaloTrocaMs": 300000,
        "lista": [
            {"id": 10, "rar": "comum", "anunciada": False},
            {"id": 11, "rar": "rara", "anunciada": True},
            {"id": 12, "rar": "incomum", "anunciada": False},
        ],
    }

    # No-op: bicicleta_id == equipada -> 200 confirmed: True mesmo em cooldown, zero frame WS
    r_noop = c.post(f"/api/accounts/{acc_id}/bicycle/equip", json={"bicicleta_id": 10}, headers=H)
    assert r_noop.status_code == 200
    assert r_noop.json()["confirmed"] is True
    assert r_noop.json()["noop"] is True
    assert conn.hunt._ws.sent == []

    # Não está na lista -> 404
    r_nf = c.post(f"/api/accounts/{acc_id}/bicycle/equip", json={"bicicleta_id": 999}, headers=H)
    assert r_nf.status_code == 404
    assert r_nf.json()["code"] == "bicycle_not_found"

    # Anunciada -> 409 bicycle_listed
    r_listed = c.post(f"/api/accounts/{acc_id}/bicycle/equip", json={"bicicleta_id": 11}, headers=H)
    assert r_listed.status_code == 409
    assert r_listed.json()["code"] == "bicycle_listed"

    # Cooldown ativo -> 409 bicycle_cooldown (tanto trocar quanto desequipar)
    r_cd = c.post(f"/api/accounts/{acc_id}/bicycle/equip", json={"bicicleta_id": 12}, headers=H)
    assert r_cd.status_code == 409
    assert r_cd.json()["code"] == "bicycle_cooldown"
    r_cd_none = c.post(f"/api/accounts/{acc_id}/bicycle/equip", json={"bicicleta_id": None}, headers=H)
    assert r_cd_none.status_code == 409
    assert r_cd_none.json()["code"] == "bicycle_cooldown"
    assert conn.hunt._ws.sent == []

    # Cooldown liberado -> confirma + idempotência
    conn.estado["bicicleta"]["trocaLiberaEm"] = now_ms - 1000

    def on_send(frame):
        conn._on_battle_events({
            "t": "batalha",
            "ev": [{"k": "bicicletaEquipada", "bicicletaId": frame["bicicletaId"], "raridade": "incomum"}],
        })

    ws = RespondingWS(on_send)
    conn.hunt._ws = ws
    hdr = {**H, "X-Idempotency-Key": "bike-acc1-equip-12-0001"}
    r1 = c.post(f"/api/accounts/{acc_id}/bicycle/equip", json={"bicicleta_id": 12}, headers=hdr)
    assert r1.status_code == 200
    assert r1.json()["confirmed"] is True
    assert len(ws.sent) == 1

    r2 = c.post(f"/api/accounts/{acc_id}/bicycle/equip", json={"bicicleta_id": 12}, headers=hdr)
    assert r2.status_code == 200
    assert r2.headers.get("X-Idempotent-Replay") == "true"
    assert len(ws.sent) == 1


def test_api_gyms_info_panel_save_challenge(env, monkeypatch):  # noqa: F811
    c, conn, acc_id, _ = env
    monkeypatch.setattr(actions_api, "GYM_CONFIRM_TIMEOUT_S", 0.2)

    # Auth guard
    assert c.get(f"/api/accounts/{acc_id}/gyms/info").status_code == 401
    assert c.get(f"/api/accounts/{acc_id}/gyms/FIRE/panel").status_code == 401
    assert c.post(f"/api/accounts/{acc_id}/gyms/save", json={"tipo": "FIRE", "pokemon_ids": []}).status_code == 401
    assert c.post(f"/api/accounts/{acc_id}/gyms/challenge", json={"tipo": "FIRE"}).status_code == 401

    # Validações 400
    assert c.get(f"/api/accounts/{acc_id}/gyms/FOGO/panel", headers=H).status_code == 400
    assert c.post(f"/api/accounts/{acc_id}/gyms/save", json={"tipo": "FOGO", "pokemon_ids": []}, headers=H).status_code == 400
    assert c.post(f"/api/accounts/{acc_id}/gyms/save", json={"tipo": "FIRE", "pokemon_ids": [1, 2, 3, 4, 5, 6]}, headers=H).status_code == 400
    assert c.post(f"/api/accounts/{acc_id}/gyms/save", json={"tipo": "FIRE", "pokemon_ids": [1, 1]}, headers=H).status_code == 400
    assert c.post(f"/api/accounts/{acc_id}/gyms/save", json={"tipo": "FIRE", "pokemon_ids": [1], "casas": {"1": 30}}, headers=H).status_code == 400
    assert c.post(f"/api/accounts/{acc_id}/gyms/save", json={"tipo": "FIRE", "pokemon_ids": [1], "casas": {"1": -1}}, headers=H).status_code == 400
    assert c.post(f"/api/accounts/{acc_id}/gyms/challenge", json={"tipo": "INVALID"}, headers=H).status_code == 400

    # Info + Panel + Save + Challenge (derrota = confirmed: True) + idempotência
    def on_send(frame):
        t = frame["t"]
        if t == "ginasio.info":
            conn._on_ginasio({"t": "ginasio", "info": {"ginasios": [], "podeRegistrar": True, "pokemonEmGinasio": [], "timeMax": 5}})
        elif t == "ginasio.painel":
            conn._on_ginasio({"t": "ginasio", "painel": {"tipo": frame["tipo"], "ranking": [], "meuTime": None, "minhaPos": None, "total": 0, "desafioCooldownMs": 0, "liderDesde": None}})
        elif t == "ginasio.salvar":
            conn._on_ginasio({"t": "ginasio", "salvo": {"tipo": frame["tipo"], "pokemonIds": frame["pokemonIds"], "casas": frame.get("casas") or {}}})
        elif t == "ginasio.desafiar":
            conn._on_ginasio({"t": "ginasio", "desafio": {"tipo": frame["tipo"], "venci": False, "tomouLideranca": False, "lider": {"nick": "Blue"}, "replay": []}})

    ws = RespondingWS(on_send)
    conn.hunt._ws = ws

    r_info = c.get(f"/api/accounts/{acc_id}/gyms/info", headers=H)
    assert r_info.status_code == 200
    assert r_info.json()["confirmed"] is True

    r_panel = c.get(f"/api/accounts/{acc_id}/gyms/FIRE/panel", headers=H)
    assert r_panel.status_code == 200
    assert r_panel.json()["confirmed"] is True
    assert r_panel.json()["painel"]["tipo"] == "FIRE"

    hdr_save = {**H, "X-Idempotency-Key": "gym-save-acc1-fire-0001"}
    r_save1 = c.post(f"/api/accounts/{acc_id}/gyms/save", json={"tipo": "FIRE", "pokemon_ids": [10, 20], "casas": {"10": 0, "20": 29}}, headers=hdr_save)
    assert r_save1.status_code == 200
    assert r_save1.json()["confirmed"] is True
    r_save2 = c.post(f"/api/accounts/{acc_id}/gyms/save", json={"tipo": "FIRE", "pokemon_ids": [10, 20], "casas": {"10": 0, "20": 29}}, headers=hdr_save)
    assert r_save2.status_code == 200
    assert r_save2.headers.get("X-Idempotent-Replay") == "true"

    hdr_ch = {**H, "X-Idempotency-Key": "gym-chal-acc1-fire-0001"}
    r_ch = c.post(f"/api/accounts/{acc_id}/gyms/challenge", json={"tipo": "FIRE"}, headers=hdr_ch)
    assert r_ch.status_code == 200
    assert r_ch.json()["confirmed"] is True
    assert r_ch.json()["desafio"]["venci"] is False

    # Recusa estruturada -> 409 gym_refused
    def on_refused(_frame):
        conn._check_erro({"t": "erro", "chave": "gin.cooldown", "msg": "cooldown"})
        conn._on_ginasio({"t": "ginasio", "recusado": True})

    conn.hunt._ws = RespondingWS(on_refused)
    r_ref = c.post(f"/api/accounts/{acc_id}/gyms/challenge", json={"tipo": "WATER"}, headers=H)
    assert r_ref.status_code == 409
    assert r_ref.json()["code"] == "gym_refused"
    assert r_ref.json()["chave"] == "gin.cooldown"

    # Timeout -> 200 confirmed: False
    conn.hunt._ws = RespondingWS()
    r_to = c.post(f"/api/accounts/{acc_id}/gyms/challenge", json={"tipo": "WATER"}, headers=H)
    assert r_to.status_code == 200
    assert r_to.json()["ok"] is True
    assert r_to.json()["confirmed"] is False

    # Conta offline -> 409
    conn.state = State.DISCONNECTED
    assert c.post(f"/api/accounts/{acc_id}/gyms/challenge", json={"tipo": "WATER"}, headers=H).status_code == 409


def test_api_bicycle_refused_and_timeout_and_gym_save_refused(env, monkeypatch):  # noqa: F811
    c, conn, acc_id, _ = env
    monkeypatch.setattr(actions_api, "BICYCLE_CONFIRM_TIMEOUT_S", 0.1)
    monkeypatch.setattr(actions_api, "GYM_CONFIRM_TIMEOUT_S", 0.1)
    now_ms = int(time.time() * 1000)
    conn.estado["bicicleta"] = {
        "equipada": None,
        "equipadaRar": None,
        "trocaLiberaEm": now_ms - 1000,
        "intervaloTrocaMs": 300000,
        "lista": [{"id": 5, "rar": "comum", "anunciada": False}],
    }

    # Recusa do servidor em bicicleta -> 409 bicycle_refused
    def on_bike_err(_frame):
        conn._check_erro({"t": "erro", "chave": "bicicleta.naoEncontrada", "msg": "sumiu"})

    conn.hunt._ws = RespondingWS(on_bike_err)
    r_ref = c.post(f"/api/accounts/{acc_id}/bicycle/equip", json={"bicicleta_id": 5}, headers=H)
    assert r_ref.status_code == 409
    assert r_ref.json()["code"] == "bicycle_refused"
    assert r_ref.json()["chave"] == "bicicleta.naoEncontrada"

    # Timeout em bicicleta -> 200 confirmed: False
    conn.hunt._ws = RespondingWS()
    r_to = c.post(f"/api/accounts/{acc_id}/bicycle/equip", json={"bicicleta_id": 5}, headers=H)
    assert r_to.status_code == 200
    assert r_to.json()["ok"] is True
    assert r_to.json()["confirmed"] is False

    # Recusa em gyms/save -> 409 gym_refused
    def on_save_ref(_frame):
        conn._on_ginasio({"t": "ginasio", "recusado": True})

    conn.hunt._ws = RespondingWS(on_save_ref)
    r_sref = c.post(f"/api/accounts/{acc_id}/gyms/save", json={"tipo": "FIRE", "pokemon_ids": [1]}, headers=H)
    assert r_sref.status_code == 409
    assert r_sref.json()["code"] == "gym_refused"
    assert r_sref.json()["recusado"] is True

    # Timeout em gyms/save -> 200 confirmed: False
    conn.hunt._ws = RespondingWS()
    r_sto = c.post(f"/api/accounts/{acc_id}/gyms/save", json={"tipo": "FIRE", "pokemon_ids": [1]}, headers=H)
    assert r_sto.status_code == 200
    assert r_sto.json()["ok"] is True
    assert r_sto.json()["confirmed"] is False


def test_recv_loop_routes_ginasio_frames(env):  # noqa: F811
    _, conn, _, _ = env

    class FakeRecvWS:
        def __init__(self, frames):
            self._frames = [json.dumps(f) for f in frames]

        def __aiter__(self):
            return self

        async def __anext__(self):
            if not self._frames:
                raise StopAsyncIteration
            return self._frames.pop(0)

    async def run_recv():
        fut = asyncio.get_running_loop().create_future()
        conn._gym_waiters["info"].append((None, fut))
        ws = FakeRecvWS([{"t": "ginasio", "info": {"ginasios": [], "podeRegistrar": True, "pokemonEmGinasio": [], "timeMax": 5}}])
        await conn._recv_loop(ws)
        return await fut

    res = asyncio.run(run_recv())
    assert res["confirmed"] is True
    assert res["data"]["timeMax"] == 5
