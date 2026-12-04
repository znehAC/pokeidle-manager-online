import asyncio
import json
import threading
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

import market_service as ms
import market
from auth import Auth
from manager import AccountManager
from market import MarketClient, MarketError, MarketValidationError
from notify import DailyStats, Notifier
from telemetry import create_app

KEY = "chave-de-teste"
H = {"Authorization": f"Bearer {KEY}"}


class FakeWS:
    """Websocket de mentira: guarda o que foi enviado e deixa o teste responder."""

    def __init__(self):
        self.sent = []
        self.on_send = None

    async def send(self, raw):
        msg = json.loads(raw)
        self.sent.append(msg)
        if self.on_send:
            self.on_send(msg)


def make_client():
    mc = MarketClient("acc1", {})
    mc.bind(FakeWS())
    return mc


def run(coro):
    return asyncio.run(coro)


# ------------------------------------------------------------------ cliente
def test_item_request_matches_response():
    async def go():
        mc = make_client()

        def reply(msg):
            # uma resposta de outro item chega antes e NÃO pode ser aceita
            asyncio.get_running_loop().call_soon(mc.handle_frame, {"t": "market", "aba": "item", "itemId": 99, "moeda": "gold", "linhas": []})
            asyncio.get_running_loop().call_soon(mc.handle_frame, {"t": "market", "aba": "item", "itemId": 23, "moeda": "gold", "linhas": [{"id": 1}]})

        mc._ws.on_send = reply
        res = await mc.item(23, "gold")
        assert res["linhas"] == [{"id": 1}]
        assert mc._ws.sent[0] == {"t": "market.item", "itemId": 23, "moeda": "gold"}

    run(go())


def test_rejects_bad_currency():
    async def go():
        with pytest.raises(MarketError):
            await make_client().item(1, "usdt")

    run(go())


def test_request_times_out(monkeypatch):
    monkeypatch.setattr("market.REQUEST_TIMEOUT_S", 0.05)

    async def go():
        mc = make_client()
        with pytest.raises(MarketError):
            await mc.request({"t": "market.medias"}, lambda m: False, timeout=0.05)

    run(go())


def test_history_uses_seq():
    async def go():
        mc = make_client()

        def reply(msg):
            asyncio.get_running_loop().call_soon(
                mc.handle_frame, {"t": "market", "aba": "historicoGlobal", "seq": msg["seq"], "linhas": [{"bruto": 5}]})

        mc._ws.on_send = reply
        res = await mc.historico("global", 0, {"tipo": "item", "itemId": 23})
        assert res["linhas"] == [{"bruto": 5}]
        sent = mc._ws.sent[0]
        assert sent["t"] == "market.historicoGlobal" and sent["itemId"] == 23

    run(go())


def test_buy_success_loses_and_refused():
    async def go():
        mc = make_client()
        mc._ws.on_send = lambda m: asyncio.get_running_loop().call_soon(
            mc.handle_frame, {"t": "batalha", "ev": [{"k": "marketComprado", "descricao": "1× Sun Stone", "total": 86000, "moeda": "gold"}]})
        res = await mc.comprar(5, 1, 86000, "gold")
        assert res["status"] == "comprado" and res["total"] == 86000
        assert mc._ws.sent[0] == {"t": "market.comprar", "id": 5, "qtd": 1, "preco": 86000, "moeda": "gold"}

        mc._ws.on_send = lambda m: asyncio.get_running_loop().call_soon(
            mc.handle_frame, {"t": "batalha", "ev": [{"k": "aviso", "msg": "market.sorteio"}, {"k": "aviso", "msg": "market.sorteioPerdeu"}]})
        assert (await mc.comprar(6, 1, 10, "gold"))["status"] == "perdeu_sorteio"

        mc._ws.on_send = lambda m: asyncio.get_running_loop().call_soon(
            mc.handle_frame, {"t": "batalha", "ev": [{"k": "aviso", "msg": "market.semSaldo"}]})
        r = await mc.comprar(7, 1, 10, "gold")
        assert r["status"] == "recusado" and "semSaldo" in r["detail"]

        # outro jogador levou o anúncio antes: o servidor avisa em texto puro (antes virava "sem resposta")
        mc._ws.on_send = lambda m: asyncio.get_running_loop().call_soon(
            mc.handle_frame, {"t": "batalha", "ev": [{"k": "aviso", "msg": "esse anúncio já saiu"}]})
        assert (await mc.comprar(8, 1, 10, "gold"))["status"] == "indisponivel"

    run(go())


def test_buy_timeout(monkeypatch):
    monkeypatch.setattr("market.BUY_TIMEOUT_S", 0.05)

    async def go():
        assert (await make_client().comprar(1, 1, 10, "gold"))["status"] == "timeout"

    run(go())


# ------------------------------------------------------------------ criar anúncio (market.criar)
FIXTURE_CRIAR = json.loads((Path(__file__).parent / "fixtures" / "market_criar_1.510.10.json").read_text())


def _criar_client(mercado_cfg=None):
    mc = MarketClient("acc1", {}, mercado_cfg)
    mc.bind(FakeWS())
    return mc


def test_criar_frame_is_the_contract_frame():
    async def go():
        mc = _criar_client()
        mc._ws.on_send = lambda m: asyncio.get_running_loop().call_soon(
            mc.handle_frame, FIXTURE_CRIAR["respostas"]["marketCriado"])
        res = await mc.criar(123, 100, "orb", 3)
        assert mc._ws.sent[0] == FIXTURE_CRIAR["request"]          # campos, nulos explícitos e valores
        assert list(mc._ws.sent[0]) == list(FIXTURE_CRIAR["request"])  # mesma ordem do cliente
        assert res["status"] == "criado" and res["descricao"] == "1× Shedinja Nv 100"

    run(go())


def test_criar_aba_criado_tambem_confirma():
    async def go():
        mc = _criar_client()
        mc._ws.on_send = lambda m: asyncio.get_running_loop().call_soon(
            mc.handle_frame, FIXTURE_CRIAR["respostas"]["aba_criado"])
        res = await mc.criar(123, 100, "orb", 3)
        assert res["status"] == "criado"

    run(go())


def test_criar_limite_recusado_tfa_e_timeout(monkeypatch):
    async def go():
        mc = _criar_client()
        ev = FIXTURE_CRIAR["respostas"]["marketLimitePokemon"]
        mc._ws.on_send = lambda m: asyncio.get_running_loop().call_soon(mc.handle_frame, ev)
        r = await mc.criar(123, 100, "orb", 3)
        assert r["status"] == "limite" and r["max"] == 3 and r["anuncios"][0]["preco"] == 100

        mc._ws.on_send = lambda m: asyncio.get_running_loop().call_soon(
            mc.handle_frame, FIXTURE_CRIAR["respostas"]["erro"])
        r = await mc.criar(123, 100, "orb", 3)
        assert r["status"] == "recusado" and r["code"] == "market.semSaldo"

        # market.* desconhecido com recusa de negócio: a chave crua vai em `code`
        mc._ws.on_send = lambda m: asyncio.get_running_loop().call_soon(
            mc.handle_frame, {"t": "market", "aba": "falhou", "chave": "market.limiteConta"})
        r = await mc.criar(123, 100, "orb", 3)
        assert r["status"] == "recusado" and r["code"] == "market.limiteConta"

        mc._ws.on_send = lambda m: asyncio.get_running_loop().call_soon(
            mc.handle_frame, FIXTURE_CRIAR["respostas"]["tfaPedir"])
        r = await mc.criar(123, 100, "orb", 3)
        assert r["status"] == "tfa_requerido" and r["payload"]["acao"] == "anuncio"

    run(go())

    monkeypatch.setattr("market.BUY_TIMEOUT_S", 0.05)

    async def timeout():
        assert (await _criar_client().criar(123, 100, "orb", 3))["status"] == "timeout"

    run(timeout())


def test_criar_local_validation():
    async def go():
        mc = _criar_client({"diasMin": 2, "diasMax": 7})
        with pytest.raises(MarketError):
            await mc.criar(123, 0, "orb", 3)                      # preço zero
        with pytest.raises(MarketError):
            await mc.criar(123, 100, "usdt", 3)                   # moeda inválida
        with pytest.raises(MarketError):
            await mc.criar(123, 100, "orb", 1)                    # abaixo do diasMin do welcome
        with pytest.raises(MarketError):
            await mc.criar(123, 100, "orb", 8)                    # acima do diasMax do welcome
        with pytest.raises(MarketError):
            await mc.criar(123, 100, "orb", "3")                  # dias precisa ser inteiro
        with pytest.raises(MarketError):
            await mc.criar(0, 100, "orb", 3)                      # pokemon_id inválido
        with pytest.raises(MarketValidationError) as e:
            await mc.criar(123, 100, "orb", 3, qtd=2)             # pokemon é instância única
        assert e.value.code == "qtd_invalida"
        assert not mc._ws.sent                                    # nada saiu no socket

    run(go())


def test_criar_frame_drift_sends_nothing_and_is_terminal(monkeypatch):
    """Tirar uma chave obrigatória do template vira protocol_drift SEM enviar frame."""
    template = {k: v for k, v in market.SELL_FRAME_TEMPLATE.items() if k != "casaId"}
    monkeypatch.setattr("market.SELL_FRAME_TEMPLATE", template)

    async def go():
        mc = _criar_client()
        r = await mc.criar(123, 100, "orb", 3)
        assert r["status"] == market.PROTOCOL_DRIFT == "protocol_drift"
        assert "casaId" in r["detail"]
        assert not mc._ws.sent                                    # nenhum frame saiu
        assert mc._sells == []                                    # nem futuro pendurado

    run(go())


def test_criar_unknown_market_event_is_protocol_drift(monkeypatch):
    """Evento de mercado desconhecido com a venda no ar: drift terminal, não timeout de 20 s."""
    async def go():
        mc = _criar_client()
        mc._ws.on_send = lambda m: asyncio.get_running_loop().call_soon(
            mc.handle_frame, {"t": "batalha", "ev": [{"k": "marketCriadoNovo", "descricao": "x"}]})
        r = await mc.criar(123, 100, "orb", 3)
        assert r["status"] == "protocol_drift" and "marketCriadoNovo" in r["detail"]
        assert mc._sells == []

    run(go())


def test_criar_ignores_unrelated_battle_events(monkeypatch):
    """Evento de batalha que não é de mercado (hunt) não pode derrubar a venda em voo."""
    async def go():
        mc = _criar_client()
        mc._ws.on_send = lambda m: asyncio.get_running_loop().call_soon(
            mc.handle_frame, {"t": "batalha", "ev": [{"k": "xpGanho", "xp": 12},
                                                     {"k": "marketCriado", "descricao": "1× Shedinja Nv 100"}]})
        r = await mc.criar(123, 100, "orb", 3)
        assert r["status"] == "criado"

    run(go())


def test_erro_with_buy_in_flight_keeps_buy_alive_for_the_real_marketComprado(monkeypatch):
    """Caso inverso (BLOCKER do regate): o `erro` sem id pode ser a recusa DA VENDA.

    Com venda e compra no ar, a compra NÃO pode ser concluída como `recusado`: ela fica
    pendente, o `marketComprado` real ainda casa e a compra fecha `comprado`. Só a venda
    fica `indeterminado`, e nenhuma future sobra depois."""
    async def go():
        mc = _criar_client()
        sell = asyncio.create_task(mc.criar(123, 100, "orb", 3))
        buy = asyncio.create_task(mc.comprar(5, 1, 10, "gold"))
        await asyncio.sleep(0.01)
        assert len([m for m in mc._ws.sent if m["t"] == "market.criar"]) == 1
        mc.handle_frame({"t": "erro", "chave": "market.semTaxaAnuncio"})   # recusa DA VENDA
        rs = await sell
        assert rs["status"] == "indeterminado" and "code" not in rs
        assert not buy.done() and len(mc._pending()) == 1                  # compra segue no ar
        mc.handle_frame({"t": "batalha", "ev": [
            {"k": "marketComprado", "descricao": "1× Cocoon Stone", "total": 10, "moeda": "gold"}]})
        rb = await buy
        assert rb["status"] == "comprado" and rb["total"] == 10
        assert mc._sells == [] and mc._buys == []                          # nada órfão

    run(go())


def test_erro_with_buy_in_flight_that_is_the_buy_refusal_still_refuses_the_buy(monkeypatch):
    """Caso já pinado não regrediu: erro que é a recusa DA COMPRA fecha a compra `recusado`."""
    monkeypatch.setattr("market.BUY_TIMEOUT_S", 0.05)

    async def go():
        mc = _criar_client()
        sell = asyncio.create_task(mc.criar(123, 100, "orb", 3))
        buy = asyncio.create_task(mc.comprar(5, 1, 10, "gold"))
        await asyncio.sleep(0.01)
        mc.handle_frame({"t": "erro", "chave": "market.semSaldo"})          # recusa DA COMPRA
        rs, rb = await sell, await buy
        assert rs["status"] == "indeterminado" and "code" not in rs        # não rouba o código
        assert rb["status"] == "recusado" and rb["detail"] == "market.semSaldo"
        assert mc._sells == [] and mc._buys == []                          # nada órfão

    run(go())


def test_criar_dias_default_range_without_welcome():
    async def go():
        mc = _criar_client()
        mc._ws.on_send = lambda m: asyncio.get_running_loop().call_soon(
            mc.handle_frame, FIXTURE_CRIAR["respostas"]["aba_criado"])
        assert (await mc.criar(123, 100, "gold", 30))["status"] == "criado"
        with pytest.raises(MarketError):
            await mc.criar(123, 100, "gold", 31)
        with pytest.raises(MarketError):
            await mc.criar(123, 100, "gold", 0)

    run(go())


def test_criar_does_not_wait_for_request_gap(monkeypatch):
    async def go():
        mc = _criar_client()
        mc._ws.on_send = lambda m: asyncio.get_running_loop().call_soon(
            mc.handle_frame, FIXTURE_CRIAR["respostas"]["aba_criado"])
        mc._last_sent = time.monotonic()
        t0 = time.monotonic()
        assert (await mc.criar(123, 100, "orb", 3))["status"] == "criado"
        assert time.monotonic() - t0 < 0.3

    run(go())


def test_clock_offset_from_estado():
    mc = make_client()
    mc.handle_frame({"t": "estado", "estado": {"servidorAgora": int(time.time() * 1000) + 5000}})
    assert 4000 < mc.clock_offset_ms < 6000


def test_unbind_cancels_waiters():
    async def go():
        mc = make_client()
        task = asyncio.create_task(mc.request({"t": "market.medias"}, lambda m: False, timeout=5))
        await asyncio.sleep(0.05)
        mc.unbind()
        with pytest.raises(MarketError):
            await task

    run(go())


# ------------------------------------------------------------------ regras puras
def test_threshold():
    assert ms.threshold({"max_price": 100}, None) == 100
    assert ms.threshold({"below_avg_pct": 20}, 1000) == 800
    assert ms.threshold({"max_price": 700, "below_avg_pct": 20}, 1000) == 700   # vale o menor
    assert ms.threshold({"below_avg_pct": 20}, None) == 0                        # sem média, não dispara


def test_pick_candidates_filters_and_sorts():
    rows = [
        {"id": 1, "preco": 50, "vendedor": "Eu", "estado": "aberto"},
        {"id": 2, "preco": 40, "vendedor": "Outro", "estado": "aberto"},
        {"id": 3, "preco": 30, "vendedor": "Outro", "estado": "vendido"},
        {"id": 4, "preco": 200, "vendedor": "Outro", "estado": "aberto"},
        {"id": 5, "preco": 45, "vendedor": "Outro", "estado": "aberto"},
        {"id": 6, "preco": 10, "vendedor": "Outro", "estado": "aberto", "comprador": "x"},
    ]
    got = ms.pick_candidates(rows, 100, "eu", {5: time.time() + 60})
    assert [a["id"] for a in got] == [2]


def test_plan_qty_respects_balance_budget_cap():
    a = {"id": 1, "preco": 100, "qtd": 50, "tipo": "item"}
    assert ms.plan_qty(a, {}, 10_000, 10_000) == 50
    assert ms.plan_qty(a, {"qty_max": 5}, 10_000, 10_000) == 5
    assert ms.plan_qty(a, {}, 250, 10_000) == 2              # saldo
    assert ms.plan_qty(a, {}, 10_000, 399) == 3              # orçamento
    assert ms.plan_qty({"preco": 100, "qtd": 9, "tipo": "pokemon"}, {}, 10_000, 10_000) == 1
    assert ms.plan_qty(a, {}, 50, 10_000) == 0


# ------------------------------------------------------------------ API + sniper
class FakeConn:
    def __init__(self, idx=1, nick="Ash", gold=10_000):
        self.market = MarketClient(f"acc{idx}", {})
        self.market.bind(FakeWS())
        self.estado = {"gold": gold, "orbs": 0}
        self.acc = type("A", (), {"index": idx, "nick": nick, "name": f"ACC{idx}"})()
        self.mercado_cfg = {"catalogo": [{"id": 23, "nome": "Cocoon Stone", "categoria": "stone"}]}
        self.itens_nossos = {}
        self.inventory = type("Inv", (), {"pokemons": lambda self_: [
            {"id": 7, "nome": "Pikachu", "shiny": True}, {"id": 8, "nome": "Pikachu", "shiny": True},
            {"id": 9, "nome": "Rattata", "shiny": False}]})()


@pytest.fixture
def env(store, tmp_path, monkeypatch):
    monkeypatch.setattr(AccountManager, "_spawn", lambda self, row: None)
    mgr = AccountManager(store, Notifier(""), DailyStats(path=str(tmp_path / "d.json")))
    conn = FakeConn()
    mgr._conns[1] = conn
    mgr.market._collect_at = float("inf")      # a coleta da aba Análise tem os testes dela (test_market_stats)
    app = create_app(mgr.connections, Auth(store, exposed=False, env_token=KEY), manager=mgr, store=store)
    c = TestClient(app)
    c.mgr, c.conn, c.store = mgr, conn, store
    return c


def snipe_body(**kw):
    b = {"kind": "snipe", "target": "item", "item_id": 23, "moeda": "gold", "max_price": 100,
         "account_id": 1, "budget_daily": 1000}
    b.update(kw)
    return b


def test_api_requires_auth(env):
    assert env.get("/api/market/rules").status_code == 401
    assert env.get("/api/market/overview").status_code == 401


def test_rule_validation(env):
    post = lambda b: env.post("/api/market/rules", json=b, headers=H)  # noqa: E731
    assert post(snipe_body()).status_code == 200
    assert post(snipe_body(budget_daily=0)).status_code == 200          # orçamento diário é opcional (0 = sem limite)
    assert post(snipe_body(max_price=0)).status_code == 422             # sem teto de preço
    assert post(snipe_body(account_id=None)).status_code == 422
    assert post(snipe_body(account_id=9)).status_code == 422            # conta inexistente
    assert post({"kind": "alert", "target": "item", "max_price": 5}).status_code == 422   # falta o item
    r = post({"kind": "snipe", "target": "pokemon", "max_price": 500, "account_ids": [1], "budget_daily": 1000})
    assert r.status_code == 200 and r.json()["label"] == "Qualquer Pokémon"     # sem nome: qualquer um, só pelo preço
    assert post({"kind": "alert", "target": "pokemon", "max_price": 0}).status_code == 422   # mas o preço é obrigatório
    assert post({"kind": "alert", "target": "pokemon", "busca": "Pikachu", "max_price": 5}).status_code == 200
    assert post({"kind": "alert", "target": "item", "item_id": 23, "below_avg_pct": 20}).status_code == 200


def test_rule_crud_and_sniper_switch(env):
    r = env.post("/api/market/rules", json=snipe_body(), headers=H).json()
    rid = r["id"]
    assert r["label"] == "Cocoon Stone"
    assert env.post(f"/api/market/rules/{rid}/toggle", headers=H).json()["enabled"] is False
    assert env.get("/api/market/rules", headers=H).json()["sniperEnabled"] is False
    assert env.put("/api/market/sniper", json={"enabled": True}, headers=H).json() == {"sniperEnabled": True}
    assert env.get("/api/market/rules", headers=H).json()["sniperEnabled"] is True
    assert env.delete(f"/api/market/rules/{rid}", headers=H).json() == {"ok": True}
    assert env.get("/api/market/rules", headers=H).json()["rules"] == []


def test_favs(env):
    assert env.post("/api/market/favs", json={"item_id": 23, "on": True}, headers=H).json() == {"favs": [23]}
    assert env.post("/api/market/favs", json={"item_id": 23, "on": False}, headers=H).json() == {"favs": []}


def test_offline_returns_409(env):
    env.conn.market.unbind()
    r = env.get("/api/market/overview", headers=H)
    assert r.status_code == 409 and "online" in r.json()["error"]


SELL_BODY = {"account_id": 1, "pokemon_id": 123, "price": 100, "currency": "orb", "days": 3}


def hk(n: int) -> dict:
    """Login do painel + uma chave de idempotência (8–200 chars) para a venda."""
    return {**H, "X-Idempotency-Key": f"venda-idem-{n:08d}"}


def _responder(env, resposta):
    def on_send(_msg):
        asyncio.get_running_loop().call_soon(env.conn.market.handle_frame, resposta)
    return on_send


def _criar_frames(env):
    return [m for m in env.conn.market._ws.sent if m["t"] == "market.criar"]


def test_sell_api_returns_raw_result_and_never_ok_on_refusal(env, monkeypatch):
    monkeypatch.setattr("market.MIN_GAP_S", 0)
    frame = FIXTURE_CRIAR
    env.conn.market._ws.on_send = _responder(env, frame["respostas"]["marketCriado"])
    r = env.post("/api/market/sell", json=SELL_BODY, headers=hk(1))
    assert r.status_code == 200
    body = r.json()
    assert body["status"] == "criado" and body["descricao"] == "1× Shedinja Nv 100"
    assert "ok" not in body

    env.conn.market._ws.on_send = _responder(env, frame["respostas"]["erro"])
    r = env.post("/api/market/sell", json=SELL_BODY, headers=hk(2))
    assert r.status_code == 200
    body = r.json()
    assert body == {"status": "recusado", "code": "market.semSaldo", "detail": "market.semSaldo"}
    assert "ok" not in body


def test_sell_api_offline_and_validation(env):
    assert env.post("/api/market/sell", json=SELL_BODY).status_code == 401
    assert env.post("/api/market/sell", json={**SELL_BODY, "price": 0}, headers=hk(3)).status_code == 422
    assert env.post("/api/market/sell", json={**SELL_BODY, "currency": "usdt"}, headers=hk(3)).status_code == 422
    assert env.post("/api/market/sell", json={**SELL_BODY, "days": 0}, headers=hk(3)).status_code == 422
    env.conn.market.unbind()
    r = env.post("/api/market/sell", json=SELL_BODY, headers=hk(4))
    assert r.status_code == 409 and "offline" in r.json()["error"]


# ------------------------------------------------------------------ venda + idempotência
def test_sell_without_key_is_400_and_sends_nothing(env):
    before = len(_criar_frames(env))
    r = env.post("/api/market/sell", json=SELL_BODY, headers=H)
    assert r.status_code == 400 and r.json()["code"] == "missing_idempotency_key"
    assert len(_criar_frames(env)) == before
    assert env.store.market_log(5) == []
    assert env.store._db.execute("SELECT COUNT(*) FROM commands").fetchone()[0] == 0


def test_sell_same_key_replays_one_frame_and_same_result(env, monkeypatch):
    monkeypatch.setattr("market.MIN_GAP_S", 0)
    env.conn.market._ws.on_send = _responder(env, FIXTURE_CRIAR["respostas"]["marketCriado"])
    a = env.post("/api/market/sell", json=SELL_BODY, headers=hk(10))
    b = env.post("/api/market/sell", json=SELL_BODY, headers=hk(10))
    assert a.status_code == b.status_code == 200
    assert a.json() == b.json() and a.json()["status"] == "criado"
    assert b.headers.get("X-Idempotent-Replay") == "true"
    assert len(_criar_frames(env)) == 1                       # replay não reenvia frame
    assert len(env.store.market_log(10)) == 1                 # nem cobra taxa de novo
    row = env.store.command_row(1, "venda-idem-00000010")
    assert row["status"] == "done"                            # desfecho gravado, sem inflight órfão


def test_sell_distinct_pokemon_two_keys_two_frames(env, monkeypatch):
    monkeypatch.setattr("market.MIN_GAP_S", 0)
    env.conn.market._ws.on_send = _responder(env, FIXTURE_CRIAR["respostas"]["marketCriado"])
    a = env.post("/api/market/sell", json=SELL_BODY, headers=hk(11))
    b = env.post("/api/market/sell", json={**SELL_BODY, "pokemon_id": 124}, headers=hk(12))
    assert a.status_code == b.status_code == 200
    assert [f["pokemonId"] for f in _criar_frames(env)] == [123, 124]


def test_sell_same_key_other_pokemon_is_409_and_sends_once(env, monkeypatch):
    monkeypatch.setattr("market.MIN_GAP_S", 0)
    env.conn.market._ws.on_send = _responder(env, FIXTURE_CRIAR["respostas"]["marketCriado"])
    a = env.post("/api/market/sell", json=SELL_BODY, headers=hk(13))
    b = env.post("/api/market/sell", json={**SELL_BODY, "pokemon_id": 124}, headers=hk(13))
    assert a.status_code == 200
    assert b.status_code == 409 and b.json()["code"] == "idempotency_key_reused"
    assert len(_criar_frames(env)) == 1                       # nunca dedupe silencioso por conta


def test_sell_refusal_with_key_is_terminal_and_not_resent(env, monkeypatch):
    monkeypatch.setattr("market.MIN_GAP_S", 0)
    env.conn.market._ws.on_send = _responder(env, FIXTURE_CRIAR["respostas"]["erro"])
    a = env.post("/api/market/sell", json=SELL_BODY, headers=hk(14))
    b = env.post("/api/market/sell", json=SELL_BODY, headers=hk(14))
    assert a.status_code == b.status_code == 200
    assert a.json() == {"status": "recusado", "code": "market.semSaldo", "detail": "market.semSaldo"}
    assert b.json() == a.json() and b.headers.get("X-Idempotent-Replay") == "true"
    assert len(_criar_frames(env)) == 1
    assert env.store.command_row(1, "venda-idem-00000014")["status"] == "done"


def test_sell_timeout_with_key_leaves_no_pending_sell_or_inflight(env, monkeypatch):
    monkeypatch.setattr("market.MIN_GAP_S", 0)
    monkeypatch.setattr(market, "BUY_TIMEOUT_S", 0.05)
    env.conn.market._ws.on_send = None                        # ninguém responde
    a = env.post("/api/market/sell", json=SELL_BODY, headers=hk(15))
    assert a.status_code == 200 and a.json()["status"] == "timeout"
    assert env.conn.market._sells == []                       # nada pendurado no cliente
    b = env.post("/api/market/sell", json=SELL_BODY, headers=hk(15))
    assert b.json() == a.json() and b.headers.get("X-Idempotent-Replay") == "true"
    assert len(_criar_frames(env)) == 1                       # timeout não reenvia o efeito
    assert env.store.command_row(1, "venda-idem-00000015")["status"] == "done"


def test_sell_tfa_with_key_is_exposed_and_not_resent(env, monkeypatch):
    monkeypatch.setattr("market.MIN_GAP_S", 0)
    env.conn.market._ws.on_send = _responder(env, {"t": "batalha", "ev": [{"k": "tfaPedir", "tipo": "sms", "ref": "abc"}]})
    a = env.post("/api/market/sell", json=SELL_BODY, headers=hk(16))
    assert a.status_code == 200 and a.json()["status"] == "tfa_requerido"
    assert a.json()["payload"] == {"k": "tfaPedir", "tipo": "sms", "ref": "abc"}
    b = env.post("/api/market/sell", json=SELL_BODY, headers=hk(16))
    assert b.json() == a.json()
    assert len(_criar_frames(env)) == 1                       # o TFA não é reenviado pelo engine


def test_sell_protocol_drift_with_key_is_terminal_and_not_resent(env, monkeypatch):
    monkeypatch.setattr("market.MIN_GAP_S", 0)
    env.conn.market._ws.on_send = _responder(env, {"t": "batalha", "ev": [{"k": "marketCriadoNovo"}]})
    a = env.post("/api/market/sell", json=SELL_BODY, headers=hk(17))
    b = env.post("/api/market/sell", json=SELL_BODY, headers=hk(17))
    assert a.status_code == b.status_code == 200
    assert a.json()["status"] == "protocol_drift"
    assert b.json() == a.json() and b.headers.get("X-Idempotent-Replay") == "true"
    assert len(_criar_frames(env)) == 1
    assert env.store.command_row(1, "venda-idem-00000017")["status"] == "done"


def test_sell_qty_must_be_one_and_sends_nothing(env):
    before = len(_criar_frames(env))
    r = env.post("/api/market/sell", json={**SELL_BODY, "qty": 2}, headers=hk(18))
    assert r.status_code == 400 and r.json()["code"] == "qtd_invalida"
    assert "qty" in r.json()["error"]
    assert len(_criar_frames(env)) == before
    assert env.store._db.execute("SELECT COUNT(*) FROM commands").fetchone()[0] == 0


def test_sell_price_below_welcome_min_is_400_and_sends_nothing(env):
    env.conn.market.mercado_cfg = {"precoMinGold": 5, "precoMinOrb": 200}
    before = len(_criar_frames(env))
    r = env.post("/api/market/sell", json={**SELL_BODY, "price": 100, "currency": "orb"}, headers=hk(19))
    assert r.status_code == 400 and r.json()["code"] == "preco_abaixo_min"
    assert "200" in r.json()["error"]
    assert len(_criar_frames(env)) == before                  # nenhum frame saiu

    # a moeda com mínimo mais baixo passa pela validação e chega ao frame
    env.conn.market._ws.on_send = _responder(env, FIXTURE_CRIAR["respostas"]["marketCriado"])
    ok = env.post("/api/market/sell", json={**SELL_BODY, "price": 5, "currency": "gold", "days": 3}, headers=hk(20))
    assert ok.status_code == 200 and ok.json()["status"] == "criado"


def test_sell_single_flight_serializes_sells_on_one_account(env):
    """Outra chave na mesma conta com uma venda em voo: 409 compra_em_curso, sem segundo frame."""
    release, started = threading.Event(), threading.Event()

    async def slow_criar(*_a, **_k):
        started.set()
        while not release.is_set():
            await asyncio.sleep(0.02)
        return {"status": "criado", "detail": "1× Shedinja Nv 100"}

    env.conn.market.criar = slow_criar
    result = {}

    def first():
        client = TestClient(env.app)          # client por thread: cada chamada tem o próprio loop
        result["first"] = client.post("/api/market/sell", json=SELL_BODY, headers=hk(21))

    t = threading.Thread(target=first)
    t.start()
    try:
        assert started.wait(10), "a primeira venda não começou"
        second = env.post("/api/market/sell", json={**SELL_BODY, "pokemon_id": 124}, headers=hk(22))
        assert second.status_code == 409 and second.json()["code"] == "compra_em_curso"
    finally:
        release.set()
        t.join(10)
    assert result["first"].status_code == 200 and result["first"].json()["status"] == "criado"


def _answer(conn, listings, resumo_min=50):
    """Faz o FakeWS responder aos pedidos de mercado como o jogo faria."""
    def reply(msg):
        loop = asyncio.get_running_loop()
        if msg["t"] == "market.itens":
            loop.call_soon(conn.market.handle_frame, {"t": "market", "aba": "itens", "medias": {},
                           "resumo": {"23": {"anuncios": 1, "unidades": 5, "minGold": resumo_min, "minOrb": None}}})
        elif msg["t"] == "market.item":
            loop.call_soon(conn.market.handle_frame, {"t": "market", "aba": "item", "itemId": msg["itemId"],
                           "moeda": msg["moeda"], "linhas": listings})
        elif msg["t"] == "market.comprar":
            loop.call_soon(conn.market.handle_frame, {"t": "batalha", "ev": [
                {"k": "marketComprado", "descricao": "5× Cocoon Stone", "total": msg["qtd"] * msg["preco"], "moeda": msg["moeda"]}]})
    conn.market.bind(FakeWS())
    conn.market._ws.on_send = reply


def test_sniper_buys_within_limits(env, monkeypatch):
    listing = {"id": 77, "vendedor": "Outro", "qtd": 50, "preco": 80, "estado": "aberto", "comprador": None,
               "compravelEm": 0, "tipo": "item", "moeda": "gold"}
    monkeypatch.setattr("market.MIN_GAP_S", 0)
    rid = env.store.add_rule("snipe", {"target": "item", "item_id": 23, "moeda": "gold", "max_price": 100,
                                       "account_id": 1, "budget_daily": 1000, "qty_max": 0, "poll_s": 5})
    env.store.set_setting("sniper_enabled", "1")

    async def go():
        _answer(env.conn, [listing])
        svc = env.mgr.market
        await svc.tick()
        await asyncio.gather(*list(svc._tasks))

    run(go())
    buy = [m for m in env.conn.market._ws.sent if m["t"] == "market.comprar"]
    assert len(buy) == 1
    assert buy[0] == {"t": "market.comprar", "id": 77, "qtd": 12, "preco": 80, "moeda": "gold"}  # 1000 // 80
    assert env.store.rule_spent(rid, ms.today_key()) == 12 * 80
    assert env.store.market_log(5)[0]["status"] == "comprado"


def test_sniper_off_by_default_and_without_budget(env, monkeypatch):
    listing = {"id": 78, "vendedor": "Outro", "qtd": 5, "preco": 10, "estado": "aberto", "compravelEm": 0, "tipo": "item"}
    monkeypatch.setattr("market.MIN_GAP_S", 0)
    env.store.add_rule("snipe", {"target": "item", "item_id": 23, "moeda": "gold", "max_price": 100,
                                 "account_id": 1, "budget_daily": 1000, "poll_s": 5})

    async def go():
        _answer(env.conn, [listing])
        await env.mgr.market.tick()           # chave geral desligada: nada acontece
        assert not env.mgr.market._tasks

    run(go())
    assert not [m for m in env.conn.market._ws.sent if m["t"] == "market.comprar"]


def test_sniper_never_buys_own_listing_or_above_cap(env, monkeypatch):
    monkeypatch.setattr("market.MIN_GAP_S", 0)
    env.store.add_rule("snipe", {"target": "item", "item_id": 23, "moeda": "gold", "max_price": 100,
                                 "account_id": 1, "budget_daily": 1000, "poll_s": 5})
    env.store.set_setting("sniper_enabled", "1")
    rows = [{"id": 1, "vendedor": "Ash", "qtd": 5, "preco": 10, "estado": "aberto", "compravelEm": 0, "tipo": "item"},
            {"id": 2, "vendedor": "X", "qtd": 5, "preco": 101, "estado": "aberto", "compravelEm": 0, "tipo": "item"}]

    async def go():
        _answer(env.conn, rows, resumo_min=10)
        await env.mgr.market.tick()
        assert not env.mgr.market._tasks

    run(go())
    assert not [m for m in env.conn.market._ws.sent if m["t"] == "market.comprar"]


def test_alert_notifies_once_per_listing(env, monkeypatch):
    monkeypatch.setattr("market.MIN_GAP_S", 0)
    sent = []
    env.mgr.market.notifier = type("N", (), {"send": lambda self, *a, **k: sent.append(a)})()
    env.store.add_rule("alert", {"target": "item", "item_id": 23, "moeda": "gold", "max_price": 100})
    rows = [{"id": 9, "vendedor": "X", "qtd": 3, "preco": 60, "estado": "aberto", "compravelEm": 0, "tipo": "item"}]

    async def go():
        _answer(env.conn, rows, resumo_min=60)
        svc = env.mgr.market
        await svc.tick()
        svc._last_check.clear()
        await svc.tick()

    run(go())
    assert len(sent) == 1 and "Cocoon Stone" in sent[0][0]


def test_price_history_snapshot(env, monkeypatch):
    monkeypatch.setattr("market.MIN_GAP_S", 0)

    async def go():
        _answer(env.conn, [])
        await env.mgr.market.snapshot_if_due()
        await env.mgr.market.snapshot_if_due()   # dentro do intervalo: não repete

    run(go())
    rows = env.store.price_history(23, 0)
    assert len(rows) == 1 and rows[0]["minGold"] == 50


def test_wallet_is_read_only_and_hides_address(env, monkeypatch):
    monkeypatch.setattr("market.MIN_GAP_S", 0)
    painel = {"t": "orbs", "saldo": 120, "precos": {"compra": 0.01, "saque": 0.008, "minimo": 500},
              "deposito": {"meu": "ENDERECO-SECRETO"}, "referencia": "abc",
              "saques": [{"orbs": 500, "usdt": 4, "status": "confirmado"}],
              "extrato": [{"motivo": "market_venda", "delta": 50, "saldo": 120}]}

    def reply(msg):
        assert msg["t"] == "orbs.painel"      # a carteira só faz consulta
        asyncio.get_running_loop().call_soon(env.conn.market.handle_frame, painel)

    async def go():
        env.conn.market._ws.on_send = reply
        return await env.mgr.market.wallet()

    out = run(go())
    assert out["balance"] == 120 and out["withdrawals"][0]["status"] == "confirmado"
    assert "ENDERECO-SECRETO" not in json.dumps(out)


def test_bot_never_sends_withdraw_or_transfer():
    import inspect

    import market
    import market_api
    import market_service
    for mod in (market, market_service, market_api):
        src = inspect.getsource(mod)
        # só pode aparecer em comentário/docstring; nunca como mensagem enviada
        assert '"t": "orbs.sacar"' not in src and '"t": "banco.coins"' not in src


def test_valuation_items_and_shiny(env, monkeypatch):
    monkeypatch.setattr("market.MIN_GAP_S", 0)
    reqs = []

    def reply(msg):
        loop = asyncio.get_running_loop()
        reqs.append(msg["t"])
        h = env.conn.market.handle_frame
        if msg["t"] == "market.itens":
            loop.call_soon(h, {"t": "market", "aba": "itens", "resumo": {"23": {"anuncios": 1, "unidades": 1, "minGold": 5, "minOrb": 2}},
                               "medias": {"23": {"orb": {"media": 40, "unidades": 9}, "gold": {"media": 100, "unidades": 3}}}})
        elif msg["t"] == "market.medias":
            loop.call_soon(h, {"t": "market", "aba": "medias", "dias": 7, "medias": {"23": {"orb": {"media": 40, "unidades": 9}}}})
        elif msg["t"] == "market.historicoGlobal":
            assert msg["tipo"] == "pokemon" and msg["soShiny"] == 1 and msg["moeda"] == "orb" and msg["busca"] == "Pikachu"
            rows = [{"bruto": b, "moeda": "orb"} for b in (100, 300, 200)]
            loop.call_soon(h, {"t": "market", "aba": "historicoGlobal", "seq": msg["seq"], "linhas": rows})
        elif msg["t"] == "orbs.painel":
            loop.call_soon(h, {"t": "orbs", "saldo": 1, "precos": {"saque": 0.01}, "saques": [], "extrato": []})

    async def go():
        env.conn.market._ws.on_send = reply
        v1 = await env.mgr.market.valuation()
        n_hist = reqs.count("market.historicoGlobal")
        await env.mgr.market.valuation()          # a espécie já está em cache: não consulta de novo
        return v1, n_hist, reqs.count("market.historicoGlobal")

    v, first, second = run(go())
    assert v["items"]["23"]["gems"] == 40 and "gold" not in json.dumps(v["items"])
    assert v["usdPerGem"] == 0.01
    assert [s["gems"] for s in v["shinies"]] == [200, 200]          # mediana das vendas; só os shiny contam
    assert first == 1 and second == 1


def test_icon_by_history_description(env):
    env.conn.itens_nossos = {70013: {"name": "Bicycle Fragment", "icon": "items/bike_frag.png"}}
    svc = env.mgr.market
    assert svc.icon_by_name("1× Bicycle Fragment") == "https://pokeidle.io/assets/items/bike_frag.png"
    assert svc.icon_by_name("13× Cocoon Stone") is not None            # nome do catálogo
    assert svc.icon_by_name("Item que não existe") is None


def test_sell_premium_only_when_worth_selling():
    sp = ms.sell_premium
    assert sp(398, 217, 6975, 0.3) == pytest.approx(398 / 217 - 1)   # chave bem acima da média
    assert sp(250, 217, 6975, 0.3) is None                           # só +15%: abaixo do limite
    assert sp(2, 217, 6975, 0.3) is None                             # preço de fachada
    assert sp(400, 217, 1, 0.3) is None                              # quase sem vendas: média não confiável
    assert sp(None, 217, 50, 0.3) is None and sp(400, None, 50, 0.3) is None


# ------------------------------------------------------------------ sniper com várias contas
def test_rule_accepts_many_accounts_and_stays_compatible(env):
    env.mgr._conns[2] = FakeConn(2, "Misty")
    post = lambda b: env.post("/api/market/rules", json=b, headers=H)  # noqa: E731
    r = post(snipe_body(account_id=None, account_ids=[1, 2, 2])).json()
    assert r["spec"]["account_ids"] == [1, 2] and r["spec"]["account_id"] == 1     # sem repetidas; 1ª = legado
    assert post(snipe_body(account_id=None, account_ids=[1, 9])).status_code == 422  # uma delas não existe
    assert post(snipe_body(account_id=None, account_ids=[])).status_code == 422
    assert ms.rule_account_ids({"account_id": 3}) == [3]                            # regra antiga continua valendo
    assert ms.rule_account_ids({"account_id": 3, "account_ids": [1, 2]}) == [1, 2]


def test_sniper_all_accounts_try_same_listing(env, monkeypatch):
    other = FakeConn(2, "Misty")
    env.mgr._conns[2] = other
    listing = {"id": 77, "vendedor": "Outro", "qtd": 50, "preco": 80, "estado": "aberto", "comprador": None,
               "compravelEm": 0, "tipo": "item", "moeda": "gold"}
    monkeypatch.setattr("market.MIN_GAP_S", 0)
    rid = env.store.add_rule("snipe", {"target": "item", "item_id": 23, "moeda": "gold", "max_price": 100,
                                       "account_id": 1, "account_ids": [1, 2], "budget_daily": 1000, "poll_s": 5})
    env.store.set_setting("sniper_enabled", "1")

    async def go():
        _answer(env.conn, [listing])
        _answer(other, [listing])
        svc = env.mgr.market
        await svc.tick()
        assert len(svc._tasks) == 2                        # as duas contas disputam o mesmo anúncio
        await asyncio.gather(*list(svc._tasks))
        assert not any(svc._reserved.values()) and not svc._inflight

    run(go())
    for c in (env.conn, other):
        buy = [m for m in c.market._ws.sent if m["t"] == "market.comprar"]
        assert len(buy) == 1 and buy[0]["id"] == 77
    # o orçamento diário vale por conta: cada uma gasta até o seu próprio teto (1000 // 80 = 12)
    for c in (env.conn, other):
        assert [m for m in c.market._ws.sent if m["t"] == "market.comprar"][0]["qtd"] == 12
        assert env.store.account_spent(rid, c.acc.index, ms.today_key()) == 12 * 80
    assert env.store.rule_spent(rid, ms.today_key()) == 2 * 12 * 80


def test_discord_only_wins_grouped_with_dotted_numbers(env, monkeypatch):
    other = FakeConn(2, "Misty", gold=10_000_000)
    env.conn.estado["gold"] = 10_000_000
    env.mgr._conns[2] = other
    sent = []
    env.mgr.market.notifier = type("N", (), {"send": lambda self, *a, **k: sent.append((a, k))})()
    monkeypatch.setattr("market.MIN_GAP_S", 0)
    monkeypatch.setattr("market_service.WIN_BATCH_S", 0.05)
    listing = {"id": 5, "vendedor": "Outro", "qtd": 50, "preco": 100_000, "estado": "aberto", "compravelEm": 0, "tipo": "item", "moeda": "gold"}
    env.store.add_rule("snipe", {"target": "item", "item_id": 23, "moeda": "gold", "max_price": 100_000, "account_id": 1,
                                 "account_ids": [1, 2], "budget_daily": 1_000_000, "qty_max": 5, "poll_s": 5})
    env.store.set_setting("sniper_enabled", "1")

    async def go():
        _answer(env.conn, [listing], resumo_min=100_000)
        _answer(other, [listing], resumo_min=100_000)
        svc = env.mgr.market
        await svc.tick()
        await asyncio.gather(*list(svc._tasks))
        await asyncio.sleep(0.2)

    run(go())
    assert len(sent) == 1                                     # as duas contas saem numa mensagem só
    (title, _desc, _color, fields), kw = sent[0]
    assert "2 contas" in title and "thumbnail" in kw
    assert ("Total", "10× · 1.000.000 Gold", False) in fields  # 5× por conta, com ponto de milhar
    assert ms.fmt_n(4899999) == "4.899.999"



# ------------------------------------------------------------------ relógio do servidor e hora da compra
def test_clock_uses_least_delayed_sample():
    mc = make_client()
    now = int(time.time() * 1000)
    for delay in (400, 60, 150, 90):                       # a rede só atrasa a amostra, nunca adianta
        mc.note_server_time(now + 5000 - delay)
    assert 4900 < mc.clock_offset_ms <= 5000 - 55           # vale a menos atrasada (60 ms)
    mc.clock_offset_ms = 0                                  # definir à mão apaga as amostras
    assert mc.clock_offset_ms == 0


def test_sleep_until_server_fires_just_after_target():
    async def go():
        mc = make_client()
        mc.clock_offset_ms = 250                            # o servidor está 250 ms à frente
        target = mc.server_now_ms() + 400
        await mc.sleep_until_server(target)
        late = mc.server_now_ms() - target
        assert 0 <= late < 120                              # nunca antes, e logo depois da liberação

    run(go())


def test_buy_does_not_wait_for_request_gap(monkeypatch):
    async def go():
        mc = make_client()
        mc._ws.on_send = lambda m: asyncio.get_running_loop().call_soon(
            mc.handle_frame, {"t": "batalha", "ev": [{"k": "marketComprado", "descricao": "x", "total": 10, "moeda": "gold"}]})
        mc._last_sent = time.monotonic()                    # acabou de consultar o mercado
        t0 = time.monotonic()
        assert (await mc.comprar(1, 1, 10, "gold"))["status"] == "comprado"
        assert time.monotonic() - t0 < 0.3                  # a consulta esperaria 0,5 s; a compra não

    run(go())


# ------------------------------------------------------------------ várias compras ao mesmo tempo na mesma conta
def test_concurrent_buys_on_one_account_are_matched():
    async def go():
        mc = make_client()
        feed = lambda ev: mc.handle_frame({"t": "batalha", "ev": [ev]})  # noqa: E731
        a = asyncio.create_task(mc.comprar(1, 2, 100, "gold"))     # entra no sorteio
        b = asyncio.create_task(mc.comprar(2, 3, 50, "gold"))      # já liberado: compra na hora
        c = asyncio.create_task(mc.comprar(3, 1, 10, "gold"))      # alguém levou antes
        await asyncio.sleep(0)
        await asyncio.sleep(0.01)
        assert len([m for m in mc._ws.sent if m["t"] == "market.comprar"]) == 3   # os 3 saem sem esperar um ao outro
        feed({"k": "aviso", "msg": "market.sorteio"})                              # resposta do 1º enviado
        feed({"k": "marketComprado", "descricao": "3× X", "total": 150, "moeda": "gold"})   # casa pelo total: é o 2º
        feed({"k": "aviso", "msg": "esse anúncio já saiu"})                        # sobrou o 3º sem resposta
        feed({"k": "aviso", "msg": "market.sorteioPerdeu"})                        # fim do sorteio: é o 1º
        ra, rb, rc = await asyncio.gather(a, b, c)
        assert rb["status"] == "comprado" and rb["total"] == 150
        assert rc["status"] == "indisponivel"
        assert ra["status"] == "perdeu_sorteio"
        assert not mc._buys

    run(go())


def test_only_n_left_is_reported_and_sniper_takes_the_rest(env, monkeypatch):
    monkeypatch.setattr("market.MIN_GAP_S", 0)
    listing = {"id": 31, "vendedor": "Outro", "qtd": 3, "preco": 80, "estado": "aberto", "compravelEm": 0, "tipo": "item", "moeda": "gold"}
    rid = env.store.add_rule("snipe", {"target": "item", "item_id": 23, "moeda": "gold", "max_price": 100,
                                       "account_id": 1, "budget_daily": 1000, "qty_max": 3, "poll_s": 5})
    env.store.set_setting("sniper_enabled", "1")

    async def go():
        _answer(env.conn, [listing])
        ws = env.conn.market._ws
        base = ws.on_send

        def reply(msg):
            if msg["t"] == "market.comprar" and msg["qtd"] > 1:   # pedimos 3, só resta 1
                asyncio.get_running_loop().call_soon(env.conn.market.handle_frame, {"t": "batalha", "ev": [{"k": "aviso", "msg": "só restam 1"}]})
            else:
                base(msg)
        ws.on_send = reply
        svc = env.mgr.market
        await svc.tick()
        await asyncio.gather(*list(svc._tasks))

    run(go())
    buys = [m for m in env.conn.market._ws.sent if m["t"] == "market.comprar"]
    assert [b["qtd"] for b in buys] == [3, 1]                    # tentou 3 e, sabendo que sobrou 1, levou 1
    assert env.store.market_log(1)[0]["status"] == "comprado"


def test_sniper_without_daily_budget_is_limited_by_balance(env, monkeypatch):
    env.conn.estado["gold"] = 400                                           # saldo para só 5 unidades de 80
    listing = {"id": 41, "vendedor": "Outro", "qtd": 50, "preco": 80, "estado": "aberto", "compravelEm": 0, "tipo": "item", "moeda": "gold"}
    monkeypatch.setattr("market.MIN_GAP_S", 0)
    env.store.add_rule("snipe", {"target": "item", "item_id": 23, "moeda": "gold", "max_price": 100,
                                 "account_id": 1, "account_ids": [1], "budget_daily": 0, "poll_s": 5})
    env.store.set_setting("sniper_enabled", "1")

    async def go():
        _answer(env.conn, [listing])
        await env.mgr.market.tick()
        await asyncio.gather(*list(env.mgr.market._tasks))

    run(go())
    buy = [m for m in env.conn.market._ws.sent if m["t"] == "market.comprar"]
    assert len(buy) == 1 and buy[0]["qtd"] == 5                              # sem teto diário: só o saldo limita


def test_stats_routes_use_site_and_fall_back_to_local(env, monkeypatch):
    import market_hub as mh
    from tests.test_market_hub import RESUMO

    async def ok(self, url):
        return RESUMO if "resumo" in url else {"pontos": [{"dia": "2026-11-01", "mediana": 10, "p25": 8, "p75": 12, "vendas": 3, "unidades": 5, "volume": 50}]}

    monkeypatch.setattr(mh.HubClient, "_fetch", ok)
    assert env.get("/api/market/stats").status_code == 401
    r = env.get("/api/market/stats?moeda=gold&period=7d", headers=H).json()
    assert r["source"] == "hub" and r["groups"][0]["name"] == "Earth Stone"
    d = env.get("/api/market/stats/detail?kind=item&name=Earth%20Stone&period=7d", headers=H).json()
    assert d["source"] == "hub" and d["points"][0]["avg"] == 10.0

    async def down(self, url):
        raise mh.HubError("fora")

    monkeypatch.setattr(mh.HubClient, "_fetch", down)
    monkeypatch.setattr(mh.HubClient, "get", lambda self, p, t: (_ for _ in ()).throw(mh.HubError("fora")))
    r = env.get("/api/market/stats?moeda=gold&period=7d", headers=H).json()
    assert r["source"] == "local" and r["hubDown"] is True
    assert env.get("/api/market/stats?moeda=gold&period=24h", headers=H).json()["hubDown"] is False
    d = env.get("/api/market/stats/detail?kind=item&name=Earth%20Stone&period=7d", headers=H).json()
    assert d["source"] == "local"


# ------------------------------------------------------------------ Hotfix 2 Parte A: aviso + sell de itens
def test_criar_aviso_market_key_without_buy_resolves_recusado_not_timeout(monkeypatch):
    """Causa raiz do market_timeout: `k == 'aviso'` com só venda em voo (sem compra) deve encerrar como recusado."""
    monkeypatch.setattr("market.BUY_TIMEOUT_S", 0.1)

    async def go():
        mc = _criar_client()
        mc._ws.on_send = lambda m: asyncio.get_running_loop().call_soon(
            mc.handle_frame, {"t": "batalha", "ev": [{"k": "aviso", "msg": "market.semTaxaAnuncio"}]})
        r = await mc.criar(123, 100, "orb", 3)
        assert r == {"status": "recusado", "code": "market.semTaxaAnuncio", "detail": "market.semTaxaAnuncio"}
        assert mc._sells == []

    run(go())


def test_criar_aviso_non_market_text_without_buy_resolves_recusado(monkeypatch):
    """Recusa em texto/chave fora de `market.*` via `batalha.ev` `aviso` não pode ser descartada até dar timeout."""
    monkeypatch.setattr("market.BUY_TIMEOUT_S", 0.1)

    async def go():
        mc = _criar_client()
        mc._ws.on_send = lambda m: asyncio.get_running_loop().call_soon(
            mc.handle_frame, {"t": "batalha", "ev": [{"k": "aviso", "msg": "Você não pode anunciar este item agora"}]})
        r = await mc.criar(123, 100, "orb", 3)
        assert r == {
            "status": "recusado",
            "code": "Você não pode anunciar este item agora",
            "detail": "Você não pode anunciar este item agora",
        }
        assert mc._sells == []

    run(go())


def test_criar_aviso_with_buy_in_flight_preserves_buy_behavior():
    """Com compra e venda no ar: `market.sorteio` só atualiza a compra; `market.semSaldo` marca venda indeterminado e preserva compra."""
    async def go():
        mc = _criar_client()
        sell = asyncio.create_task(mc.criar(123, 100, "orb", 3))
        buy = asyncio.create_task(mc.comprar(7, 1, 10, "gold"))
        await asyncio.sleep(0.01)

        mc.handle_frame({"t": "batalha", "ev": [{"k": "aviso", "msg": "market.sorteio"}]})
        assert not sell.done()
        assert mc._buys[0].state == "sorteio"

        mc.handle_frame({"t": "batalha", "ev": [{"k": "aviso", "msg": "market.semSaldo"}]})
        r_sell = await sell
        assert r_sell["status"] == "indeterminado"
        assert not buy.done()

        mc.handle_frame({"t": "batalha", "ev": [{"k": "marketComprado", "descricao": "1× Item", "total": 10, "moeda": "gold"}]})
        r_buy = await buy
        assert r_buy["status"] == "comprado"

    run(go())


def test_trace_logs_frames_when_sell_is_in_flight(caplog, monkeypatch):
    """_trace deve registrar eventos/erros no journal quando houver venda em voo (mesmo sem compra)."""
    monkeypatch.setattr("market.BUY_TIMEOUT_S", 0.1)
    async def go():
        mc = _criar_client()
        mc._ws.on_send = lambda m: asyncio.get_running_loop().call_soon(
            mc.handle_frame, {"t": "batalha", "ev": [{"k": "aviso", "msg": "market.semTaxaAnuncio"}]})
        with caplog.at_level("INFO", logger="market"):
            await mc.criar(123, 100, "orb", 3)
        assert any("market.semTaxaAnuncio" in rec.getMessage() for rec in caplog.records)

    run(go())


def test_criar_item_frame_and_local_validation():
    """Anúncio de item envia `tipo: 'item'`, `itemId`, `pokemonId: None`, `dias: None` no shape exato do contrato."""
    async def go():
        mc = _criar_client()
        mc._ws.on_send = lambda m: asyncio.get_running_loop().call_soon(
            mc.handle_frame, {"t": "batalha", "ev": [{"k": "marketCriado", "descricao": "5× Rare Token"}]})
        res = await mc.criar(None, 500, "gold", None, qtd=5, item_id=42)
        expected = {
            "t": "market.criar",
            "tipo": "item",
            "itemId": 42,
            "pokemonId": None,
            "casaId": None,
            "bicicletaId": None,
            "qtd": 5,
            "preco": 500,
            "moeda": "gold",
            "dias": None,
        }
        assert mc._ws.sent[0] == expected
        assert list(mc._ws.sent[0]) == list(market.SELL_FRAME_TEMPLATE)
        assert res["status"] == "criado"

        with pytest.raises(MarketError):
            await mc.criar(None, 500, "gold", 3, qtd=5, item_id=42)      # item não aceita dias
        with pytest.raises(MarketError):
            await mc.criar(123, 500, "gold", 3, qtd=1, item_id=42)       # ambos
        with pytest.raises(MarketError):
            await mc.criar(None, 500, "gold", None, qtd=1, item_id=None) # nenhum
        with pytest.raises(MarketError):
            await mc.criar(None, 500, "gold", None, qtd=1, item_id=True) # bool

    run(go())


def test_sell_api_item_multiple_lots_and_validation(env, monkeypatch):
    """POST /api/market/sell aceita item_id + qty>=1, permite múltiplos lotes do mesmo item e rejeita payloads inválidos."""
    monkeypatch.setattr("market.MIN_GAP_S", 0)
    env.conn.market._ws.on_send = _responder(
        env, {"t": "batalha", "ev": [{"k": "marketCriado", "descricao": "5× Rare Token"}]})

    item_body = {"account_id": 1, "item_id": 42, "qty": 5, "price": 500, "currency": "gold"}
    r1 = env.post("/api/market/sell", json=item_body, headers=hk(30))
    r2 = env.post("/api/market/sell", json={**item_body, "qty": 3, "price": 550}, headers=hk(31))
    assert r1.status_code == 200 and r1.json()["status"] == "criado"
    assert r2.status_code == 200 and r2.json()["status"] == "criado"
    frames = _criar_frames(env)
    assert len(frames) == 2
    assert frames[0]["tipo"] == "item" and frames[0]["itemId"] == 42 and frames[0]["qtd"] == 5 and frames[0]["dias"] is None
    assert frames[1]["tipo"] == "item" and frames[1]["itemId"] == 42 and frames[1]["qtd"] == 3 and frames[1]["dias"] is None
    logs = env.store.market_log(5)
    assert any("item 42 ×5" in entry["text"] for entry in logs)

    # Validações de SellIn (422)
    invalid_bodies = [
        {"account_id": 1, "pokemon_id": 123, "item_id": 42, "price": 100, "currency": "gold", "days": 3},  # ambos
        {"account_id": 1, "price": 100, "currency": "gold"},                                                # nenhum
        {"account_id": 1, "item_id": 0, "qty": 1, "price": 100, "currency": "gold"},                        # item_id <= 0
        {"account_id": 1, "item_id": True, "qty": 1, "price": 100, "currency": "gold"},                     # bool
        {"account_id": 1, "pokemon_id": True, "price": 100, "currency": "gold", "days": 3},                 # bool
        {"account_id": 1, "item_id": 42, "qty": True, "price": 100, "currency": "gold"},                    # bool qty
        {"account_id": 1, "item_id": 42, "qty": 0, "price": 100, "currency": "gold"},                       # qty <= 0
        {"account_id": 1, "item_id": 42, "qty": 2, "price": 100, "currency": "gold", "days": 3},            # item com days
        {"account_id": 1, "pokemon_id": 123, "price": 100, "currency": "gold"},                             # pokemon sem days
        {"account_id": 1, "pokemon_id": 123, "price": 100, "currency": "gold", "days": True},               # bool days
    ]
    for bad in invalid_bodies:
        resp = env.post("/api/market/sell", json=bad, headers=hk(32))
        assert resp.status_code == 422, f"esperava 422 para {bad}, veio {resp.status_code}: {resp.text}"
