"""Idempotência das rotas de escrita (P2): X-Idempotency-Key, tabela `commands`, replay sem efeito."""
import asyncio
import json
import sqlite3
import threading
import types

import pytest
from fastapi.testclient import TestClient

import idempotency
from auth import Auth
from config import build_account_config
from connection import AccountConnection, State
from manager import AccountManager
from notify import DailyStats, Notifier
from store import Store
from telemetry import create_app

APIKEY = "chave-de-teste"
H = {"Authorization": f"Bearer {APIKEY}"}
TOKEN = "tok_" + "w" * 30


def hk(n: int) -> dict:
    """Headers de login + uma chave de idempotência (8–200 chars)."""
    return {**H, "X-Idempotency-Key": f"teste-idem-{n:08d}"}


class FakeWS:
    def __init__(self):
        self.sent = []

    async def send(self, raw):
        self.sent.append(json.loads(raw))


def buy_body(acc_id: int, **extra) -> dict:
    return {"listing_id": 7, "qty": 2, "price": 10, "moeda": "gold", "account_id": acc_id, **extra}


@pytest.fixture
def env(store, tmp_path, monkeypatch):
    mgr = AccountManager(store, Notifier(""), DailyStats(path=str(tmp_path / "d.json")))

    def fake_spawn(self, row):  # conexão real do projeto, mas sem rede
        conn = AccountConnection(build_account_config(row), self.settings(), self.notifier, self.daily)
        self._conns[conn.acc.index] = conn

    monkeypatch.setattr(AccountManager, "_spawn", fake_spawn)
    acc1 = mgr.add({"nick": "Ash", "token": TOKEN, "device_id": "dev-12345678"})
    acc2 = mgr.add({"nick": "Misty", "token": TOKEN, "device_id": "dev-87654321"})
    for acc_id in (acc1, acc2):
        conn = mgr.get(acc_id)
        conn.state = State.ONLINE
        conn.hunt._ws = FakeWS()
        conn.shop._ws = conn.hunt._ws      # mesmo "socket": o que shop/equip enviam cai na mesma lista
        conn.market.bind(FakeWS())         # market.online = há socket
        conn.estado.update({
            "level": 300, "huntSlug": "shellder", "balls": {"1": 50, "4": 0}, "items": {"200": 9, "70000": 3, "205": 0},
            "automation": {"autoPotion": True, "potionIds": [200], "ballIds": [1], "autoRevive": False},
            "boss": {"arena": None, "auto": False},
        })
    app = create_app(mgr.connections, Auth(store, exposed=False, env_token=APIKEY), manager=mgr, store=store)
    return types.SimpleNamespace(client=TestClient(app), app=app, mgr=mgr, acc1=acc1, acc2=acc2, store=store)


def _count_commands(store: Store) -> int:
    return store._db.execute("SELECT COUNT(*) FROM commands").fetchone()[0]


# ------------------------------------------------------------ dinheiro (obrigatório)
def test_market_buy_with_same_key_enters_the_raffle_once(env):
    conn = env.mgr.get(env.acc1)
    ws = conn.market._ws
    calls = []

    async def comprar(listing_id, qtd, preco, moeda):
        calls.append((listing_id, qtd, preco, moeda))
        await ws.send(json.dumps({"t": "market.comprar", "id": listing_id}))
        return {"status": "comprado", "total": preco * qtd}

    conn.market.comprar = comprar
    r1 = env.client.post("/api/market/buy", json=buy_body(env.acc1), headers=hk(1))
    r2 = env.client.post("/api/market/buy", json=buy_body(env.acc1), headers=hk(1))
    assert r1.status_code == r2.status_code == 200
    assert r1.json() == r2.json() == {"status": "comprado", "total": 20}
    assert len(calls) == 1
    assert [m["t"] for m in ws.sent].count("market.comprar") == 1
    assert len(env.store.market_log(10)) == 1
    assert "X-Idempotent-Replay" not in r1.headers
    assert r2.headers["X-Idempotent-Replay"] == "true"


def test_sell_depot_with_same_key_sells_once(env):
    conn = env.mgr.get(env.acc1)
    calls = []

    async def sell():
        calls.append(1)
        return {"label": "Magikarp", "qty": 3, "gained": 100}

    conn.shop.sell_all_pokemons = sell
    url = "/api/sell-depot"
    params = {"account": f"acc{env.acc1}"}
    r1 = env.client.post(url, params=params, headers=hk(2))
    r2 = env.client.post(url, params=params, headers=hk(2))
    assert r1.status_code == r2.status_code == 200
    assert r1.json() == r2.json()
    assert len(calls) == 1
    assert r2.headers["X-Idempotent-Replay"] == "true"


def test_revive_with_same_key_charges_once(env):
    conn = env.mgr.get(env.acc1)
    buys = []

    async def buy(kind, item_id, qty):
        buys.append((kind, item_id, qty))
        return True

    conn.shop.buy = buy
    updates = []
    real_update = env.store.update_account
    env.store.update_account = lambda acc, changes: (updates.append(acc), real_update(acc, changes))
    r1 = env.client.post(f"/api/bosses/{env.acc1}/revive", json={"on": True}, headers=hk(3))
    r2 = env.client.post(f"/api/bosses/{env.acc1}/revive", json={"on": True}, headers=hk(3))
    assert r1.status_code == r2.status_code == 200
    assert buys == [("item", 205, 100)]
    assert updates == [env.acc1]
    assert r2.headers["X-Idempotent-Replay"] == "true"


def test_equip_with_same_key_does_not_restock_twice(env):
    conn = env.mgr.get(env.acc1)
    restocks = []

    async def restock(kind):
        restocks.append(kind)

    conn.restock_now = restock
    body = {"kind": "ball", "id": 4}
    r1 = env.client.post(f"/api/accounts/{env.acc1}/equip", json=body, headers=hk(4))
    r2 = env.client.post(f"/api/accounts/{env.acc1}/equip", json=body, headers=hk(4))
    assert r1.status_code == r2.status_code == 200
    assert r1.json()["willBuy"] is True
    assert restocks == ["ball"]
    assert [m["t"] for m in conn.hunt._ws.sent].count("auto.set") == 1
    assert r2.headers["X-Idempotent-Replay"] == "true"


def test_missing_key_on_money_route_returns_400_and_touches_nothing(env):
    conn = env.mgr.get(env.acc1)
    sent_before = list(conn.hunt._ws.sent)
    calls = []

    async def comprar(*a, **k):
        calls.append(a)
        return {"status": "comprado"}

    async def buy(*a, **k):
        calls.append(a)
        return True

    async def sell(*a, **k):
        calls.append(a)
        return {}

    async def restock(*a, **k):
        calls.append(a)

    conn.market.comprar = comprar
    conn.shop.buy = buy
    conn.shop.sell_all_pokemons = sell
    conn.restock_now = restock
    routes = [
        ("/api/market/buy", buy_body(env.acc1)),
        ("/api/market/sell", {"account_id": env.acc1, "pokemon_id": 123, "price": 100,
                              "currency": "orb", "days": 3}),
        ("/api/sell-depot", None),
        (f"/api/bosses/{env.acc1}/revive", {"on": True}),
        (f"/api/accounts/{env.acc1}/equip", {"kind": "ball", "id": 4}),
        ("/api/chat/send", {"account": env.acc1, "canal": "mundo", "texto": "oi"}),
    ]
    for path, body in routes:
        r = env.client.post(path, json=body, headers=H) if body is not None else env.client.post(path, headers=H)
        assert r.status_code == 400, path
        assert r.json()["code"] == "missing_idempotency_key", path
    assert calls == []
    assert conn.hunt._ws.sent == sent_before
    assert env.store.market_log(10) == []
    assert _count_commands(env.store) == 0


def test_key_out_of_range_returns_400(env):
    for bad in ("curta", "x" * 201, "  abc  "):
        r = env.client.post("/api/market/buy", json=buy_body(env.acc1), headers={**H, "X-Idempotency-Key": bad})
        assert r.status_code == 400, bad
        assert r.json()["code"] == "invalid_idempotency_key", bad


def test_same_key_with_different_payload_returns_409(env):
    conn = env.mgr.get(env.acc1)
    calls = []

    async def comprar(listing_id, qtd, preco, moeda):
        calls.append(listing_id)
        return {"status": "comprado"}

    conn.market.comprar = comprar
    assert env.client.post("/api/market/buy", json=buy_body(env.acc1), headers=hk(6)).status_code == 200
    r = env.client.post("/api/market/buy", json=buy_body(env.acc1, price=11), headers=hk(6))
    assert r.status_code == 409 and r.json()["code"] == "idempotency_key_reused"
    assert calls == [7]


def test_concurrent_same_key_second_request_gets_409_inflight(env):
    conn = env.mgr.get(env.acc1)
    release, started, calls = threading.Event(), threading.Event(), []

    async def slow_buy(listing_id, qtd, preco, moeda):
        calls.append(listing_id)
        started.set()
        while not release.is_set():
            await asyncio.sleep(0.02)
        return {"status": "comprado"}

    conn.market.comprar = slow_buy
    result = {}

    def first():
        client = TestClient(env.app)   # client por thread: cada chamada tem o próprio loop
        result["first"] = client.post("/api/market/buy", json=buy_body(env.acc1), headers=hk(7))

    t = threading.Thread(target=first)
    t.start()
    try:
        assert started.wait(10), "a primeira compra não começou"
        second = env.client.post("/api/market/buy", json=buy_body(env.acc1), headers=hk(7))
        assert second.status_code == 409
        assert second.json()["code"] == "command_in_flight"
    finally:
        release.set()
        t.join(10)
    assert result["first"].status_code == 200
    assert calls == [7]


def test_crashed_inflight_after_ttl_returns_409_unknown_and_never_resends(env, monkeypatch):
    conn = env.mgr.get(env.acc1)
    calls = []

    async def comprar(listing_id, qtd, preco, moeda):
        calls.append(listing_id)
        return {"status": "comprado"}

    conn.market.comprar = comprar
    # crash entre o efeito e a gravação: a reserva fica "inflight" para sempre
    monkeypatch.setattr(Store, "finish_command", lambda *a, **k: None)
    r1 = env.client.post("/api/market/buy", json=buy_body(env.acc1), headers=hk(8))
    assert r1.status_code == 200 and calls == [7]
    r2 = env.client.post("/api/market/buy", json=buy_body(env.acc1), headers=hk(8))
    assert r2.status_code == 409 and r2.json()["code"] == "command_in_flight"
    monkeypatch.setattr(idempotency, "INFLIGHT_TTL_S", 0)
    r3 = env.client.post("/api/market/buy", json=buy_body(env.acc1), headers=hk(8))
    assert r3.status_code == 409 and r3.json()["code"] == "command_outcome_unknown"
    assert calls == [7]   # o efeito nunca é reenviado


def test_key_is_scoped_per_account(env):
    calls = {"acc1": 0, "acc2": 0}
    for acc_id, name in ((env.acc1, "acc1"), (env.acc2, "acc2")):
        conn = env.mgr.get(acc_id)

        async def comprar(listing_id, qtd, preco, moeda, name=name):
            calls[name] += 1
            return {"status": "comprado"}

        conn.market.comprar = comprar
    shared = "mesma-chave-nas-duas-contas"
    for acc_id in (env.acc1, env.acc2):
        r = env.client.post("/api/market/buy", json=buy_body(acc_id), headers={**H, "X-Idempotency-Key": shared})
        assert r.status_code == 200
    assert calls == {"acc1": 1, "acc2": 1}
    assert _count_commands(env.store) == 2


# ------------------------------------------------------------ fora do escopo
def test_read_routes_and_auth_are_not_keyed(env):
    r = env.client.post("/api/pokemon/sheet", json={"pokemon": {}}, headers=H)
    assert r.status_code == 422            # é POST de leitura: segue a validação normal, sem chave
    r = env.client.post("/api/auth/login", json={"password": "x"})
    assert r.status_code != 400
    assert r.json().get("code") not in {"missing_idempotency_key", "invalid_idempotency_key"}
    assert _count_commands(env.store) == 0


def test_commands_table_is_created_on_an_existing_app_db(tmp_path):
    path = str(tmp_path / "app.db")
    first = Store(path)
    first.set_setting("ws_url", "wss://exemplo")   # banco já existente, sem a tabela nova
    second = Store(path)
    assert second.get_setting("ws_url") == "wss://exemplo"
    with sqlite3.connect(path) as db:
        cols = {row[1] for row in db.execute("PRAGMA table_info(commands)")}
    assert {"key", "account_id", "method", "path", "payload_hash", "status", "response_status",
            "response_json", "response_media_type", "created_at", "updated_at"} <= cols


def test_optional_route_honours_the_header_and_without_it_stays_as_before(env):
    updates = []
    real_update = env.store.update_account
    env.store.update_account = lambda acc, changes: (updates.append(acc), real_update(acc, changes))
    url = f"/api/pvp/{env.acc1}/auto"
    assert env.client.post(url, json={"on": True}, headers=H).status_code == 200       # sem header: como hoje
    assert env.client.post(url, json={"on": False}, headers=hk(12)).status_code == 200
    r = env.client.post(url, json={"on": False}, headers=hk(12))
    assert r.status_code == 200 and r.headers["X-Idempotent-Replay"] == "true"
    assert updates == [env.acc1, env.acc1]   # o replay não grava de novo


# ------------------------------------------------------------ F3: hash canônico e fail-closed
def test_same_json_reordered_or_reformatted_replays(env):
    conn = env.mgr.get(env.acc1)
    ws = conn.market._ws
    calls = []

    async def comprar(listing_id, qtd, preco, moeda):
        calls.append((listing_id, qtd, preco, moeda))
        await ws.send(json.dumps({"t": "market.comprar", "id": listing_id}))
        return {"status": "comprado", "total": preco * qtd}

    conn.market.comprar = comprar
    headers = {**hk(21), "Content-Type": "application/json"}
    # Mesmo JSON, ordem de chave e espaçamento diferentes: hash canônico ⇒ replay, não 409.
    acc = str(env.acc1)
    raw1 = '{"listing_id":7,"qty":2,"price":10,"moeda":"gold","account_id":' + acc + "}"
    raw2 = '{ "account_id": ' + acc + ', "moeda" : "gold", "price": 10, "qty": 2, "listing_id": 7 }'
    r1 = env.client.post("/api/market/buy", content=raw1, headers=headers)
    r2 = env.client.post("/api/market/buy", content=raw2, headers=headers)
    assert r1.status_code == r2.status_code == 200
    assert r1.json() == r2.json()
    assert len(calls) == 1
    assert [m["t"] for m in ws.sent].count("market.comprar") == 1
    assert r2.headers["X-Idempotent-Replay"] == "true"


def test_non_json_body_hash_uses_raw_bytes(env):
    conn = env.mgr.get(env.acc1)
    calls = []

    async def sell():
        calls.append(1)
        return {"label": "Magikarp", "qty": 1, "gained": 10}

    conn.shop.sell_all_pokemons = sell
    url = "/api/sell-depot"
    params = {"account": f"acc{env.acc1}"}
    headers = {**hk(22), "Content-Type": "application/octet-stream"}
    r1 = env.client.post(url, params=params, content=b"\xff\xfe", headers=headers)
    r2 = env.client.post(url, params=params, content=b"\xfe\xfd", headers=headers)
    assert r1.status_code == 200
    assert r2.status_code == 409
    assert r2.json()["code"] == "idempotency_key_reused"
    assert len(calls) == 1


def test_missing_store_fails_closed_on_required_route(env):
    calls = []

    async def sell():
        calls.append(1)
        return {"label": "Magikarp", "qty": 1, "gained": 10}

    env.mgr.get(env.acc1).shop.sell_all_pokemons = sell
    app = create_app(env.mgr.connections, Auth(env.store, exposed=False, env_token=APIKEY))  # sem manager/store
    client = TestClient(app)
    r = client.post("/api/sell-depot", params={"account": f"acc{env.acc1}"}, headers=H)
    assert r.status_code == 503
    assert r.json()["code"] == "idempotency_unavailable"
    assert calls == []
