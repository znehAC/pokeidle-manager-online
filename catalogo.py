"""Captura diária do que o jogo publica no `welcome` (F7a: catálogo cru).

O `welcome` traz `lojaProdutos`, o estado da loja da conta (`estado.loja`), o
catálogo de hunts e (quando houver) `avisos`; nada disso sobrevive à porta hoje,
e foi assim que o "XP ×500, era ×10" virou investigação paralela. Aqui os blocos
são guardados **verbatim** (JSON cru, sem remodelar), uma linha por **dia local**,
na primeira `welcome` do dia de qualquer conta. `/diamantes/precos` entra na
mesma linha.

Regras:
- best-effort: qualquer falha é engolida e logada; nunca sobe para a sessão;
- `INSERT OR IGNORE` por `dia`: a segunda conta do dia não cria linha nova;
- append-only, DB próprio: só `catalogo.db`, nunca `app.db`/outros.
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import sqlite3
import time
from collections.abc import Awaitable, Callable
from typing import Any

from store import data_dir

log = logging.getLogger("catalogo")

SITE = "https://pokeidle.io"
DB_NAME = "catalogo.db"
MAX_BLOCK_BYTES = 1_000_000      # bloco maior que isso: guarda sha256 + contagem
PRECOS_TIMEOUT_S = 15.0

_SCHEMA = """
CREATE TABLE IF NOT EXISTS captura (
    dia TEXT PRIMARY KEY,
    account TEXT,
    captured_at INTEGER,
    welcome_sha256 TEXT,
    produtos TEXT,
    avisos TEXT,
    loja TEXT,
    hunts TEXT,
    diamantes_precos TEXT,
    mercado_pk_min_level INTEGER,
    mercado_pk_min_nota REAL,
    mercado_taxa_diaria INTEGER,
    mercado_dias_min INTEGER,
    mercado_dias_max INTEGER,
    mercado_preco_min_gold INTEGER,
    mercado_preco_min_orb INTEGER,
    mercado_max_anuncios_pk INTEGER,
    mercado_max_anuncios INTEGER
);
"""

# colunas de `welcome["mercado"]` (limites vivos) e o tipo no SQLite; a migração
# abaixo as cria em bancos antigos, porque CREATE TABLE IF NOT EXISTS não altera tabela.
_MERCADO_COLUNAS = (
    ("mercado_pk_min_level", "INTEGER"),
    ("mercado_pk_min_nota", "REAL"),
    ("mercado_taxa_diaria", "INTEGER"),
    ("mercado_dias_min", "INTEGER"),
    ("mercado_dias_max", "INTEGER"),
    ("mercado_preco_min_gold", "INTEGER"),
    ("mercado_preco_min_orb", "INTEGER"),
    ("mercado_max_anuncios_pk", "INTEGER"),
    ("mercado_max_anuncios", "INTEGER"),
)

Fetch = Callable[[], Awaitable[str | None]]


def _num(value: Any) -> int | float | None:
    """Número do welcome; ausente/ inválido vira NULL (nunca zero). bool não é número."""
    if isinstance(value, bool):
        return None
    return value if isinstance(value, (int, float)) else None


def parse_mercado(welcome: dict) -> dict:
    """Limites de mercado publicados no welcome, campo a campo.

    `pokemonMin{level,nota}` e os demais vêm de `welcome["mercado"]`; `economia.maxAnuncios`
    vem de `welcome["economia"]`. Chave ausente ou valor estranho → None.
    """
    m = welcome.get("mercado") if isinstance(welcome, dict) else None
    m = m if isinstance(m, dict) else {}
    pm = m.get("pokemonMin") if isinstance(m.get("pokemonMin"), dict) else {}
    eco = welcome.get("economia") if isinstance(welcome, dict) else None
    eco = eco if isinstance(eco, dict) else {}
    return {
        "mercado_pk_min_level": _num(pm.get("level")),
        "mercado_pk_min_nota": _num(pm.get("nota")),
        "mercado_taxa_diaria": _num(m.get("taxaDiaria")),
        "mercado_dias_min": _num(m.get("diasMin")),
        "mercado_dias_max": _num(m.get("diasMax")),
        "mercado_preco_min_gold": _num(m.get("precoMinGold")),
        "mercado_preco_min_orb": _num(m.get("precoMinOrb")),
        "mercado_max_anuncios_pk": _num(m.get("maxAnunciosPokemon")),
        "mercado_max_anuncios": _num(eco.get("maxAnuncios")),
    }


def _migrar_mercado(db: sqlite3.Connection) -> None:
    """Adiciona as colunas de mercado que faltam em um catalogo.db já existente."""
    have = {row[1] for row in db.execute("PRAGMA table_info(captura)")}
    for nome, tipo in _MERCADO_COLUNAS:
        if nome not in have:
            db.execute(f"ALTER TABLE captura ADD COLUMN {nome} {tipo}")


def default_db_path() -> str:
    return os.path.join(data_dir(), DB_NAME)


def _block(value: Any) -> str | None:
    """Bloco verbatim: dict/list viram JSON; string (corpo HTTP) fica como veio.

    Acima do teto, marcador com sha256/contagem/tipo.
    """
    if value is None:
        return None
    if isinstance(value, str):               # corpo cru (ex.: /diamantes/precos)
        raw, size = value, len(value.encode("utf-8"))
    else:
        raw = json.dumps(value, ensure_ascii=False)
        size = len(raw.encode("utf-8"))
    if size <= MAX_BLOCK_BYTES:
        return raw
    log.warning("catálogo: bloco %s com %d B (> %d B): guardando sha256",
                type(value).__name__, size, MAX_BLOCK_BYTES)
    count = len(value) if isinstance(value, (list, dict)) else None
    return json.dumps({"sha256": hashlib.sha256(raw.encode("utf-8")).hexdigest(),
                       "bytes": size, "count": count, "tipo": type(value).__name__},
                      ensure_ascii=False)


def _sha256_welcome(welcome: dict) -> str:
    raw = json.dumps(welcome, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _dia(now: float) -> str:
    return time.strftime("%Y-%m-%d", time.localtime(now))


async def _fetch_precos(timeout: float = PRECOS_TIMEOUT_S) -> str | None:
    """GET /diamantes/precos pelo mesmo cliente HTTP do engine (só GET, sem token)."""
    import aiohttp

    try:
        async with (aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=timeout)) as s,
                    s.get(f"{SITE}/diamantes/precos") as r):
            if r.status != 200:
                log.warning("catálogo: /diamantes/precos respondeu %s", r.status)
                return None
            return await r.text()
    except (aiohttp.ClientError, TimeoutError, OSError) as e:   # rede/TLS: grava o resto
        log.warning("catálogo: /diamantes/precos indisponível (%s)", type(e).__name__)
        return None


async def capture_daily(account: str, welcome: dict, *, db_path: str | None = None,
                        now: float | None = None, fetch_precos: Fetch | None = None) -> bool:
    """Grava a captura do dia (uma por dia local). True = esta chamada criou a linha.

    Nunca levanta: falha de DB/HTTP/JSON é logada e a sessão segue.
    """
    try:
        agora = time.time() if now is None else now
        dia = _dia(agora)
        path = db_path or default_db_path()
        parent = os.path.dirname(path)
        if parent:
            os.makedirs(parent, exist_ok=True)
        db = sqlite3.connect(path)
        try:
            db.executescript(_SCHEMA)
            _migrar_mercado(db)
            if db.execute("SELECT 1 FROM captura WHERE dia = ?", (dia,)).fetchone():
                return False
            est = welcome.get("estado") if isinstance(welcome.get("estado"), dict) else {}
            precos = await (fetch_precos or _fetch_precos)()
            merc = parse_mercado(welcome)
            cur = db.execute(
                "INSERT OR IGNORE INTO captura(dia, account, captured_at, welcome_sha256,"
                " produtos, avisos, loja, hunts, diamantes_precos, mercado_pk_min_level,"
                " mercado_pk_min_nota, mercado_taxa_diaria, mercado_dias_min, mercado_dias_max,"
                " mercado_preco_min_gold, mercado_preco_min_orb, mercado_max_anuncios_pk,"
                " mercado_max_anuncios)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (dia, account, int(agora * 1000), _sha256_welcome(welcome),
                 _block(welcome.get("lojaProdutos", est.get("lojaProdutos"))),
                 _block(welcome.get("avisos", est.get("avisos"))),
                 _block(est.get("loja")),
                 _block(welcome.get("hunts")),
                 _block(precos),
                 merc["mercado_pk_min_level"], merc["mercado_pk_min_nota"],
                 merc["mercado_taxa_diaria"], merc["mercado_dias_min"],
                 merc["mercado_dias_max"], merc["mercado_preco_min_gold"],
                 merc["mercado_preco_min_orb"], merc["mercado_max_anuncios_pk"],
                 merc["mercado_max_anuncios"]))
            db.commit()
            if cur.rowcount == 1:
                log.info("[%s] catálogo do dia %s capturado", account, dia)
                return True
            return False
        finally:
            db.close()
    except (sqlite3.Error, OSError, ValueError, TypeError, KeyError,
            AttributeError, RuntimeError):       # captura nunca derruba a conta
        log.exception("catálogo: falha na captura do dia (conta segue)")
        return False
