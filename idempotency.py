"""Idempotência das rotas de escrita do painel: `X-Idempotency-Key` + tabela `commands`.

Cada rota coberta reserva (account_id, chave) ANTES de executar e grava o desfecho terminal
DEPOIS do efeito, em duas transações curtas: o `_lock` do Store nunca fica preso durante a
espera do jogo. Replay devolve a resposta gravada sem rodar o corpo do handler — nenhum frame
vai ao jogo, nenhuma linha nova entra no banco.

Regras (P2):
- chave opaca de 8 a 200 caracteres; fora disso → 400 `invalid_idempotency_key`.
- escopo = (conta, chave): a mesma chave em contas diferentes é legítima.
- mesma chave com outro payload → 409 `idempotency_key_reused`, sem executar.
- execução em andamento → 409 `command_in_flight`.
- execução interrompida (crash entre efeito e gravação) fica `inflight`: depois de
  `INFLIGHT_TTL_S` a mesma chave recebe 409 `command_outcome_unknown` e o efeito NUNCA é
  reenviado — quem chama verifica o estado e usa uma chave nova.
"""
from __future__ import annotations

import hashlib
import json
import logging
import time
from collections.abc import Awaitable, Callable
from typing import Any

from fastapi.encoders import jsonable_encoder
from fastapi.responses import JSONResponse, Response

log = logging.getLogger("idempotency")

HEADER = "X-Idempotency-Key"
REPLAY_HEADER = "X-Idempotent-Replay"
KEY_MIN_CHARS, KEY_MAX_CHARS = 8, 200
INFLIGHT_TTL_S = 120.0


def account_from_query(account: str | None) -> int:
    """"acc3" -> 3. None/vazio/estranho -> 0 (a rota vale para todas as contas: escopo próprio)."""
    digits = "".join(ch for ch in (account or "") if ch.isdigit())
    return int(digits) if digits else 0


def canonical_body(body: bytes) -> bytes:
    """Corpo em forma canônica para o hash: JSON válido vira `json.dumps(sort_keys, separators)`
    em UTF-8 (ordem de chave e espaçamento não mudam o hash); corpo que não parseia fica em
    BYTES CRUS — dois inválidos diferentes nunca colidem (sem `errors="replace"`)."""
    try:
        return json.dumps(json.loads(body), sort_keys=True, separators=(",", ":"),
                          ensure_ascii=False).encode()
    except ValueError:  # JSONDecodeError / UnicodeDecodeError: não é JSON, hasheia os bytes
        return body


def payload_hash(request, body: bytes, account_id: int) -> str:
    """sha256 de "MÉTODO caminho?query_ordenada <corpo canônico> <conta>" em UTF-8.

    Fórmula exata (o Porteiro repete do outro lado):
        query   = "&".join(f"{k}={v}" for k, v in sorted(query_params.multi_items()))
        payload = json.dumps(json.loads(body), sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()
                  (ou `body` cru quando o corpo não é JSON)
        sha256(f"{method} {path}?{query} ".encode() + payload + f" {account_id}".encode())
    """
    payload = canonical_body(body)
    query = "&".join(f"{k}={v}" for k, v in sorted(request.query_params.multi_items()))
    head = f"{request.method} {request.url.path}?{query} ".encode()
    return hashlib.sha256(head + payload + f" {account_id}".encode()).hexdigest()


def _error(status: int, code: str, detail: str) -> JSONResponse:
    return JSONResponse({"error": detail, "code": code}, status_code=status)


def _normalize(result: Any) -> tuple[int, str, str]:
    """(status, media_type, corpo) do que o handler devolveu, para gravar como desfecho."""
    if isinstance(result, Response):
        return int(result.status_code), result.media_type or "application/json", result.body.decode("utf-8", "replace")
    return 200, "application/json", json.dumps(jsonable_encoder(result), ensure_ascii=False)


def _replay(row: dict) -> Response:
    return Response(content=row.get("response_json") or "",
                    status_code=int(row.get("response_status") or 200),
                    media_type=row.get("response_media_type") or "application/json",
                    headers={REPLAY_HEADER: "true"})


async def execute(request, store, account_id: int, run: Callable[[], Awaitable[Any]], *,
                  required: bool = True) -> Any:
    """Executa `run()` uma vez por (conta, chave) e grava o desfecho.

    `required=True`: sem header → 400 `missing_idempotency_key` (rotas de dinheiro/irreversível).
    `required=False`: sem header → comportamento de hoje, sem reserva (rotas de jogo opcionais).
    Sem Store (app sem banco) rota obrigatória NÃO executa (fail-closed, 503): sem reserva não há
    como impedir efeito duplicado; rota opcional segue como antes.
    """
    if store is None:
        if required:
            return _error(503, "idempotency_unavailable",
                          "Idempotência indisponível: aplicação sem banco não executa esta rota.")
        return await run()
    raw = request.headers.get(HEADER)
    if raw is None:
        if required:
            return _error(400, "missing_idempotency_key",
                          f"O header {HEADER} é obrigatório nesta rota.")
        return await run()
    key = raw.strip()
    if not (KEY_MIN_CHARS <= len(key) <= KEY_MAX_CHARS):
        return _error(400, "invalid_idempotency_key",
                      f"{HEADER} precisa ter entre {KEY_MIN_CHARS} e {KEY_MAX_CHARS} caracteres.")
    body = await request.body()
    outcome, row = store.claim_command(account_id, key, payload_hash(request, body, account_id),
                                       request.method, request.url.path)
    if outcome == "mismatch":
        return _error(409, "idempotency_key_reused",
                      "Essa chave já foi usada com outro pedido; use uma chave nova.")
    if outcome == "inflight":
        try:
            age = time.time() - float(row["updated_at"])
        except (TypeError, ValueError):
            age = INFLIGHT_TTL_S
        if age >= INFLIGHT_TTL_S:
            return _error(409, "command_outcome_unknown",
                          "A execução anterior não terminou; o efeito não é reenviado. "
                          "Confira o estado e use uma chave nova.")
        return _error(409, "command_in_flight", "Este comando já está sendo executado.")
    if outcome == "done":
        return _replay(row)
    try:
        result = await run()
    except Exception:
        log.exception("comando (conta %s, chave %s) falhou depois da reserva", account_id, key)
        result = _error(500, "internal_error", "Erro interno ao executar o comando.")
    status, media, text = _normalize(result)
    store.finish_command(account_id, key, status, text, media)
    return result
