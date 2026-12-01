"""F7a: captura diária do catálogo do jogo (`catalogo.db`).

Casos que mordem: (i) produto novo do welcome chega à linha do dia; (ii) a
segunda welcome do mesmo dia não cria linha nova nem sobrescreve a primeira;
(iii) welcome sem `avisos`/`hunts` e `/diamantes/precos` fora gravam NULL sem
exceção; (iv) captura explodindo não derruba a sessão (o agendador engole).
"""
import asyncio
import json
import sqlite3

import catalogo
import connection

DIA = 1796151168.0   # 01/12/2026 15:52 (local) — dia fixo, sem depender do relógio


def _welcome(produto_id="novo-produto", avisos=None, hunts=None, loja=None):
    w = {
        "t": "welcome",
        "estado": {"level": 64, "loja": loja if loja is not None else
                   {"alvoAtrasados": 3093, "vipAte": 0, "boosts": {}}},
        "lojaProdutos": [{"id": produto_id, "nome": "Produto Novo", "preco": 10, "grupo": "pacotes"}],
        "hunts": hunts if hunts is not None else [],
    }
    if avisos is not None:
        w["avisos"] = avisos
    return w


def _row(db, dia):
    with sqlite3.connect(db) as c:
        c.row_factory = sqlite3.Row
        return c.execute("SELECT * FROM captura WHERE dia = ?", (dia,)).fetchone()


def _no_precos():
    async def fetch():
        return None
    return fetch


def test_produto_novo_do_welcome_entra_na_linha_do_dia(tmp_path):
    db = str(tmp_path / "catalogo.db")
    welcome = _welcome("produto-novo-1", avisos=["patch note: ×500"],
                       hunts=[{"slug": "parasect", "nivel": 63}])
    assert asyncio.run(catalogo.capture_daily("ACC1", welcome, db_path=db,
                                              now=DIA, fetch_precos=_no_precos())) is True
    row = _row(db, "2026-12-01")
    assert row is not None
    assert [p["id"] for p in json.loads(row["produtos"])] == ["produto-novo-1"]
    assert json.loads(row["avisos"]) == ["patch note: ×500"]
    assert json.loads(row["hunts"]) == [{"slug": "parasect", "nivel": 63}]
    assert json.loads(row["loja"])["alvoAtrasados"] == 3093
    assert row["account"] == "ACC1"
    assert row["captured_at"] == int(DIA * 1000)
    assert len(row["welcome_sha256"]) == 64


def test_segunda_welcome_do_mesmo_dia_nao_cria_linha_nova(tmp_path):
    db = str(tmp_path / "catalogo.db")
    primeiro = _welcome("produto-1")
    segundo = _welcome("produto-2")
    assert asyncio.run(catalogo.capture_daily("ACC1", primeiro, db_path=db,
                                              now=DIA, fetch_precos=_no_precos())) is True
    assert asyncio.run(catalogo.capture_daily("ACC2", segundo, db_path=db,
                                              now=DIA + 60, fetch_precos=_no_precos())) is False
    with sqlite3.connect(db) as c:
        assert c.execute("SELECT COUNT(*) FROM captura").fetchone()[0] == 1
    row = _row(db, "2026-12-01")
    assert row["account"] == "ACC1"                              # a primeira do dia
    assert [p["id"] for p in json.loads(row["produtos"])] == ["produto-1"]


def test_welcome_sem_avisos_e_precos_fora_grava_null(tmp_path):
    db = str(tmp_path / "catalogo.db")
    welcome = _welcome()
    welcome.pop("hunts")                     # bloco ausente de vez
    assert asyncio.run(catalogo.capture_daily("ACC1", welcome, db_path=db,
                                              now=DIA, fetch_precos=_no_precos())) is True
    row = _row(db, "2026-12-01")
    assert row["avisos"] is None
    assert row["hunts"] is None
    assert row["diamantes_precos"] is None
    assert row["produtos"] is not None


def test_captura_explodindo_nao_derruba_a_sessao(monkeypatch):
    async def boom(*a, **k):
        raise RuntimeError("captura explodiu")

    monkeypatch.setattr(connection.catalogo, "capture_daily", boom)

    async def run():
        task = connection._schedule_capture("ACC1", _welcome())
        assert task is not None
        assert await task is None            # engolida: não levanta

    asyncio.run(run())
