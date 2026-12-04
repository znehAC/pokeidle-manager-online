"""Captura passiva dos frames de lives (bônus/recusa Twitch e Kick).

Fatia A: mede o shape real de `twitchBonus`/`kickBonus`/`twitchRecusa`/`kickRecusa`,
que o `_recv_loop` hoje descarta. O bônus só se atualiza no próximo welcome, então
qualquer handler antes de observar o frame real é aposta; aqui o frame é só escrito.

Hook permanente, **default OFF**: só grava com `POKEIDLE_LIVES_DUMP=1`.

Regras:
- uma linha NDJSON por frame: `{"ts": ms, "account": acct, "type": t, "payload": frame}`;
- sem mutação de estado e sem re-emit: a sessão segue como se o hook não existisse;
- teto de 5 MB com uma geração de rotação (`lives_frames.ndjson.1`), append e
  abre/fecha por escrita (não segura fd);
- best-effort: falha é engolida e logada uma vez; nunca derruba a conexão;
- nada de token/cookie/env no log: o payload vai inteiro só para o arquivo.
"""
from __future__ import annotations

import json
import logging
import os
import time

from store import data_dir

log = logging.getLogger("lives_capture")

ENV = "POKEIDLE_LIVES_DUMP"
FILE_NAME = "lives_frames.ndjson"
MAX_BYTES = 5 * 1024 * 1024
BONUS = frozenset({"twitchBonus", "kickBonus"})
RECUSA = frozenset({"twitchRecusa", "kickRecusa"})
TYPES = BONUS | RECUSA

_anunciado = False
_falha_logada = False


def enabled() -> bool:
    return os.getenv(ENV) == "1"


def default_path() -> str:
    return os.path.join(data_dir(), FILE_NAME)


def _anunciar(path: str) -> None:
    global _anunciado
    if not _anunciado:
        _anunciado = True
        log.info("captura de lives ligada -> %s", path)


def _falhou() -> None:
    global _falha_logada
    if _falha_logada:
        log.debug("captura de lives: nova falha (a primeira já foi logada)")
        return
    _falha_logada = True
    log.exception("captura de lives: falha ao gravar (conta segue; próximas em debug)")


def record(account: str, frame, *, path: str | None = None,
           now: float | None = None, max_bytes: int | None = None) -> bool:
    """Anexa o frame ao NDJSON. True = gravou; qualquer falha devolve False.

    Nunca levanta: erro de disco/JSON/tipo é engolido (logado uma vez).
    """
    if not enabled():
        return False
    try:
        if not isinstance(frame, dict):
            return False
        frame_type = frame.get("t") or frame.get("k")
        if frame_type not in TYPES:
            return False
        alvo = path or default_path()
        ts = int((time.time() if now is None else now) * 1000)
        linha = json.dumps({"ts": ts, "account": account, "type": frame_type,
                            "payload": frame}, ensure_ascii=False) + "\n"
        dados = linha.encode("utf-8")
        limite = MAX_BYTES if max_bytes is None else max_bytes
        pai = os.path.dirname(alvo)
        if pai:
            os.makedirs(pai, exist_ok=True)
        try:
            tamanho = os.path.getsize(alvo)
        except OSError:
            tamanho = 0
        if tamanho and tamanho + len(dados) > limite:
            os.replace(alvo, alvo + ".1")      # uma geração só
        fd = os.open(alvo, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
        try:
            os.write(fd, dados)                # linha completa, O_APPEND
        finally:
            os.close(fd)
        _anunciar(alvo)
        return True
    except Exception:                          # noqa: BLE001 - captura nunca derruba a conta
        _falhou()
        return False
