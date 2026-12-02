"""Compra na loja em diamante (`loja.comprar`): allow-list fechada, teto duro, um frame, sem retry."""
import hashlib
import json
import time
import types

import pytest
from fastapi.testclient import TestClient

import actions_api
from auth import Auth
from config import build_account_config
from connection import AccountConnection, State
from manager import AccountManager
from notify import DailyStats, Notifier
from telemetry import create_app

APIKEY = "chave-de-teste"
H = {"Authorization": f"Bearer {APIKEY}"}
TOKEN = "tok_" + "w" * 30


def hk(n: int) -> dict:
    return {**H, "X-Idempotency-Key": f"teste-loja-{n:08d}"}


class PushWS:
    """Socket falso que, ao receber o frame, aplica o `estado` como o servidor faria."""

    def __init__(self, conn, efeito):
        self.conn = conn
        self.efeito = efeito
        self.sent: list[dict] = []

    async def send(self, raw):
        frame = json.loads(raw)
        self.sent.append(frame)
        self.efeito(self.conn)


def _vip(conn):
    loja = conn.estado.setdefault("loja", {})
    conn.estado["diamonds"] = conn.estado["diamonds"] - 10
    loja["vipAte"] = int(time.time() * 1000) + 30 * 86400_000


def _atrasados(conn):
    loja = conn.estado.setdefault("loja", {})
    conn.estado["diamonds"] = conn.estado["diamonds"] - 1000
    loja["atrasados"] = {"alvo": 3093, "mult": 500}


@pytest.fixture
def env(store, tmp_path, monkeypatch):
    monkeypatch.setattr(actions_api, "LOJA_BUY_TIMEOUT_S", 0.3)  # 1 volta do poll

    mgr = AccountManager(store, Notifier(""), DailyStats(path=str(tmp_path / "d.json")))

    def fake_spawn(self, row):
        conn = AccountConnection(build_account_config(row), self.settings(), self.notifier, self.daily)
        self._conns[conn.acc.index] = conn

    monkeypatch.setattr(AccountManager, "_spawn", fake_spawn)
    acc1 = mgr.add({"nick": "Ash", "token": TOKEN, "device_id": "dev-12345678"})
    conn = mgr.get(acc1)
    conn.state = State.ONLINE
    conn.estado.update({
        "level": 76, "diamonds": 1010, "huntSlug": "shellder",
        "loja": {"vipAte": 0, "atrasados": None},
    })
    # No welcome real o catálogo vive no TOPO (`welcome.lojaProdutos`), fora do `estado`;
    # é o que `_apply_welcome` cacheia em `conn.loja_produtos`.
    conn.loja_produtos = [
        {"id": "vip30", "nome": "30 Dias de VIP", "preco": 10, "grupo": "vip"},
        {"id": "atrasados", "nome": "Boost dos Atrasados", "preco": 1000, "grupo": "pacotes"},
        {"id": "pacote_shiny_hunter_30d", "nome": "Pacote Shiny Hunter (30d)", "preco": 2000},
    ]
    app = create_app(mgr.connections, Auth(store, exposed=False, env_token=APIKEY), manager=mgr, store=store)
    return types.SimpleNamespace(client=TestClient(app), app=app, mgr=mgr, acc1=acc1, conn=conn, store=store)


def bind(env, efeito):
    ws = PushWS(env.conn, efeito)
    env.conn.hunt._ws = ws
    return ws


def test_vip30_um_frame_e_confirma_por_estado(env):
    ws = bind(env, _vip)
    r = env.client.post("/api/accounts/1/loja/comprar", headers=hk(1),
                        json={"id": "vip30", "max_diamonds": 1010})
    assert r.status_code == 200, r.text
    body = r.json()
    assert ws.sent == [{"t": "loja.comprar", "id": "vip30"}]     # nada de precoVisto no VIP
    assert body["confirmed"] is True and body["spent"] == 10
    assert body["diamonds_before"] == 1010 and body["diamonds_after"] == 1000
    assert body["vip_ate"] > 0


def test_atrasados_manda_preco_visto_e_cobra_mil(env):
    ws = bind(env, _atrasados)
    r = env.client.post("/api/accounts/1/loja/comprar", headers=hk(2),
                        json={"id": "atrasados", "max_diamonds": 1010, "preco_visto": 1000})
    assert r.status_code == 200, r.text
    assert ws.sent == [{"t": "loja.comprar", "id": "atrasados", "precoVisto": 1000}]
    body = r.json()
    assert body["spent"] == 1000 and body["atrasados"]["alvo"] == 3093
    assert body["diamonds_after"] == 10


def test_atrasados_sem_preco_visto_nao_compra(env):
    ws = bind(env, _atrasados)
    r = env.client.post("/api/accounts/1/loja/comprar", headers=hk(3),
                        json={"id": "atrasados", "max_diamonds": 1010})
    assert r.status_code == 409 and r.json()["code"] == "preco_indeterminado"
    assert ws.sent == []


def test_produto_fora_da_allowlist(env):
    ws = bind(env, _vip)
    r = env.client.post("/api/accounts/1/loja/comprar", headers=hk(4),
                        json={"id": "pacote_shiny_hunter_30d", "max_diamonds": 5000})
    assert r.status_code == 409 and r.json()["code"] == "produto_nao_permitido"
    assert ws.sent == []


def test_acima_do_teto_nao_compra(env):
    ws = bind(env, _atrasados)
    r = env.client.post("/api/accounts/1/loja/comprar", headers=hk(5),
                        json={"id": "atrasados", "max_diamonds": 999, "preco_visto": 1000})
    assert r.status_code == 409 and r.json()["code"] == "acima_do_teto"
    assert ws.sent == []


def test_saldo_insuficiente(env):
    env.conn.estado["diamonds"] = 5
    ws = bind(env, _vip)
    r = env.client.post("/api/accounts/1/loja/comprar", headers=hk(6),
                        json={"id": "vip30", "max_diamonds": 10})
    assert r.status_code == 409 and r.json()["code"] == "saldo_insuficiente"
    assert ws.sent == []


def test_boost_ja_ativo_nao_compra_de_novo(env):
    env.conn.estado["loja"]["atrasados"] = {"alvo": 3093, "mult": 500}
    ws = bind(env, _atrasados)
    r = env.client.post("/api/accounts/1/loja/comprar", headers=hk(7),
                        json={"id": "atrasados", "max_diamonds": 1010, "preco_visto": 1000})
    assert r.status_code == 409 and r.json()["code"] == "ja_ativo"
    assert ws.sent == []


def test_sem_idempotency_key_eh_400_e_nao_envia(env):
    ws = bind(env, _vip)
    r = env.client.post("/api/accounts/1/loja/comprar", headers=H,
                        json={"id": "vip30", "max_diamonds": 1010})
    assert r.status_code == 400
    assert ws.sent == []


def test_replay_da_mesma_chave_nao_reenvia(env):
    ws = bind(env, _vip)
    a = env.client.post("/api/accounts/1/loja/comprar", headers=hk(8),
                        json={"id": "vip30", "max_diamonds": 1010})
    b = env.client.post("/api/accounts/1/loja/comprar", headers=hk(8),
                        json={"id": "vip30", "max_diamonds": 1010})
    assert a.status_code == b.status_code == 200
    assert b.json() == a.json()
    assert len(ws.sent) == 1                                     # o replay não manda frame


def test_servidor_nao_confirma_vira_504_sem_reenvio(env):
    ws = bind(env, lambda conn: None)                            # estado nunca muda
    r = env.client.post("/api/accounts/1/loja/comprar", headers=hk(9),
                        json={"id": "vip30", "max_diamonds": 1010})
    assert r.status_code == 504 and r.json()["code"] == "compra_nao_confirmada"
    assert len(ws.sent) == 1                                     # um frame, nenhum retry


def test_apply_welcome_cacheia_catalogo_do_topo_e_da_rota(env):
    """O welcome real traz `lojaProdutos` no TOPO; a rota lê o cache, não o `estado`."""
    conn = env.conn
    conn.loja_produtos = []
    conn.estado.pop("lojaProdutos", None)
    conn._apply_welcome({
        "estado": {"level": 76, "diamonds": 1010, "loja": {"vipAte": 0, "atrasados": None}},
        "lojaProdutos": [{"id": "vip30", "preco": 10}, {"id": "atrasados", "preco": 1000}],
        "hunts": [],
    })
    assert [p["id"] for p in conn.loja_produtos] == ["vip30", "atrasados"]

    bind(env, _vip)
    r = env.client.post("/api/accounts/1/loja/comprar", headers=hk(10),
                        json={"id": "vip30", "max_diamonds": 1010})
    assert r.status_code == 200, r.text
    assert r.json()["spent"] == 10


def test_welcome_sem_catalogo_mantem_o_ultimo(env):
    conn = env.conn
    antes = list(conn.loja_produtos)
    conn._apply_welcome({"estado": {"level": 76, "diamonds": 1010, "loja": {}}, "hunts": []})
    assert conn.loja_produtos == antes


def _cobra(conn, valor: int, produto: str = "vip"):
    """Efeito que cobra um valor qualquer e entrega o produto — para a guarda de confirmação."""
    loja = conn.estado.setdefault("loja", {})
    conn.estado["diamonds"] = conn.estado["diamonds"] - valor
    if produto == "vip":
        loja["vipAte"] = int(time.time() * 1000) + 30 * 86400_000
    else:
        loja["atrasados"] = {"alvo": 3093, "mult": 500}


def test_cobranca_acima_do_teto_vira_502(env):
    """Produto entregue, mas cobrado acima do teto declarado: 502, nunca `confirmed`."""
    env.conn.estado["diamonds"] = 6000
    ws = bind(env, lambda conn: _cobra(conn, 1500))
    r = env.client.post("/api/accounts/1/loja/comprar", headers=hk(11),
                        json={"id": "vip30", "max_diamonds": 1010})
    assert r.status_code == 502, r.text
    body = r.json()
    assert body["code"] == "cobranca_divergente" and body["confirmed"] is False
    assert body["spent"] == 1500 and body["max_diamonds"] == 1010
    assert body["diamonds_after"] >= 0
    assert len(ws.sent) == 1                                     # um frame, nenhum reenvio


def test_saldo_negativo_vira_502(env):
    """Cobrança que deixa o saldo negativo não certifica nada."""
    ws = bind(env, lambda conn: _cobra(conn, 5000))
    r = env.client.post("/api/accounts/1/loja/comprar", headers=hk(12),
                        json={"id": "vip30", "max_diamonds": 1010})
    assert r.status_code == 502, r.text
    body = r.json()
    assert body["code"] == "cobranca_divergente" and body["confirmed"] is False
    assert body["diamonds_after"] == -3990 and body["spent"] == 5000
    assert len(ws.sent) == 1


def test_cobranca_acima_do_preco_sem_estourar_teto_vira_502(env):
    """Cobrança acima do preço mas abaixo do teto: 502 pelo `spent > preco`, não pelo teto."""
    ws = bind(env, lambda conn: _cobra(conn, 50))
    r = env.client.post("/api/accounts/1/loja/comprar", headers=hk(45),
                        json={"id": "vip30", "max_diamonds": 1010})
    assert r.status_code == 502, r.text
    body = r.json()
    assert body["code"] == "cobranca_divergente" and body["confirmed"] is False
    assert body["spent"] == 50 and body["max_diamonds"] == 1010
    assert body["diamonds_after"] == 960
    assert len(ws.sent) == 1


def test_cobranca_abaixo_do_preco_certifica_com_flag_ambigua(env):
    """Cobrança menor que o declarado (prorrateado/crédito concorrente): 200 + `cobranca_ambigua`."""
    ws = bind(env, lambda conn: _cobra(conn, 5))
    r = env.client.post("/api/accounts/1/loja/comprar", headers=hk(41),
                        json={"id": "vip30", "max_diamonds": 1010})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["confirmed"] is True and body["spent"] == 5
    assert body["cobranca_ambigua"] is True
    assert body["diamonds_after"] == 1005
    assert len(ws.sent) == 1


def test_debito_com_credito_na_mesma_janela_certifica_com_flag(env):
    """Débito de 1.000 e +50 de loot no mesmo estado: 200 `spent:950` + flag, nunca 502."""
    def efeito(conn):
        loja = conn.estado.setdefault("loja", {})
        conn.estado["diamonds"] = conn.estado["diamonds"] - 1000 + 50
        loja["atrasados"] = {"alvo": 3093, "mult": 500}

    ws = bind(env, efeito)
    r = env.client.post("/api/accounts/1/loja/comprar", headers=hk(42),
                        json={"id": "atrasados", "max_diamonds": 1010, "preco_visto": 1000})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["confirmed"] is True and body["spent"] == 950
    assert body["cobranca_ambigua"] is True
    assert body["diamonds_after"] == 60
    assert len(ws.sent) == 1


def test_loot_no_meio_do_poll_nao_certifica(env):
    """+50 de loot durante o poll muda `diamonds` mas não é evidência de produto: sem certificar."""
    ws = bind(env, lambda conn: conn.estado.__setitem__("diamonds", conn.estado["diamonds"] + 50))
    r = env.client.post("/api/accounts/1/loja/comprar", headers=hk(13),
                        json={"id": "vip30", "max_diamonds": 1010})
    assert r.status_code == 504, r.text
    assert r.json()["code"] == "compra_nao_confirmada"
    assert r.json().get("confirmed") is not True
    assert len(ws.sent) == 1


def test_504_sem_saldo_medido_reporta_null_nunca_zero(env):
    """Welcome parcial no meio do poll pode apagar `diamonds`: o 504 reporta `null`, nunca 0."""
    def efeito(conn):
        conn.estado.pop("diamonds", None)
        conn.estado.pop("eu", None)

    ws = bind(env, efeito)
    r = env.client.post("/api/accounts/1/loja/comprar", headers=hk(16),
                        json={"id": "vip30", "max_diamonds": 1010})
    assert r.status_code == 504, r.text
    body = r.json()
    assert body["code"] == "compra_nao_confirmada"
    assert body["outcome"] == "unknown"                          # desfecho desconhecido, não falha
    assert "confirmed" not in body                               # não certifica nada
    assert body["diamonds_before"] == 1010
    assert body["diamonds_after"] is None                        # não medido ≠ 0
    assert body["preco"] == 10 and body["max_diamonds"] == 1010
    assert "releia o saldo" in body["error"] and "não reenvie" in body["error"]
    assert "releia o saldo" in body["acao"]
    assert len(ws.sent) == 1


def test_504_le_o_saldo_de_eu_quando_o_topo_some(env):
    """Saldo só em `eu` (welcome parcial): o 504 reporta o valor medido, não 0."""
    def efeito(conn):
        d = conn.estado.pop("diamonds", None)
        conn.estado.setdefault("eu", {})["diamonds"] = d

    ws = bind(env, efeito)
    r = env.client.post("/api/accounts/1/loja/comprar", headers=hk(17),
                        json={"id": "vip30", "max_diamonds": 1010})
    assert r.status_code == 504, r.text
    assert r.json()["diamonds_after"] == 1010                    # medido em `eu`, não 0
    assert len(ws.sent) == 1


def test_saldo_none_no_topo_cai_para_eu_e_compra(env):
    """`diamonds` presente e None não é 0: cai para `eu.diamonds` (mesma convenção do poll)."""
    env.conn.estado["diamonds"] = None
    env.conn.estado.setdefault("eu", {})["diamonds"] = 1010

    def efeito(conn):
        conn.estado["eu"]["diamonds"] = 1000
        conn.estado.setdefault("loja", {})["vipAte"] = int(time.time() * 1000) + 30 * 86400_000

    ws = bind(env, efeito)
    r = env.client.post("/api/accounts/1/loja/comprar", headers=hk(43),
                        json={"id": "vip30", "max_diamonds": 1010})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["confirmed"] is True and body["spent"] == 10
    assert body["diamonds_before"] == 1010 and body["diamonds_after"] == 1000
    assert "cobranca_ambigua" not in body
    assert len(ws.sent) == 1


def test_504_gravado_replay_devolve_o_mesmo_504_sem_segundo_frame(env):
    """Desfecho `unknown` fica gravado como desfecho: a mesma chave devolve o 504, sem frame novo."""
    ws = bind(env, lambda conn: None)
    pedido = {"id": "vip30", "max_diamonds": 1010}
    a = env.client.post("/api/accounts/1/loja/comprar", headers=hk(18), json=pedido)
    b = env.client.post("/api/accounts/1/loja/comprar", headers=hk(18), json=pedido)
    assert a.status_code == b.status_code == 504, (a.text, b.text)
    assert b.json() == a.json()
    assert b.json()["outcome"] == "unknown"
    assert b.headers.get("X-Idempotent-Replay") == "true"
    assert len(ws.sent) == 1                                     # o replay não manda frame


def test_credito_entre_produto_e_debito_nao_vira_502(env):
    """Produto entregue e +50 de crédito antes do débito: 504 `unknown`, nunca 502 (regressão barrada)."""
    def efeito(conn):
        loja = conn.estado.setdefault("loja", {})
        conn.estado["diamonds"] = conn.estado["diamonds"] + 50    # crédito/loot, sem débito
        loja["vipAte"] = int(time.time() * 1000) + 30 * 86400_000

    ws = bind(env, efeito)
    r = env.client.post("/api/accounts/1/loja/comprar", headers=hk(19),
                        json={"id": "vip30", "max_diamonds": 1010})
    assert r.status_code == 504, r.text                          # não é divergência: é unknown
    body = r.json()
    assert body["code"] == "compra_nao_confirmada" and body["outcome"] == "unknown"
    assert "confirmed" not in body
    assert body["diamonds_after"] == 1060                        # o valor medido, sem inventar
    assert len(ws.sent) == 1


def test_preco_visto_so_no_frame_do_atrasados(env):
    """O frame do VIP é `{t, id}`, como no cliente; `preco_visto` de fora é ignorado nele."""
    ws = bind(env, _vip)
    r = env.client.post("/api/accounts/1/loja/comprar", headers=hk(14),
                        json={"id": "vip30", "max_diamonds": 1010, "preco_visto": 5})
    assert r.status_code == 200, r.text
    assert ws.sent == [{"t": "loja.comprar", "id": "vip30"}]
    assert r.json()["preco"] == 10 and r.json()["spent"] == 10   # preço do catálogo, não o card


def test_preco_visto_acima_do_catalogo_e_limitado(env):
    """O card não pode cobrar acima do preço que o catálogo publica para o produto."""
    ws = bind(env, _atrasados)
    r = env.client.post("/api/accounts/1/loja/comprar", headers=hk(15),
                        json={"id": "atrasados", "max_diamonds": 1010, "preco_visto": 1005})
    assert r.status_code == 200, r.text
    assert ws.sent == [{"t": "loja.comprar", "id": "atrasados", "precoVisto": 1000}]
    assert r.json()["preco"] == 1000 and r.json()["spent"] == 1000


# ---------------------------------------------------------------- P2.6: uma compra por conta
def _post_concurrent(env, pedidos):
    """Manda os POSTs no MESMO event loop (httpx.ASGITransport): as requisições intercalam."""
    import asyncio

    import httpx

    async def go():
        transport = httpx.ASGITransport(app=env.app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            return await asyncio.gather(*(client.post(p, headers=h, json=b) for p, h, b in pedidos))

    return asyncio.run(go())


def test_segundo_post_na_mesma_conta_em_voo_vira_409_sem_frame(env):
    """Duas chaves novas na MESMA conta: 1 frame, 1 cobrança; a segunda leva 409 `compra_em_curso`."""
    ws = bind(env, _vip)
    pedido = {"id": "vip30", "max_diamonds": 1010}
    rs = _post_concurrent(env, [
        ("/api/accounts/1/loja/comprar", hk(30), pedido),
        ("/api/accounts/1/loja/comprar", hk(31), pedido),
    ])
    assert sorted(r.status_code for r in rs) == [200, 409], [r.text for r in rs]
    assert len(ws.sent) == 1                                      # 1 frame, 1 cobrança
    assert env.conn.estado["diamonds"] == 1000                    # cobrou 10 uma vez só
    ok, rec = rs[0], rs[1]
    if ok.status_code == 409:
        ok, rec = rec, ok
    assert ok.json()["confirmed"] is True and ok.json()["spent"] == 10
    corpo = rec.json()
    assert corpo["code"] == "compra_em_curso"
    assert len(corpo["key_ref"]) == 12                            # ref sha12 da chave em voo
    assert hk(30)["X-Idempotency-Key"] not in rec.text            # nunca o valor da chave
    assert hk(31)["X-Idempotency-Key"] not in rec.text

    # Replay da chave recusada devolve o 409 gravado, sem frame novo.
    antes = len(ws.sent)
    chave_recusada = hk(30) if rs[0].status_code == 409 else hk(31)
    replay = env.client.post("/api/accounts/1/loja/comprar", headers=chave_recusada, json=pedido)
    assert replay.status_code == 409 and replay.json()["code"] == "compra_em_curso"
    assert replay.headers.get("X-Idempotent-Replay") == "true"
    assert len(ws.sent) == antes


def test_lock_liberado_depois_de_504_compra_nova_passa(env):
    """Depois de um 504 a conta não fica travada: chave nova executa e manda o frame dela."""
    ws = bind(env, lambda conn: None)                             # estado nunca muda → 504
    pedido = {"id": "vip30", "max_diamonds": 1010}
    a = env.client.post("/api/accounts/1/loja/comprar", headers=hk(32), json=pedido)
    assert a.status_code == 504, a.text
    ws.efeito = _vip
    b = env.client.post("/api/accounts/1/loja/comprar", headers=hk(33), json=pedido)
    assert b.status_code == 200, b.text
    assert b.json()["confirmed"] is True and b.json()["spent"] == 10
    assert len(ws.sent) == 2                                      # um frame por compra


def test_lock_liberado_depois_de_502_compra_nova_passa(env):
    """Depois de um 502 (cobrança divergente) também libera: a próxima chave executa."""
    env.conn.estado["diamonds"] = 6000
    ws = bind(env, lambda conn: _cobra(conn, 1500))               # diverge do preço declarado
    pedido = {"id": "vip30", "max_diamonds": 1010}
    a = env.client.post("/api/accounts/1/loja/comprar", headers=hk(34), json=pedido)
    assert a.status_code == 502, a.text
    ws.efeito = _vip
    b = env.client.post("/api/accounts/1/loja/comprar", headers=hk(35), json=pedido)
    assert b.status_code == 200, b.text
    assert b.json()["confirmed"] is True and b.json()["spent"] == 10
    assert len(ws.sent) == 2


def test_lock_liberado_quando_o_envio_estoura(env):
    """Exceção depois da reserva (WS caiu) vira 500 gravado e a conta é liberada."""
    def boom(conn):
        raise RuntimeError("ws caiu")

    ws = bind(env, boom)
    pedido = {"id": "vip30", "max_diamonds": 1010}
    a = env.client.post("/api/accounts/1/loja/comprar", headers=hk(36), json=pedido)
    assert a.status_code == 500 and a.json()["code"] == "internal_error"
    ws.efeito = _vip
    b = env.client.post("/api/accounts/1/loja/comprar", headers=hk(37), json=pedido)
    assert b.status_code == 200, b.text
    assert b.json()["confirmed"] is True
    assert len(ws.sent) == 2


def test_erro_pos_reserva_nao_loga_a_chave_crua(env, caplog):
    """O caminho 500 loga o ref sha12 da chave, nunca o valor (contrato do `key_ref`)."""
    def boom(conn):
        raise RuntimeError("ws caiu")

    bind(env, boom)
    chave = hk(44)["X-Idempotency-Key"]
    with caplog.at_level("ERROR", logger="idempotency"):
        r = env.client.post("/api/accounts/1/loja/comprar", headers=hk(44),
                            json={"id": "vip30", "max_diamonds": 1010})
    assert r.status_code == 500 and r.json()["code"] == "internal_error"
    assert chave not in caplog.text
    assert hashlib.sha256(chave.encode()).hexdigest()[:12] in caplog.text


def test_lock_e_por_conta_duas_contas_correm_juntas(env):
    """O lock é por conta: compras simultâneas em contas diferentes passam as duas."""
    acc2 = env.mgr.add({"nick": "Misty", "token": "tok_" + "x" * 30, "device_id": "dev-87654321"})
    conn2 = env.mgr.get(acc2)
    conn2.state = State.ONLINE
    conn2.estado.update({"level": 50, "diamonds": 1010, "huntSlug": "shellder",
                         "loja": {"vipAte": 0, "atrasados": None}})
    conn2.loja_produtos = [{"id": "vip30", "nome": "30 Dias de VIP", "preco": 10}]
    ws1 = bind(env, _vip)
    ws2 = PushWS(conn2, _vip)
    conn2.hunt._ws = ws2

    pedido = {"id": "vip30", "max_diamonds": 1010}
    rs = _post_concurrent(env, [
        ("/api/accounts/1/loja/comprar", hk(38), pedido),
        (f"/api/accounts/{acc2}/loja/comprar", hk(39), pedido),
    ])
    assert [r.status_code for r in rs] == [200, 200], [r.text for r in rs]
    assert len(ws1.sent) == 1 and len(ws2.sent) == 1
    assert env.conn.estado["diamonds"] == 1000 and conn2.estado["diamonds"] == 1000


def test_saldo_que_so_aparece_em_eu_depois_do_produto_certifica(env):
    """Pin do fallback `eu.diamonds` no poll: saldo no topo some, mas `eu` mede e certifica."""
    def efeito(conn):
        d = conn.estado.pop("diamonds", None)
        conn.estado.setdefault("eu", {})["diamonds"] = d - 10
        conn.estado.setdefault("loja", {})["vipAte"] = int(time.time() * 1000) + 30 * 86400_000

    ws = bind(env, efeito)
    r = env.client.post("/api/accounts/1/loja/comprar", headers=hk(40),
                        json={"id": "vip30", "max_diamonds": 1010})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["confirmed"] is True and body["spent"] == 10
    assert body["diamonds_after"] == 1000                        # medido em `eu`, não 504
    assert len(ws.sent) == 1
