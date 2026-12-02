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


# ------------------------------------------------------------------ limites vivos do mercado
MERCADO_COMPLETO = {
    "pokemonMin": {"level": 50, "nota": 5.5},
    "taxaDiaria": 100000,
    "diasMin": 1,
    "diasMax": 30,
    "precoMinGold": 10,
    "precoMinOrb": 1,
    "maxAnunciosPokemon": 6,
}


def test_parse_mercado_captura_os_limites():
    got = catalogo.parse_mercado({"mercado": MERCADO_COMPLETO, "economia": {"maxAnuncios": 40}})
    assert got == {
        "mercado_pk_min_level": 50,
        "mercado_pk_min_nota": 5.5,
        "mercado_taxa_diaria": 100000,
        "mercado_dias_min": 1,
        "mercado_dias_max": 30,
        "mercado_preco_min_gold": 10,
        "mercado_preco_min_orb": 1,
        "mercado_max_anuncios_pk": 6,
        "mercado_max_anuncios": 40,
    }


def test_parse_mercado_sem_chave_e_campo_ausente_dao_null():
    vazio = catalogo.parse_mercado({})
    assert set(vazio) == {nome for nome, _tipo in catalogo._MERCADO_COLUNAS}
    assert all(v is None for v in vazio.values())          # ausente = NULL, não zero

    parcial = catalogo.parse_mercado({"mercado": {"diasMin": 0, "diasMax": 0}, "economia": {}})
    assert parcial["mercado_dias_min"] == 0                # zero publicado pelo jogo continua 0
    assert parcial["mercado_dias_max"] == 0
    assert parcial["mercado_taxa_diaria"] is None
    assert parcial["mercado_max_anuncios"] is None
    assert catalogo.parse_mercado({"mercado": {"diasMin": "1"}})["mercado_dias_min"] is None


def test_captura_grava_os_limites_do_mercado(tmp_path):
    db = str(tmp_path / "catalogo.db")
    welcome = _welcome()
    welcome["mercado"] = MERCADO_COMPLETO
    welcome["economia"] = {"maxAnuncios": 40}
    assert asyncio.run(catalogo.capture_daily("ACC1", welcome, db_path=db,
                                              now=DIA, fetch_precos=_no_precos())) is True
    row = _row(db, "2026-12-01")
    assert row["mercado_pk_min_level"] == 50
    assert row["mercado_pk_min_nota"] == 5.5
    assert row["mercado_taxa_diaria"] == 100000
    assert row["mercado_dias_min"] == 1 and row["mercado_dias_max"] == 30
    assert row["mercado_preco_min_gold"] == 10 and row["mercado_preco_min_orb"] == 1
    assert row["mercado_max_anuncios_pk"] == 6
    assert row["mercado_max_anuncios"] == 40


def test_welcome_sem_mercado_grava_null_nao_zero(tmp_path):
    db = str(tmp_path / "catalogo.db")
    assert asyncio.run(catalogo.capture_daily("ACC1", _welcome(), db_path=db,
                                              now=DIA, fetch_precos=_no_precos())) is True
    row = _row(db, "2026-12-01")
    for nome, _tipo in catalogo._MERCADO_COLUNAS:
        assert row[nome] is None


def test_banco_antigo_ganha_as_colunas_de_mercado(tmp_path):
    db = str(tmp_path / "catalogo.db")
    with sqlite3.connect(db) as c:                          # schema de antes da fatia
        c.executescript("""
            CREATE TABLE captura (
                dia TEXT PRIMARY KEY, account TEXT, captured_at INTEGER, welcome_sha256 TEXT,
                produtos TEXT, avisos TEXT, loja TEXT, hunts TEXT, diamantes_precos TEXT);
            INSERT INTO captura(dia, account) VALUES ('2026-11-30', 'ACC0');
        """)
    welcome = _welcome()
    welcome["mercado"] = MERCADO_COMPLETO
    assert asyncio.run(catalogo.capture_daily("ACC1", welcome, db_path=db,
                                              now=DIA, fetch_precos=_no_precos())) is True
    row = _row(db, "2026-12-01")
    assert row["mercado_dias_max"] == 30
    assert _row(db, "2026-11-30")["account"] == "ACC0"      # a linha antiga segue legível

