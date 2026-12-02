"""Fatia A: captura passiva dos frames de lives (default OFF).

Casos que mordem: (i) env OFF não escreve nada; (ii) env ON grava uma linha NDJSON
válida por frame, com os 4 tipos, inclusive pelo gancho do `_recv_loop`; (iii) tipo
desconhecido é ignorado; (iv) payload não serializável não levanta; (v) acima do
teto o arquivo rotaciona para `.1` (uma geração só).
"""
import asyncio
import json
import os

import pytest

import lives_capture
from config import AccountConfig, Settings
from connection import AccountConnection

ACC = AccountConfig(index=1, nick="Ash", token="tok_" + "a" * 20,
                    device_id="dev-12345678", proxy=None)
SET = Settings("wss://x.example", frozenset({4001}), [])


class FakeWS:
    def __init__(self, frames):
        self._frames = frames

    def __aiter__(self):
        async def gen():
            for f in self._frames:
                yield json.dumps(f)
        return gen()


def _linhas(path):
    with open(path, encoding="utf-8") as fh:
        return [json.loads(l) for l in fh.read().splitlines() if l.strip()]


@pytest.fixture
def dump(tmp_path, monkeypatch):
    path = str(tmp_path / "lives_frames.ndjson")
    monkeypatch.setenv(lives_capture.ENV, "1")
    monkeypatch.setattr(lives_capture, "default_path", lambda: path)
    return path


def test_env_off_nao_escreve_nada(tmp_path, monkeypatch):
    monkeypatch.delenv(lives_capture.ENV, raising=False)
    path = str(tmp_path / "lives_frames.ndjson")
    assert lives_capture.record("ACC1:Ash", {"t": "twitchBonus"}) is False
    assert not os.path.exists(path)


def test_hook_do_recv_loop_grava_uma_linha_por_frame(dump):
    frames = [
        {"t": "twitchBonus", "bonus": {"xp": 3, "captura": 2, "shiny": 1}, "ate": 1796200000000},
        {"t": "kickBonus", "bonus": {"xp": 0, "captura": 0, "shiny": 0}, "ate": 0},
        {"t": "twitchRecusa", "motivo": "limite"},
        {"t": "kickRecusa", "motivo": "sem-vinculo"},
        {"t": "hunt.mob", "slug": "parasect"},          # não é de lives: ignorado
        {"t": "chat.linha", "texto": "oi"},              # idem
    ]
    conn = AccountConnection(ACC, SET)
    asyncio.run(conn._recv_loop(FakeWS(frames)))

    linhas = _linhas(dump)
    assert [l["type"] for l in linhas] == ["twitchBonus", "kickBonus", "twitchRecusa", "kickRecusa"]
    assert [l["payload"]["t"] for l in linhas] == ["twitchBonus", "kickBonus", "twitchRecusa", "kickRecusa"]
    for linha in linhas:
        assert isinstance(linha["ts"], int) and linha["ts"] > 0
        assert linha["account"] == "ACC1:Ash"
    # payload verbatim: o frame inteiro, sem remodelar
    assert linhas[0]["payload"]["bonus"] == {"xp": 3, "captura": 2, "shiny": 1}
    assert linhas[0]["payload"]["ate"] == 1796200000000


def test_tipo_desconhecido_e_ignorado(dump):
    assert lives_capture.record("ACC1:Ash", {"t": "hunt.mob"}) is False
    assert not os.path.exists(dump)


def test_payload_malformado_nao_levanta(dump):
    assert lives_capture.record("ACC1:Ash", {"t": "twitchBonus", "bonus": {"x": object()}}) is False
    assert not os.path.exists(dump)
    assert lives_capture.record("ACC1:Ash", "não é dict") is False      # type: ignore[arg-type]


def test_rotaciona_acima_do_teto_uma_geracao(dump):
    grande = {"t": "kickBonus", "lixo": "x" * 400, "n": 1}
    assert lives_capture.record("ACC1:Ash", grande, max_bytes=500) is True
    assert lives_capture.record("ACC1:Ash", {**grande, "n": 2}, max_bytes=500) is True
    assert os.path.exists(dump + ".1")
    antigo = _linhas(dump + ".1")
    novo = _linhas(dump)
    assert [l["payload"]["n"] for l in antigo] == [1]
    assert [l["payload"]["n"] for l in novo] == [2]

    # segunda rotação sobrescreve a geração antiga (uma geração só)
    assert lives_capture.record("ACC1:Ash", {**grande, "n": 3}, max_bytes=500) is True
    assert [l["payload"]["n"] for l in _linhas(dump + ".1")] == [2]
    assert [l["payload"]["n"] for l in _linhas(dump)] == [3]
    assert not os.path.exists(dump + ".2")
