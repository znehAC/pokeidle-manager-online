"""Gerenciador de conexão WebSocket por conta, sempre via proxy ISP dedicado.

Estratégia de proxy: `python-socks` (dependência do aiohttp-socks) abre um túnel
TCP (HTTP CONNECT ou SOCKS5, com autenticação) até o host do jogo; o socket já
tunelado é entregue ao `websockets` via `sock=`. Nada sai pelo IP da VPS: se o
túnel falhar, a conta NÃO conecta (sem fallback direto).

Protocolo (spec do protocolo): hello -> welcome (-> amigos, ignorado aqui).
"""
from __future__ import annotations

import asyncio
import enum
import json
import logging
import os
import re
import ssl
import time
from dataclasses import replace
from urllib.parse import urlparse

import aiohttp
from aiohttp_socks import ProxyConnector
from python_socks import ProxyError
from python_socks.async_.asyncio import Proxy  # v1: connect() devolve um socket.socket
from websockets.asyncio.client import connect
from websockets.exceptions import ConnectionClosed, InvalidStatus

import catalogo
import config
import lives_capture
from balls import BallManager
from config import AccountConfig, Settings
from hunt import HuntManager
from inventory import InventoryView
from battle_pass import PASSE_NIVEL_MIN, pode_resgatar
from maps import effective_tier, normalize_tiers
from market import MarketClient
from boss import BossManager
from pvp import PvpManager
from notify import GOLD, GREEN, RED, DailyStats, Notifier, fmt_duration, rare_icon_url
from item_labels import item_name
from session_stats import ITEM_LABELS, TRACKED, SessionItems, SessionStore, ShinyTracker
from shop import AutoRestock, ShopManager, ball_ids_resolver, potion_ids_resolver

HATCHERY_EGG_ITEMS: dict[str, int] = {
    "p2": 70091,
    "p3": 70092,
    "p4": 70093,
    "shiny": 70094,
}
HATCHERY_VALID_EGGS: frozenset[str] = frozenset(HATCHERY_EGG_ITEMS)
HATCHERY_CONFIRM_TIMEOUT_S = 6.0

TIPOS_GINASIO: tuple[str, ...] = (
    "NORMAL", "FIRE", "WATER", "GRASS", "ELECTRIC", "ICE",
    "FIGHTING", "POISON", "GROUND", "FLYING", "PSYCHIC", "BUG",
    "ROCK", "GHOST", "DRAGON", "DARK", "STEEL", "FAIRY",
)
TIPOS_GINASIO_SET: frozenset[str] = frozenset(TIPOS_GINASIO)
BICYCLE_CONFIRM_TIMEOUT_S = 6.0
GYM_CONFIRM_TIMEOUT_S = 6.0
GYM_TEAM_MAX = 5
GYM_CASA_MIN = 0
GYM_CASA_MAX = 29


def _error_refusal(msg: dict, chave: str) -> dict:
    return {
        "chave": chave,
        "params": msg.get("params"),
        "msg": msg.get("msg"),
    }


def _validate_gym_tipo(tipo: object) -> str:
    if not isinstance(tipo, str) or tipo not in TIPOS_GINASIO_SET:
        raise ValueError(f"tipo de ginásio inválido: {tipo!r}")
    return tipo


def _validate_gym_team(pokemon_ids: object, casas: object = None) -> tuple[list[int], dict[str, int] | None]:
    if not isinstance(pokemon_ids, list) or len(pokemon_ids) > GYM_TEAM_MAX:
        raise ValueError(f"pokemon_ids inválido (máx {GYM_TEAM_MAX}): {pokemon_ids!r}")
    seen: set[int] = set()
    clean_ids: list[int] = []
    for pid in pokemon_ids:
        if isinstance(pid, bool) or not isinstance(pid, int) or pid < 1 or pid in seen:
            raise ValueError(f"pokemon_ids inválido ou duplicado: {pokemon_ids!r}")
        seen.add(pid)
        clean_ids.append(pid)
    clean_casas: dict[str, int] | None = None
    if casas is not None:
        if not isinstance(casas, dict):
            raise ValueError(f"casas precisa ser objeto: {casas!r}")
        clean_casas = {}
        for k, v in casas.items():
            if not isinstance(k, str) or not k:
                raise ValueError(f"chave inválida em casas: {k!r}")
            if isinstance(v, bool) or not isinstance(v, int) or not (GYM_CASA_MIN <= v <= GYM_CASA_MAX):
                raise ValueError(f"casa inválida ({GYM_CASA_MIN}..{GYM_CASA_MAX}): {k!r}={v!r}")
            clean_casas[k] = v
    return clean_ids, clean_casas


def _hatchery_slot_entry(chocadeira: object, slot: int) -> dict | None:
    if not isinstance(chocadeira, dict):
        return None
    ovos = chocadeira.get("ovos")
    if not isinstance(ovos, list):
        return None
    for item in ovos:
        if isinstance(item, dict) and not isinstance(item.get("slot"), bool) and item.get("slot") == slot:
            return dict(item)
    return None

log = logging.getLogger("conn")


class State(enum.Enum):
    DISCONNECTED = "DISCONNECTED"
    CONNECTING = "CONNECTING"
    AUTHENTICATING = "AUTHENTICATING"
    ONLINE = "ONLINE"
    PAUSED_COOLDOWN = "PAUSED_COOLDOWN"
    BLOCKED = "BLOCKED"   # precisa de ação do usuário (token inválido, ban...): não reconecta sozinho


class AuthRejected(Exception):
    """Servidor rejeitou credenciais (401/403) ou sessão tomada por login externo."""


class AccountBlocked(Exception):
    """O jogo recusou a conta por um motivo que não some sozinho (token inválido, ban...)."""

    def __init__(self, kind: str, detail: str) -> None:
        super().__init__(detail)
        self.kind = kind
        self.detail = detail


class NetworkFull(Exception):
    """Rede/IP no limite de contas online: tentar de novo em instantes."""


# Frames {t:'erro', chave:...} do jogo que significam "esta conta/rede não entra".
# Chaves observadas no cliente web (ALERTAS_DO_SOCKET).
BLOCKING_KEYS: dict[str, tuple[str, str]] = {
    "auth.sessaoInvalida": ("invalid", "Sessão inválida ou expirada: reimporte a conta"),
    "auth.precisaLogin": ("invalid", "Sessão inválida ou expirada: reimporte a conta"),
    "auth.contaBanida": ("banned", "Conta banida pelo jogo"),
    "auth.ipBanido": ("net_banned", "Rede (IP) banida pelo jogo"),
    "auth.provedorBanido": ("net_banned", "Provedor de rede banido pelo jogo"),
    "auth.contaExcluida": ("deleted", "Conta excluída"),
    "login.precisaNick": ("needs_nick", "A conta precisa escolher um nick dentro do jogo"),
}
NETWORK_FULL_KEYS = {"login.limiteOnlineIp", "login.limiteOnlineIpLista"}
NETWORK_FULL_RETRY_S = 30


def friendly_reason(e: BaseException) -> str:
    """Motivo da queda em linguagem simples (vai para o Discord e o painel; o detalhe técnico fica só no log)."""
    if isinstance(e, ConnectionClosed):
        code = e.rcvd.code if e.rcvd else None
        if code == 1012:
            return "O jogo reiniciou o servidor."
        return "A conexão com o jogo foi interrompida."
    if isinstance(e, ProxyError):
        return "O proxy da conta não respondeu."
    if isinstance(e, (asyncio.TimeoutError, TimeoutError, ConnectionError)):
        return "O jogo demorou demais para responder."
    if isinstance(e, (OSError, aiohttp.ClientError)):
        return "Sem conexão com o jogo (rede instável ou servidor fora do ar)."
    return "Erro inesperado na conexão; reconectando."


def _bonus_ativo(ate: object) -> bool:
    """`ate>0` é bônus com epoch; `0`/negativo é ausência (nunca bônus).

    O jogo publica `{xp:0,captura:0,shiny:0}` quando não há bônus, e o tipo
    zerado quando um bônus real expira. `bool` é subclasse de `int`: fica fora.
    """
    return (isinstance(ate, (int, float)) and not isinstance(ate, bool)
            and ate > 0)


def _dump_welcome(acc_index: int, welcome: dict) -> None:
    """Dump de diagnóstico do welcome (loja/preços/multiplicadores).

    Hook permanente, **default OFF**: só grava com POKEIDLE_WELCOME_DUMP_DIR
    apontando para um diretório existente. Filtra o payload: NUNCA copia
    token/credencial nem o `estado` inteiro. Arquivo 0600, escrita atômica.
    Se o dump falhar, a conta segue (diagnóstico nunca derruba sessão).
    """
    out_dir = os.getenv("POKEIDLE_WELCOME_DUMP_DIR")
    if not out_dir:
        return
    try:
        est = welcome.get("estado") or {}
        eu = est.get("eu") or {}
        loja = est.get("loja") or {}
        interessantes = {}
        for k in sorted(welcome):
            if re.search(r"loja|boost|diamant|compra|vip|evento|xpShare|refino|mega|safari|oferenda|guild|passe", k, re.I):
                v = welcome[k]
                interessantes[k] = v if not isinstance(v, (list, dict)) or len(v) <= 200 else {"_tipo": type(v).__name__, "_len": len(v)}
        dados = {
            "acc": acc_index,
            "ts": time.time(),
            "welcome_keys": sorted(welcome.keys()),
            "estado_keys": sorted(est.keys()),
            "lojaProdutos": welcome.get("lojaProdutos", est.get("lojaProdutos")),
            "itensCompraveis": welcome.get("itensCompraveis", est.get("itensCompraveis")),
            "xpShareHeld": welcome.get("xpShareHeld", est.get("xpShareHeld")),
            "refino": welcome.get("refino", est.get("refino")),
            "mega": welcome.get("mega", est.get("mega")),
            "safariPool": welcome.get("safariPool", est.get("safariPool")),
            "tiposBoost": welcome.get("tiposBoost", est.get("tiposBoost")),
            # No welcome os campos de conta vivem no TOPO do `estado`, não em `estado.eu`.
            "evento": est.get("evento", eu.get("evento")),
            "twitch": est.get("twitch", eu.get("twitch")),
            "kick": est.get("kick", eu.get("kick")),
            "bonusXp": est.get("bonusXp"),
            "automation": est.get("automation"),
            "bicicleta": est.get("bicicleta"),
            "ginasios": est.get("ginasios"),
            "ginasiosPodio": est.get("ginasiosPodio"),
            "guild": est.get("guild"),
            "guildBonusPct": est.get("guildBonusPct"),
            "casa": est.get("casa"),
            "xpShare": est.get("xpShare"),
            "centro": est.get("centro"),
            "noCentro": est.get("noCentro"),
            "passe": est.get("passe"),
            "safari": est.get("safari"),
            "chocadeira": est.get("chocadeira"),
            "topCatch": est.get("topCatch"),
            "loja_boosts": loja.get("boosts"),
            "loja_boostsPausados": loja.get("boostsPausados"),
            "loja_chaves": sorted(loja.keys()),
            "vipAte": loja.get("vipAte"),
            "vip": loja.get("vip"),
            "diamonds": est.get("diamonds", eu.get("diamonds")),
            "gems": est.get("orbs"),
            "gold": est.get("gold"),
            "level": est.get("level"),
            "eu_chaves": sorted(eu.keys()),
            "outros_top_level": interessantes,
        }
        path = os.path.join(out_dir, f"welcome-acc{acc_index}.json")
        tmp = path + ".tmp"
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as fh:
            json.dump(dados, fh, ensure_ascii=False, indent=1)
        os.replace(tmp, path)
        log.info("[acc%d] welcome dump -> %s", acc_index, path)
    except Exception:                      # diagnóstico nunca derruba a conta
        log.exception("[acc%d] falha no dump do welcome", acc_index)


_capture_tasks: set = set()


async def _capture_em_background(account: str, welcome: dict) -> None:
    """Roda a captura do catálogo fora do caminho da sessão; erro morre aqui."""
    try:
        await catalogo.capture_daily(account, welcome)
    except Exception:                      # rede/DB/JSON: a conta segue
        log.exception("[%s] catálogo: falha na captura em background", account)


def _schedule_capture(account: str, welcome: dict):
    """Agenda a captura diária do catálogo (F7a) sem bloquear a sessão.

    Best-effort: a task roda `_capture_em_background`, que engole qualquer
    exceção, então a sessão nunca cai por causa da captura. Devolve a task
    (ou None se não houver loop) para os testes poderem aguardá-la.
    """
    try:
        task = asyncio.get_running_loop().create_task(_capture_em_background(account, welcome))
        _capture_tasks.add(task)
        task.add_done_callback(_capture_tasks.discard)
        return task
    except Exception:                      # sem loop: não agenda, sessão segue
        log.exception("[%s] catálogo: não foi possível agendar a captura", account)
        return None


def build_hello(acc: AccountConfig) -> str:
    return json.dumps({
        "t": "hello",
        "nick": acc.nick,
        "token": acc.token,
        "delta": 1,                    # função desconhecida; valor observado
        "dispositivo": acc.device_id,
    })


async def open_tunnel(acc: AccountConfig, ws_url: str):
    """Abre socket TCP até o servidor do jogo via proxy da conta (só quando há proxy)."""
    u = urlparse(ws_url)
    port = u.port or (443 if u.scheme == "wss" else 80)
    proxy = Proxy.from_url(acc.proxy.url)
    return await proxy.connect(dest_host=u.hostname, dest_port=port, timeout=20)


async def probe_exit_ip(acc_proxy) -> str:
    """IP de saída real (via proxy, ou direto se proxy=None)."""
    connector = ProxyConnector.from_url(acc_proxy.url) if acc_proxy is not None else None
    timeout = aiohttp.ClientTimeout(total=15)
    async with aiohttp.ClientSession(connector=connector, timeout=timeout) as s:
        async with s.get("https://api.ipify.org") as r:
            return (await r.text()).strip()


async def probe_account(acc: AccountConfig, ws_url: str, timeout: float = 25.0) -> dict:
    """Testa uma conta: hello -> welcome. Devolve {ok, kind, detail, nick?, level?, hunts?}.

    ATENÇÃO: conecta de verdade com o token. Se o mesmo token estiver aberto em outro
    lugar (navegador, outro bot), o jogo derruba o outro (close 4001)."""
    u = urlparse(ws_url)
    ssl_ctx = ssl.create_default_context() if u.scheme == "wss" else None
    kwargs: dict = {}
    try:
        if acc.proxy is not None:
            sock = await open_tunnel(acc, ws_url)
            kwargs = {"sock": sock, "server_hostname": u.hostname if ssl_ctx else None}
        async with connect(ws_url, ssl=ssl_ctx, max_size=None, open_timeout=20, **kwargs) as ws:
            await ws.send(build_hello(acc))

            async def _wait() -> dict:
                async for raw in ws:
                    msg = _parse(raw)
                    if msg.get("t") == "welcome":
                        est = msg.get("estado") or {}
                        return {"ok": True, "kind": "ok", "detail": "", "nick": est.get("nick"),
                                "level": est.get("level"),
                                "hunts": [h.get("slug") for h in msg.get("hunts", []) if isinstance(h, dict)]}
                    if msg.get("t") == "erro":
                        chave = msg.get("chave") or ""
                        if chave in BLOCKING_KEYS:
                            kind, detail = BLOCKING_KEYS[chave]
                            return {"ok": False, "kind": kind, "detail": detail}
                        if chave in NETWORK_FULL_KEYS:
                            return {"ok": False, "kind": "net_full",
                                    "detail": "Rede no limite de contas online: tente de novo em instantes"}
                return {"ok": False, "kind": "closed", "detail": "O servidor fechou a conexão sem welcome"}

            try:
                return await asyncio.wait_for(_wait(), timeout)
            except asyncio.TimeoutError:
                return {"ok": False, "kind": "timeout", "detail": f"welcome não recebido em {timeout:.0f}s"}
    except ConnectionClosed as e:
        code = e.rcvd.code if e.rcvd else None
        return {"ok": False, "kind": "closed", "detail": f"Conexão fechada (code {code})"}
    except InvalidStatus as e:
        return {"ok": False, "kind": "http", "detail": f"HTTP {e.response.status_code} no upgrade"}
    except (ProxyError, OSError, aiohttp.ClientError) as e:
        return {"ok": False, "kind": "network", "detail": f"Falha de proxy/rede: {type(e).__name__}"}


class AccountConnection:
    def __init__(self, account: AccountConfig, settings: Settings,
                 notifier: Notifier | None = None, daily: DailyStats | None = None):
        self.acc = account
        self.settings = settings
        self.notifier = notifier or Notifier("")
        self.daily = daily
        self._was_online = False          # já esteve ONLINE (evita alertar falha de 1ª conexão)
        self._down_since: float | None = None
        self._down_alerted = False
        self._silent_close = False                # o vigia de frames fechou a sessão (motivo próprio no aviso)
        self._online_since: float | None = None   # quando a sessão atual ficou ONLINE (None = não chegou)
        self._down_timer = None            # alerta de queda agendado (cancelado se a conta voltar logo)
        self._down_reason = ""
        self.state = State.DISCONNECTED
        self.block: dict | None = None    # {kind, detail} quando BLOCKED
        self.last_reason = ""             # último motivo de queda/pausa, para o painel
        self.on_auth_status = None        # callback(acc_id, status, detail): painel/banco
        self.on_token_renewed = None      # callback(acc_id, novo_token)
        self.on_chat = None               # callback(conn, frame): frames de chat (ChatHub)
        self.on_ficha = None              # callback(conn, frame): ficha pública de um Pokémon (chat.verPokemon)
        self.on_pvp_month = None          # callback(conn, frame): Top PVP mensal (pvpMensal)
        self.on_pvp_table = None          # callback(conn, frame): página da tabela do PVP (Top 1.000)
        self.on_online = None             # async callback(conn): a conta acabou de ficar online
        self.chat_mute_until = 0.0        # ms epoch: mute de chat aplicado pelo jogo
        self.exit_ip = "?"
        self._last_frame = time.monotonic()
        self._no_proxy = account.proxy is None
        self.estado: dict = {}   # snapshot do welcome, mutado pelo HuntManager
        # vínculo Twitch/Kick do jogo (welcome.estado.twitch/kick): flag de servidor
        # que só vem no welcome e não é persistida; cacheado verbatim p/ o account_snapshot.
        self.lives_links: dict = {"twitch": None, "kick": None}
        # Fatia B: o resultado do resgate chega no socket (`*Bonus`/`*Recusa`) e o
        # `estado.eu.*` do welcome só se atualiza na próxima conexão. O que chega
        # no socket fica aqui e é fundido no `lives_public`.
        self._reset_lives_frames()
        self.hunts: list = []
        # welcome.lojaProdutos (topo do welcome, fora do `estado`): preços dos produtos de diamante.
        self.loja_produtos: list = []
        self.mercado_cfg: dict = {}               # welcome.mercado (catálogo, preços mínimos...)
        self._rare_last: dict[int, int] | None = None   # baseline dos itens raros do servidor (ids >= 70000)
        self.pass_claim: dict | None = None        # último resgate do passe (resposta do jogo)
        self.pass_claim_seq = 0
        self.evo_result: dict | None = None        # última evolução confirmada (batalha.ev k=evolucao)
        self.evo_seq = 0
        self.hatchery_result: dict | None = None   # último ovoColocado (batalha.ev k=ovoColocado)
        self.hatchery_seq = 0
        self.hatchery_error: str | None = None     # última recusa `erro` chave=chocadeira.*
        self.hatchery_error_seq = 0
        self.bicycle_error: dict | None = None     # última recusa `erro` chave=bicicleta.*
        self.bicycle_error_seq = 0
        self.gym_error: dict | None = None         # última recusa `erro` chave=gin.*
        self.gym_error_seq = 0
        self._bicycle_waiters: list[tuple[int | None, asyncio.Future]] = []
        self._gym_waiters: dict[str, list[tuple[str | None, asyncio.Future]]] = {
            "info": [],
            "painel": [],
            "salvo": [],
            "desafio": [],
        }
        self.tipos_boost: list = []                # welcome.tiposBoost
        self.pedras_evolucao: dict = {}            # welcome.pedrasEvolucao
        self.shiny_stone: dict | None = None       # welcome.shinyStone
        self.shiny_looks: dict = {}                # welcome.shinyLooks
        self.outland_tiers: list[dict] = normalize_tiers(None)   # welcome.outlandTiers (nível de cada tier de Outland)
        self.itens_nossos: dict[int, dict] = {}   # welcome.itensNossos: itens só do servidor (nome/ícone)
        self.session_started: float | None = None  # epoch do 1º ONLINE deste processo
        self.session_items = SessionItems()
        self.shinies = ShinyTracker()
        # sessão persistida: sobrevive a reinícios do bot (início + itens coletados)
        self._session_key = f"acc{account.index}"
        self.session_store = SessionStore.shared()
        saved = self.session_store.get(self._session_key)
        if saved:
            if isinstance(saved.get("started_at"), (int, float)):
                self.session_started = float(saved["started_at"])
            for k, v in (saved.get("gained") or {}).items():
                if k in self.session_items.gained and isinstance(v, int):
                    self.session_items.gained[k] = v
        if saved:
            shiny_saved = saved.get("shinies") or {}
            for key in ("seen", "captured"):
                value = shiny_saved.get(key)
                if type(value) is int and value >= 0:
                    setattr(self.shinies, key, value)
        self.hunt = HuntManager(account.name, self.estado, self.hunts)
        if self.daily:
            self.hunt.on_kill = lambda xp, gold: self.daily.add_kill(self.acc.nick, xp, gold)
        self.balls = BallManager(account.name, self.estado, account.ball_priority)
        self.shop = ShopManager(account.name, self.estado)
        self.market = MarketClient(account.name, self.estado)
        self.pending_hunt: str | None = None      # hunt pedida no painel, aguardando a trava de combate acabar
        self.frames = 0                           # frames recebidos do jogo (aparece no log de status: mede o ritmo por conta)
        self._hunt_wake = asyncio.Event()         # acorda o laço da fila quando há hunt nova (sem ficar conferindo de 0,25 em 0,25 s)
        self.restockers: list[AutoRestock] = []
        if account.auto_potion:
            self.restockers.append(AutoRestock(
                account.name, self.estado, self.shop, kind="item",
                get_ids=potion_ids_resolver(self.estado, self.hunt.active_pokemon, lambda: self.acc.potion_id),
                threshold=account.potion_restock_threshold, qty=account.potion_restock_qty))
        if account.auto_ball_restock:
            self.restockers.append(AutoRestock(
                account.name, self.estado, self.shop, kind="ball",
                get_ids=ball_ids_resolver(self.estado, account.ball_priority, lambda: self.acc.ball_id),
                threshold=account.ball_restock_threshold, qty=account.ball_restock_qty))
        self.inventory = InventoryView(self.estado)
        self.pvp = PvpManager(account.name, self.estado, auto=account.pvp_auto)
        self.boss = BossManager(account.name, self.estado, conn=self, buy_revive=account.boss_revive)
        self.boss_catalog: list[dict] = []     # welcome.bossesCatalogo (todos os bosses)
        self.boss_playable: list[dict] = []    # welcome.bossesJogaveis (os que já têm arena)
        self._log = logging.LoggerAdapter(log, {})

    # ------------------------------------------------------------------ logs
    def _set(self, state: State, msg: str = "", reason: str = "") -> None:
        self.state = state
        # Nunca logar token/credenciais de proxy.
        proxy_label = "DIRETO (sem proxy)" if self._no_proxy else self.acc.proxy.label
        log.info("[%s] %-15s ip=%s proxy=%s %s", self.acc.name, state.value,
                 self.exit_ip, proxy_label, msg)
        self._alert_state(state, reason)

    def note_lives_links(self, welcome: dict) -> None:
        """Cacheia o vínculo Twitch/Kick do jogo, verbatim do `welcome`.

        No welcome esses campos de conta vivem no **topo** de `estado`
        (`estado.twitch` / `estado.kick`); `estado.eu.*` é fallback — mesma
        convenção do `_dump_welcome`. O vínculo é flag de servidor e não é
        persistido em lugar nenhum, então guardar aqui é o que faz o
        `account_snapshot` (e, por ele, o `mesa_state`) carregar `twitch`/`kick`
        a cada frame. `None` antes do primeiro welcome; um welcome novo
        substitui o valor anterior (não fica grudado).
        """
        est = welcome.get("estado") or {}
        eu = est.get("eu") or {}
        self.lives_links = {
            "twitch": est.get("twitch", eu.get("twitch")),
            "kick": est.get("kick", eu.get("kick")),
        }

    # ------------------------------------------------------------------ lives
    _OFICIAIS_CAMPOS = ("nome", "login", "slug", "aoVivo", "ativo")

    def _reset_lives_frames(self) -> None:
        """Zera o que chegou no socket: um welcome novo é a verdade do jogo.

        O bônus do próprio welcome (`estado.eu.<plat>.bonus`) entra como base do
        cache: assim um frame atrasado com `ate` menor não regride o que o
        welcome acabou de publicar. Só `ate>0` é semente; 0/negativo é ausência.
        """
        self.lives_bonus: dict[str, dict] = {"twitch": {}, "kick": {}}
        self.lives_bonus_canal: dict[str, dict] = {"twitch": {}, "kick": {}}
        self.lives_recusa: dict[str, dict | None] = {"twitch": None, "kick": None}
        eu = self.estado.get("eu")
        eu = eu if isinstance(eu, dict) else {}
        for plat in ("twitch", "kick"):
            vivo = eu.get(plat)
            bonus = vivo.get("bonus") if isinstance(vivo, dict) else None
            if isinstance(bonus, dict):
                self.lives_bonus[plat].update(
                    {tipo: int(ate) for tipo, ate in bonus.items()
                     if _bonus_ativo(ate)})

    @staticmethod
    def _lives_platform(frame_type: str) -> str:
        return "twitch" if str(frame_type).startswith("twitch") else "kick"

    def _on_lives_frame(self, msg: dict) -> None:
        """Handler dos 4 frames de lives (Fatia B), independente da captura (Fatia A).

        `twitchBonus`/`kickBonus` = `{tipo, canal, ate}` (tipo ∈ xp/captura/shiny);
        `twitchRecusa`/`kickRecusa` = `{motivo, canal}`. O bônus não espera o
        próximo welcome: entra no cache que o `lives_public` publica no snapshot,
        e é dele que o classificador do plano de controle tira o evento tipado.
        Frame malformado é ignorado em silêncio (o jogo muda de shape sem avisar).
        """
        t = msg.get("t") or msg.get("k")
        plat = self._lives_platform(t)
        if t in lives_capture.BONUS:
            tipo = msg.get("tipo")
            if not isinstance(tipo, str) or not tipo:
                return
            ate = msg.get("ate")
            if not _bonus_ativo(ate):
                return  # `ate<=0` é ausência: não armazena, não publica
            atual = self.lives_bonus[plat].get(tipo)
            # `ate` é epoch absoluto: frame fora de ordem não regride o bônus
            # mais novo já conhecido (inclusive o semeado pelo welcome).
            if atual is not None and int(ate) <= atual:
                return
            self.lives_bonus[plat][tipo] = int(ate)
            canal = msg.get("canal")
            if isinstance(canal, str) and canal:
                self.lives_bonus_canal[plat][tipo] = canal
            log.info("[%s] lives bonus %s.%s ate=%s canal=%s",
                     self.acc.name, plat, tipo, int(ate), canal)
            return
        motivo = msg.get("motivo")
        canal = msg.get("canal")
        if not isinstance(motivo, str) and not isinstance(canal, str):
            return
        self.lives_recusa[plat] = {
            "motivo": motivo if isinstance(motivo, str) else None,
            "canal": canal if isinstance(canal, str) else None,
        }

    def lives_public(self, platform: str) -> dict | None:
        """`eu.twitch`/`eu.kick` do jogo + o que o socket trouxe, para o snapshot.

        O estado vivo (`estado.eu.*`) tem `pct`/`minutos`/`recompensas`, que o
        campo do topo do welcome não carrega; o topo vence nos campos que ele
        trouxer (vínculo). `oficiais` sai sem `espectadores` (o placar muda a
        cada reconnect, ~10 KB por conta, e o Diário não precisa dele); `bonus`
        (sobreposto pelo frame), `bonusCanal` e `recusa` vêm do handler. Sem
        nada em lugar nenhum devolve `None` (conta ainda sem welcome).
        """
        eu = self.estado.get("eu") or {}
        vivo = eu.get(platform)
        link = self.lives_links.get(platform)
        dados: dict = {}
        if isinstance(vivo, dict):
            dados.update(vivo)
        if isinstance(link, dict):
            for k, v in link.items():
                if v is not None or k not in dados:
                    dados[k] = v
        oficiais = dados.get("oficiais")
        if isinstance(oficiais, list):
            dados["oficiais"] = [
                {k: o[k] for k in self._OFICIAIS_CAMPOS if k in o}
                for o in oficiais if isinstance(o, dict)
            ]
        bonus_jogo = dados.get("bonus")
        bonus: dict = {}
        if isinstance(bonus_jogo, dict):
            # O `bonus` do welcome também passa pelo filtro: `ate<=0` ali é
            # ausência e não pode virar "bônus em epoch 0" no snapshot.
            bonus.update({tipo: ate for tipo, ate in bonus_jogo.items()
                          if not (isinstance(ate, (int, float))
                                  and not isinstance(ate, bool) and ate <= 0)})
        bonus.update(self.lives_bonus.get(platform) or {})
        if bonus:
            dados["bonus"] = bonus
        else:
            dados.pop("bonus", None)
        canais = self.lives_bonus_canal.get(platform) or {}
        if canais:
            dados["bonusCanal"] = dict(canais)
        recusa = self.lives_recusa.get(platform)
        if recusa:
            dados["recusa"] = dict(recusa)
        return dados or None


    def _apply_welcome(self, welcome: dict) -> None:
        """Aplica o welcome na conta: estado/hunts/catálogos + vínculo Twitch/Kick.

        in-place: `self.estado`/`self.hunts` são os mesmos objetos que o
        HuntManager já referencia (passados por `self.hunt` no `__init__`).
        """
        self.estado.clear()
        self.estado.update(welcome.get("estado", {}))
        self.hunts.clear()
        self.hunts.extend(welcome.get("hunts", []))
        # Catálogo de produtos em diamante: vem no TOPO do welcome (`welcome.lojaProdutos`),
        # fora do `estado`. Se um welcome não trouxer a chave, mantém o último conhecido.
        lp = welcome.get("lojaProdutos")
        if lp is None:
            lp = (welcome.get("estado") or {}).get("lojaProdutos")
        if lp is not None:
            self.loja_produtos = [p for p in lp if isinstance(p, dict)]
        self.itens_nossos = {int(i["id"]): i for i in welcome.get("itensNossos", [])
                             if isinstance(i, dict) and "id" in i}
        self.outland_tiers = normalize_tiers(welcome.get("outlandTiers"))
        self.boss_catalog = [b for b in (welcome.get("bossesCatalogo") or []) if isinstance(b, dict)]
        self.boss_playable = [b for b in (welcome.get("bossesJogaveis") or []) if isinstance(b, dict)]
        log.info("[%s] bosses: %d no catálogo, %d com arena", self.acc.name, len(self.boss_catalog), len(self.boss_playable))
        m = welcome.get("mercado")  # catálogo da vitrine + limites (preço mínimo, espera de compra)
        self.mercado_cfg = m if isinstance(m, dict) else {}
        self.market.mercado_cfg = self.mercado_cfg      # criar() valida diasMin/diasMax do welcome
        tb = welcome.get("tiposBoost")
        if isinstance(tb, list):
            self.tipos_boost = list(tb)
        pe = welcome.get("pedrasEvolucao")
        if isinstance(pe, dict):
            self.pedras_evolucao = dict(pe)
        ss = welcome.get("shinyStone")
        if isinstance(ss, dict):
            self.shiny_stone = dict(ss)
        sl = welcome.get("shinyLooks")
        if isinstance(sl, dict):
            self.shiny_looks = dict(sl)
        self._reset_lives_frames()
        self.note_lives_links(welcome)

    def _alert_state(self, state: State, reason: str) -> None:
        """Avisa no Discord a queda (1x por queda) e a volta, com o tempo fora.
        Título = nick da conta (sem o prefixo ACCn: usado só nos logs)."""
        if state == State.ONLINE:
            self._cancel_down_timer()
            if self._down_alerted and self._down_since is not None:
                self.notifier.send(
                    self.acc.nick, "🟢 Voltou ao ar.", GREEN,
                    [("Tempo fora", fmt_duration(time.time() - self._down_since), True)])
            self._was_online, self._down_since, self._down_alerted = True, None, False
        elif state in (State.DISCONNECTED, State.PAUSED_COOLDOWN, State.BLOCKED) and self._was_online:
            if self._down_since is None:
                self._down_since = time.time()
            if self._down_alerted:
                return
            # Queda comum (o jogo reinicia o servidor e a conta volta em ~10s): só avisa se continuar fora depois de
            # DOWN_ALERT_DELAY_S. Pausa e bloqueio precisam do usuário: avisam na hora.
            if state == State.DISCONNECTED and config.down_alert_delay() > 0:
                self._down_reason = reason
                if self._down_timer is None:
                    try:
                        loop = asyncio.get_running_loop()
                    except RuntimeError:
                        loop = None
                    if loop is not None:
                        self._down_timer = loop.call_later(config.down_alert_delay(), self._send_down_alert)
                        return
            self._send_down_alert(reason)

    def _send_down_alert(self, reason: str | None = None) -> None:
        self._cancel_down_timer()
        if self._down_alerted:
            return
        self._down_alerted = True
        motivo = reason or self._down_reason or "queda de conexão"
        self.notifier.send(self.acc.nick, "🔴 Caiu.", RED, [("Motivo", motivo, False)])

    def _cancel_down_timer(self) -> None:
        if self._down_timer is not None:
            self._down_timer.cancel()
            self._down_timer = None

    # ----------------------------------------------------------- proxy utils
    async def _probe_exit_ip(self) -> str:
        """Descobre o IP de saída real (via proxy, ou direto se não configurado)."""
        return await probe_exit_ip(None if self._no_proxy else self.acc.proxy)

    async def _open_tunnel(self):
        """Abre socket TCP até o servidor do jogo via proxy. Só chamada quando há proxy."""
        return await open_tunnel(self.acc, self.settings.ws_url)

    # ----------------------------------------------------------- handshake
    def _hello(self) -> str:
        return build_hello(self.acc)

    def _check_erro(self, msg: dict) -> None:
        """Transforma frames de recusa do jogo em exceções: o bot para (ou espera) em vez de
        ficar reconectando sem adiantar. Não loga o token."""
        if msg.get("t") != "erro":
            return
        chave = msg.get("chave") or ""
        if chave in BLOCKING_KEYS:
            kind, detail = BLOCKING_KEYS[chave]
            if kind == "banned" and msg.get("motivoBan"):
                detail = f"{detail}: {msg['motivoBan']}"
            raise AccountBlocked(kind, detail)
        if chave in NETWORK_FULL_KEYS:
            raise NetworkFull(chave)
        if isinstance(chave, str) and chave.startswith("chocadeira."):
            self.hatchery_error = chave
            self.hatchery_error_seq += 1
            log.info("[%s] chocadeira recusada pelo servidor: %s", self.acc.name, chave)
        elif isinstance(chave, str) and chave.startswith("bicicleta."):
            refusal = _error_refusal(msg, chave)
            self.bicycle_error = refusal
            self.bicycle_error_seq += 1
            log.info("[%s] bicicleta recusada pelo servidor: %s", self.acc.name, chave)
            for _, fut in list(self._bicycle_waiters):
                if not fut.done():
                    fut.set_result({"confirmed": False, "refused": True, "error": dict(refusal)})
        elif isinstance(chave, str) and chave.startswith("gin."):
            refusal = _error_refusal(msg, chave)
            self.gym_error = refusal
            self.gym_error_seq += 1
            log.info("[%s] ginásio recusado pelo servidor: %s", self.acc.name, chave)
            for bucket in self._gym_waiters.values():
                for _, fut in list(bucket):
                    if not fut.done():
                        fut.set_result({"confirmed": False, "refused": True, "error": dict(refusal)})

    async def _wait_welcome(self, ws) -> dict:
        """Aguarda 'welcome' por até 15s; ignora frames de outro tipo antes dele."""
        async def _loop():
            async for raw in ws:
                msg = _parse(raw)
                self._check_erro(msg)
                if msg.get("t") == "welcome":
                    return msg
        try:
            return await asyncio.wait_for(_loop(), config.WELCOME_TIMEOUT)
        except asyncio.TimeoutError:
            raise ConnectionError(f"welcome não recebido em {config.WELCOME_TIMEOUT}s")

    # ----------------------------------------------------------- sessão
    async def _session(self) -> None:
        self._set(State.CONNECTING, "abrindo túnel" if not self._no_proxy else "conectando direto")
        self.exit_ip = await self._probe_exit_ip()

        u = urlparse(self.settings.ws_url)
        ssl_ctx = ssl.create_default_context() if u.scheme == "wss" else None
        # Sem proxy: deixa o websockets abrir a conexão TCP/TLS ele mesmo.
        # Com proxy: o túnel já chega conectado via Proxy.connect(), então
        # passamos o socket pronto com sock= e pulamos a resolução de host.
        sock = None if self._no_proxy else await self._open_tunnel()
        connect_kwargs = {}
        if sock is not None:
            connect_kwargs["sock"] = sock
            connect_kwargs["server_hostname"] = u.hostname if ssl_ctx else None
        try:
            async with connect(
                self.settings.ws_url,
                ssl=ssl_ctx,
                **connect_kwargs,
                # Heartbeat: ping a cada 30s; sem pong em 90s => ConnectionClosed.
                ping_interval=config.PING_INTERVAL,
                ping_timeout=config.PING_TIMEOUT,
                max_size=None,             # 'welcome' é um snapshot grande
                open_timeout=20,
            ) as ws:
                self._set(State.AUTHENTICATING, "hello enviado")
                await ws.send(self._hello())
                welcome = await self._wait_welcome(ws)
                self._apply_welcome(welcome)
                _dump_welcome(self.acc.index, welcome)
                _schedule_capture(self.acc.name, welcome)   # F7a: catálogo cru do dia
                if self.session_started is None:
                    self.session_started = time.time()
                    self._save_session()
                if isinstance(self.estado.get("servidorAgora"), (int, float)):
                    self.market.note_server_time(self.estado["servidorAgora"])
                self.session_items.reset(self.estado)
                self._rare_last = self._rare_counts()
                self.block = None
                self.last_reason = ""
                self._online_since = time.monotonic()
                self._set(State.ONLINE, f"welcome ok level={self.estado.get('level')}")
                if self.on_auth_status:
                    self.on_auth_status(self.acc.index, "ok", "")

                self.hunt.on_welcome()
                self.hunt.bind(ws)
                self.balls.bind(ws)
                self.shop.bind(ws)
                self.market.bind(ws)
                self.pvp.bind(ws)
                self.boss.bind(ws)
                asyncio.create_task(self.boss.request_raid())
                if self.acc.hunt_slug and self.acc.hunt_slug != self.estado.get("huntSlug"):
                    await self.hunt.select_hunt(self.acc.hunt_slug)
                if self.on_online:
                    try:
                        await self.on_online(self)
                    except Exception:           # o chat é acessório: nunca derruba a conta
                        log.exception("[%s] falha ao preparar o chat", self.acc.name)

                # Tarefas de background rodam em paralelo só enquanto a conexão
                # viver; quando a sessão acaba (com ou sem erro), são canceladas.
                background = [
                    asyncio.create_task(self._status_logger()),
                    asyncio.create_task(self._frame_watchdog(ws)),
                    asyncio.create_task(self._inventory_logger()),
                    asyncio.create_task(self._hunt_queue_loop()),
                    asyncio.create_task(self.pvp.run_forever(lambda: int(self.estado.get("level") or 0))),
                ]
                if self.acc.auto_catch:
                    background.append(asyncio.create_task(self.balls.run_forever()))
                if self.restockers:
                    background.append(asyncio.create_task(self._auto_restock_loop()))

                recv_task = asyncio.create_task(self._recv_loop(ws))
                try:
                    await recv_task
                finally:
                    self.market.unbind()
                    self.pvp.unbind()
                    self.boss.unbind()
                    for t in background:
                        t.cancel()
                    await asyncio.gather(*background, return_exceptions=True)
        except InvalidStatus as e:  # rejeição HTTP no upgrade
            code = e.response.status_code
            if code in (401, 403):
                raise AuthRejected(f"HTTP {code}") from e
            raise

    async def _recv_loop(self, ws) -> None:
        """Loop de leitura. Frames de hunt/combate/estado vão para o HuntManager;
        futuros handlers (inventário, balls, etc.) plugam aqui do mesmo jeito."""
        self._last_frame = time.monotonic()
        try:
            async for raw in ws:
                self._last_frame = time.monotonic()
                self.frames += 1
                msg = _parse(raw)
                self._check_erro(msg)
                if msg.get("t") in lives_capture.TYPES:
                    # Fatia A: só mede o shape real do bônus/recusa (default OFF).
                    lives_capture.record(self.acc.name, msg)
                    # Fatia B: o resultado do resgate vira estado (snapshot) e,
                    # no plano de controle, evento tipado no Diário.
                    self._on_lives_frame(msg)
                if msg.get("t") == "sessao.renovada" and msg.get("token"):
                    # O jogo renova o token da sessão; sem guardar o novo, o antigo vence.
                    self.acc = replace(self.acc, token=str(msg["token"]))
                    if self.on_token_renewed:
                        self.on_token_renewed(self.acc.index, self.acc.token)
                    continue
                if msg.get("t") == "passe":
                    self._on_pass(msg)
                if msg.get("t") == "ginasio":
                    self._on_ginasio(msg)
                if msg.get("t") == "batalha":
                    self._on_battle_events(msg)
                if self.on_chat and str(msg.get("t", "")).startswith("chat"):
                    self.on_chat(self, msg)
                self._track_shinies(msg)
                self.hunt.handle_frame(msg)
                self.balls.handle_frame(msg)
                self.shop.handle_frame(msg)
                self.market.handle_frame(msg)
                self.pvp.handle_frame(msg)
                self.boss.handle_frame(msg)
                if msg.get("t") == "ranking.ficha" and self.on_ficha:
                    self.on_ficha(self, msg)
                if msg.get("t") == "pvpMensal" and self.on_pvp_month:
                    self.on_pvp_month(self, msg)
                if msg.get("t") == "pvpTabela" and self.on_pvp_table:
                    self.on_pvp_table(self, msg)
                self._check_server_rares()
                before = dict(self.session_items.gained)
                self.session_items.update(self.estado)
                if self.session_items.gained != before:
                    self._on_rare_items(before)
                    self._save_session()
        except ConnectionClosed as e:
            code = e.rcvd.code if e.rcvd else None
            if code in self.settings.external_login_codes:
                # 4001 confirmado por teste real = login externo; os demais códigos
                # desse conjunto (ex. 4003 "provedor-banido") têm outra causa, não
                # documentada como "login externo" — não generalizar o motivo.
                sufixo = " (login externo)" if code == 4001 else ""
                raise AuthRejected(f"close code {code}{sufixo}") from e
            raise

    async def _frame_watchdog(self, ws) -> None:
        """Reconecta uma sessão "zumbi": o servidor do jogo continua respondendo ao ping, mas para de mandar
        frames (a conta fica ONLINE e sem farmar, sem nenhum erro). Com hunt ativa o jogo manda frames o tempo
        todo; passando FRAME_SILENCE_S sem nenhum, fecha o socket e o supervisor reconecta (novo welcome)."""
        while True:
            await asyncio.sleep(config.FRAME_CHECK_S)
            if not self.estado.get("huntSlug"):
                self._last_frame = time.monotonic()      # sem hunt não há o que esperar
                continue
            quiet = time.monotonic() - self._last_frame
            if quiet >= config.FRAME_SILENCE_S:
                log.warning("[%s] sem frames do jogo há %.0fs (sessão travada); reconectando", self.acc.name, quiet)
                self.last_reason = "O jogo parou de responder; reconectando."
                self._silent_close = True
                await ws.close(code=4000, reason="sem frames")
                return

    def _on_pass(self, msg: dict) -> None:
        r = msg.get("resgate")
        if isinstance(r, dict):
            self.pass_claim = {"degrau": r.get("degrau"), "premios": r.get("premios") or []}
            self.pass_claim_seq += 1
            log.info("[%s] passe resgatado: dia %s", self.acc.name, r.get("degrau"))

    def server_now_ms(self) -> int:
        return self.market.server_now_ms()

    def pass_status(self) -> str:
        """'ok' se dá para resgatar agora; senão o motivo ('nivel', 'ja_resgatado')."""
        if (self.estado.get("level") or 0) < PASSE_NIVEL_MIN:
            return "nivel"
        return "ok" if pode_resgatar(self.estado.get("passe"), self.server_now_ms()) else "ja_resgatado"

    async def claim_pass(self) -> None:
        if not self.can_send:
            raise RuntimeError("conta offline")
        await self.hunt._ws.send(json.dumps({"t": "passe.resgatar"}))
        log.info("[%s] passe.resgatar enviado", self.acc.name)

    def _on_battle_events(self, msg: dict) -> None:
        for ev in msg.get("ev") or []:
            if not isinstance(ev, dict):
                continue
            k = ev.get("k")
            if k == "evolucao":
                self.evo_result = dict(ev)
                self.evo_seq += 1
                log.info("[%s] evolucao confirmada: id=%s %s -> %s",
                         self.acc.name, ev.get("id"), ev.get("de"), ev.get("nome"))
            elif k == "evento":
                self.estado["evento"] = ev.get("evento") if isinstance(ev.get("evento"), dict) else None
            elif k == "ovoColocado":
                self.hatchery_result = dict(ev)
                self.hatchery_seq += 1
                log.info("[%s] chocadeira ovoColocado: slot=%s ovo=%s fim=%s",
                         self.acc.name, ev.get("slot"), ev.get("ovo"), ev.get("fim"))
            elif k == "ovoChocou":
                pk = ev.get("pokemon") if isinstance(ev.get("pokemon"), dict) else {}
                log.info("[%s] chocadeira ovoChocou: slot=%s ovo=%s pokemon=%s shiny=%s",
                         self.acc.name, ev.get("slot"), ev.get("ovo"),
                         pk.get("nome") or pk.get("speciesId"), pk.get("shiny"))
            elif k == "bicicletaEquipada":
                ev_id = ev.get("bicicletaId")
                ev_rar = ev.get("raridade")
                bike = self.estado.get("bicicleta")
                bike = dict(bike) if isinstance(bike, dict) else {}
                bike["equipada"] = ev_id
                bike["equipadaRar"] = ev_rar
                self.estado["bicicleta"] = bike
                log.info("[%s] bicicletaEquipada: bicicletaId=%s raridade=%s",
                         self.acc.name, ev_id, ev_rar)
                for expected_id, fut in list(self._bicycle_waiters):
                    if not fut.done() and not isinstance(ev_id, bool) and ev_id == expected_id:
                        fut.set_result({"confirmed": True, "refused": False, "event": dict(ev), "error": None})
            elif k in lives_capture.TYPES:
                lives_capture.record(self.acc.name, ev)
                self._on_lives_frame(ev)

    def _on_ginasio(self, msg: dict) -> None:
        """Trata frames `t == "ginasio"`.

        Não há subtipo exclusivo: `info`, `painel`, `salvo`, `desafio` e
        `recusado` podem coexistir no mesmo frame e são processados
        independentemente (nunca `if/elif`)."""
        if "info" in msg and isinstance(msg.get("info"), dict):
            info = dict(msg["info"])
            for _, fut in list(self._gym_waiters["info"]):
                if not fut.done():
                    fut.set_result({"confirmed": True, "refused": False, "data": info, "error": None})
        if "painel" in msg and isinstance(msg.get("painel"), dict):
            painel = dict(msg["painel"])
            p_tipo = painel.get("tipo")
            for expected_tipo, fut in list(self._gym_waiters["painel"]):
                if not fut.done() and expected_tipo == p_tipo:
                    fut.set_result({"confirmed": True, "refused": False, "data": painel, "error": None})
        if "salvo" in msg and isinstance(msg.get("salvo"), dict):
            salvo = dict(msg["salvo"])
            s_tipo = salvo.get("tipo")
            for expected_tipo, fut in list(self._gym_waiters["salvo"]):
                if not fut.done() and expected_tipo == s_tipo:
                    fut.set_result({"confirmed": True, "refused": False, "data": salvo, "error": None})
        if "desafio" in msg and isinstance(msg.get("desafio"), dict):
            desafio = dict(msg["desafio"])
            d_tipo = desafio.get("tipo")
            for expected_tipo, fut in list(self._gym_waiters["desafio"]):
                if not fut.done() and expected_tipo == d_tipo:
                    fut.set_result({"confirmed": True, "refused": False, "data": desafio, "error": None})
        if msg.get("recusado"):
            log.info("[%s] ginasio recusado pelo servidor", self.acc.name)
            for key in ("salvo", "desafio"):
                for _, fut in list(self._gym_waiters[key]):
                    if not fut.done():
                        fut.set_result({"confirmed": False, "refused": True, "recusado": True, "error": None})

    async def place_egg(self, slot: int, ovo: str, timeout: float = HATCHERY_CONFIRM_TIMEOUT_S) -> dict:
        """Incuba um Mystery Egg no slot indicado (`chocadeira.colocar`, custo 0).

        Aguarda `batalha.ev` (`k == "ovoColocado"`) ou patch `eu.chocadeira` refletindo
        o `slot` ocupado pelo `ovo`. Em timeout (ou recusa `chocadeira.*`), retorna
        `confirmed: False` sem falso positivo.
        """
        if not isinstance(ovo, str) or ovo not in HATCHERY_VALID_EGGS:
            raise ValueError(f"ovo inválido: {ovo!r}")
        if isinstance(slot, bool) or not isinstance(slot, int) or slot < 0:
            raise ValueError(f"slot inválido: {slot!r}")
        if not self.can_send:
            raise RuntimeError("conta offline")

        seq = self.hatchery_seq
        err_seq = self.hatchery_error_seq
        before_entry = _hatchery_slot_entry(self.estado.get("chocadeira"), slot)

        await self.hunt._ws.send(json.dumps({
            "t": "chocadeira.colocar",
            "slot": slot,
            "ovo": ovo,
        }))
        log.info("[%s] chocadeira.colocar enviado: slot=%s ovo=%s", self.acc.name, slot, ovo)

        deadline = time.monotonic() + max(0.0, float(timeout))
        while True:
            ev = self.hatchery_result if self.hatchery_seq != seq else None
            ev_match = (
                isinstance(ev, dict)
                and not isinstance(ev.get("slot"), bool)
                and ev.get("slot") == slot
                and ev.get("ovo") == ovo
            )
            cur_entry = _hatchery_slot_entry(self.estado.get("chocadeira"), slot)
            state_match = (
                cur_entry is not None
                and cur_entry.get("ovo") == ovo
                and (before_entry is None or cur_entry != before_entry)
            )
            if ev_match or state_match:
                return {
                    "ok": True,
                    "confirmed": True,
                    "slot": slot,
                    "ovo": ovo,
                    "event": ev if ev_match else None,
                    "chocadeira": self.estado.get("chocadeira"),
                }
            if self.hatchery_error_seq != err_seq:
                break
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            await asyncio.sleep(min(0.05, remaining))

        return {
            "ok": True,
            "confirmed": False,
            "slot": slot,
            "ovo": ovo,
            "event": None,
            "chocadeira": self.estado.get("chocadeira"),
        }

    async def equip_bicycle(self, bicicleta_id: int | None,
                            timeout: float = BICYCLE_CONFIRM_TIMEOUT_S) -> dict:
        """Equipa (ou desequipa com `None`) uma bicicleta (`bicicleta.equipar`, custo 0).

        Confirma em `batalha.ev` (`k == "bicicletaEquipada"` com `bicicletaId` igual)
        ou patch novo em `estado.bicicleta.equipada`. Em recusa `bicicleta.*` retorna
        `refused: True` com erro estruturado; em timeout retorna `confirmed: False`."""
        if bicicleta_id is not None:
            if isinstance(bicicleta_id, bool) or not isinstance(bicicleta_id, int) or bicicleta_id < 1:
                raise ValueError(f"bicicleta_id inválido: {bicicleta_id!r}")
        if not self.can_send:
            raise RuntimeError("conta offline")

        before_raw = self.estado.get("bicicleta")
        before_bike = dict(before_raw) if isinstance(before_raw, dict) else None
        loop = asyncio.get_running_loop()
        fut: asyncio.Future = loop.create_future()
        waiter = (bicicleta_id, fut)
        self._bicycle_waiters.append(waiter)
        try:
            await self.hunt._ws.send(json.dumps({
                "t": "bicicleta.equipar",
                "bicicletaId": bicicleta_id,
            }))
            log.info("[%s] bicicleta.equipar enviado: bicicletaId=%s", self.acc.name, bicicleta_id)

            deadline = time.monotonic() + max(0.0, float(timeout))
            while True:
                if fut.done():
                    res = fut.result()
                    return {
                        "ok": True,
                        "confirmed": bool(res.get("confirmed")),
                        "refused": bool(res.get("refused")),
                        "bicicletaId": bicicleta_id,
                        "event": res.get("event"),
                        "error": res.get("error"),
                        "bicicleta": self.estado.get("bicicleta"),
                    }
                cur_bike = self.estado.get("bicicleta")
                if (isinstance(cur_bike, dict)
                        and cur_bike != before_bike
                        and not isinstance(cur_bike.get("equipada"), bool)
                        and cur_bike.get("equipada") == bicicleta_id):
                    return {
                        "ok": True,
                        "confirmed": True,
                        "refused": False,
                        "bicicletaId": bicicleta_id,
                        "event": None,
                        "error": None,
                        "bicicleta": cur_bike,
                    }
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                try:
                    await asyncio.wait_for(asyncio.shield(fut), timeout=min(0.05, remaining))
                except asyncio.TimeoutError:
                    pass
        finally:
            try:
                self._bicycle_waiters.remove(waiter)
            except ValueError:
                pass

        return {
            "ok": True,
            "confirmed": False,
            "refused": False,
            "bicicletaId": bicicleta_id,
            "event": None,
            "error": None,
            "bicicleta": self.estado.get("bicicleta"),
        }

    async def _wait_gym(self, bucket: str, expected_tipo: str | None, frame: dict,
                        timeout: float) -> dict:
        if not self.can_send:
            raise RuntimeError("conta offline")
        err_seq = self.gym_error_seq
        loop = asyncio.get_running_loop()
        fut: asyncio.Future = loop.create_future()
        waiter = (expected_tipo, fut)
        self._gym_waiters[bucket].append(waiter)
        try:
            await self.hunt._ws.send(json.dumps(frame))
            log.info("[%s] %s enviado%s", self.acc.name, frame.get("t"),
                     f" tipo={expected_tipo}" if expected_tipo else "")
            try:
                res = await asyncio.wait_for(fut, timeout=max(0.0, float(timeout)))
            except asyncio.TimeoutError:
                return {"confirmed": False, "refused": False, "data": None, "error": None, "recusado": False}
            if res.get("refused") and not res.get("error") and self.gym_error_seq != err_seq and self.gym_error:
                res = dict(res)
                res["error"] = dict(self.gym_error)
            return res
        finally:
            try:
                self._gym_waiters[bucket].remove(waiter)
            except ValueError:
                pass

    async def gym_info(self, timeout: float = GYM_CONFIRM_TIMEOUT_S) -> dict:
        """Consulta resumo dos 18 ginásios (`ginasio.info`, leitura)."""
        res = await self._wait_gym("info", None, {"t": "ginasio.info"}, timeout)
        return {
            "ok": True,
            "confirmed": bool(res.get("confirmed")),
            "refused": bool(res.get("refused")),
            "info": res.get("data"),
            "error": res.get("error"),
        }

    async def gym_panel(self, tipo: str, timeout: float = GYM_CONFIRM_TIMEOUT_S) -> dict:
        """Consulta painel/ranking de um ginásio (`ginasio.painel`, leitura)."""
        clean_tipo = _validate_gym_tipo(tipo)
        res = await self._wait_gym(
            "painel", clean_tipo, {"t": "ginasio.painel", "tipo": clean_tipo}, timeout,
        )
        return {
            "ok": True,
            "confirmed": bool(res.get("confirmed")),
            "refused": bool(res.get("refused")),
            "tipo": clean_tipo,
            "painel": res.get("data"),
            "error": res.get("error"),
        }

    async def gym_save(self, tipo: str, pokemon_ids: list[int],
                       casas: dict[str, int] | None = None,
                       timeout: float = GYM_CONFIRM_TIMEOUT_S) -> dict:
        """Registra/atualiza (ou retira com `[]`) o time de um ginásio (`ginasio.salvar`, custo 0)."""
        clean_tipo = _validate_gym_tipo(tipo)
        clean_ids, clean_casas = _validate_gym_team(pokemon_ids, casas)
        frame: dict = {"t": "ginasio.salvar", "tipo": clean_tipo, "pokemonIds": clean_ids}
        if clean_casas is not None:
            frame["casas"] = clean_casas
        res = await self._wait_gym("salvo", clean_tipo, frame, timeout)
        return {
            "ok": True,
            "confirmed": bool(res.get("confirmed")),
            "refused": bool(res.get("refused")),
            "recusado": bool(res.get("recusado")),
            "tipo": clean_tipo,
            "salvo": res.get("data"),
            "error": res.get("error"),
        }

    async def gym_challenge(self, tipo: str, timeout: float = GYM_CONFIRM_TIMEOUT_S) -> dict:
        """Desafia o líder de um ginásio (`ginasio.desafiar`, custo 0).

        Derrota (`venci: False`) com frame `m.desafio` é resposta confirmada (`confirmed: True`)."""
        clean_tipo = _validate_gym_tipo(tipo)
        res = await self._wait_gym(
            "desafio", clean_tipo, {"t": "ginasio.desafiar", "tipo": clean_tipo}, timeout,
        )
        return {
            "ok": True,
            "confirmed": bool(res.get("confirmed")),
            "refused": bool(res.get("refused")),
            "recusado": bool(res.get("recusado")),
            "tipo": clean_tipo,
            "desafio": res.get("data"),
            "error": res.get("error"),
        }

    async def evolve_pokemon(self, pokemon_id: int, target_species_id: int) -> None:
        if not self.can_send:
            raise RuntimeError("conta offline")
        await self.hunt._ws.send(json.dumps({
            "t": "pokemon.evoluir",
            "pokemonId": int(pokemon_id),
            "alvoId": int(target_species_id),
        }))
        log.info("[%s] pokemon.evoluir enviado: pokemonId=%s alvoId=%s",
                 self.acc.name, pokemon_id, target_species_id)

    def outland_tier(self) -> dict:
        """O tier de Outland em vigor nesta conta (o escolhido, limitado pelo nível do treinador)."""
        return effective_tier(self.outland_tiers, self.estado.get("outlandTier"), self.estado.get("level"))

    def _save_session(self) -> None:
        self.session_store.save(self._session_key, self.session_started, self.session_items.gained,
                                {"seen": self.shinies.seen, "captured": self.shinies.captured})

    def _track_shinies(self, msg: dict) -> None:
        if msg.get("t") != "batalha":
            return
        for event in msg.get("ev", []):
            seen, captured = self.shinies.handle(event)
            if seen or captured:
                self._save_session()
                name = event.get("nome")
                if not name and event.get("slot") in self.shinies.encounters:
                    name = self.shinies.encounters[event["slot"]].get("name")
                label = f" **{name}**" if name else ""
                outcome = "capturou" if captured else "encontrou"
                self.notifier.send(self.acc.nick, f"✨ {outcome} um shiny{label}!", GOLD)

    # Itens raros do próprio servidor (Mystery Egg, fichas novas...): ids >= 70000 marcados como raros no
    # `welcome.itensNossos`. Os 4 acompanhados em session_stats têm tratamento próprio; o Boss Token não avisa.
    _NOT_RARE_CATEGORIES = frozenset({"stone", "heal", "revive"})

    def _rare_counts(self) -> dict[int, int]:
        skip = {i for ids in TRACKED.values() for i in ids}
        out: dict[int, int] = {}
        for raw_id, qty in (self.estado.get("items") or {}).items():
            try:
                iid, qty = int(raw_id), int(qty)
            except (TypeError, ValueError):
                continue
            if iid < 70000 or iid in skip:
                continue
            nos = self.itens_nossos.get(iid) or {}
            if nos.get("rare") is False or nos.get("category") in self._NOT_RARE_CATEGORIES:
                continue
            out[iid] = qty
        return out

    def _check_server_rares(self) -> None:
        if self._rare_last is None:
            return
        now = self._rare_counts()
        for iid, qty in now.items():
            n = qty - self._rare_last.get(iid, 0)
            if n <= 0:
                continue
            nos = self.itens_nossos.get(iid) or {}
            label = nos.get("name") or item_name(iid)
            key = f"i{iid}"
            ITEM_LABELS[key] = label
            total = self.daily.add_item(self.acc.nick, key, n) if self.daily else n
            icon = nos.get("icon")
            thumb = None
            if icon:
                thumb = "https://pokeidle.io" + (icon if str(icon).startswith("/") else f"/assets/{icon}")
            self.notifier.send(self.acc.nick, f"💎 pegou **{n}× {label}**", GOLD,
                               [("Total no dia", str(total), True)], thumbnail=thumb)
        self._rare_last = now

    def _on_rare_items(self, before: dict[str, int]) -> None:
        """Avisa no Discord cada item raro novo da sessão, exceto o Boss Token
        (o usuário pediu para não ser notificado desse, mas ele continua
        contado no relatório diário normalmente)."""
        for key, now in self.session_items.gained.items():
            n = now - before.get(key, 0)
            if n <= 0:
                continue
            total = self.daily.add_item(self.acc.nick, key, n) if self.daily else n
            if key == "boss":
                continue
            label = ITEM_LABELS.get(key, key)
            self.notifier.send(self.acc.nick, f"💎 pegou **{n}× {label}**", GOLD,
                               [("Total no dia", str(total), True)], thumbnail=rare_icon_url(key))

    async def _status_logger(self) -> None:
        """Loga periodicamente Pokémon ativo, HP, XP/h, Gold/h, progresso da
        hunt e um resumo compacto do inventário (balls/potions/pokémons)."""
        last_frames, last_t = self.frames, time.monotonic()
        while True:
            await asyncio.sleep(config.STATUS_LOG_INTERVAL)
            now = time.monotonic()
            rate = (self.frames - last_frames) / max(now - last_t, 1e-6)
            last_frames, last_t = self.frames, now
            log.info("[%s] %s | capturas=%s falhas=%s | %s | frames=%.1f/s", self.acc.name,
                     self.hunt.status_line(), self.balls.caught, self.balls.failed,
                     self.inventory.summary_line(), rate)

    async def _inventory_logger(self) -> None:
        """Relatório detalhado de inventário (todos os items, pokémons,
        pokédex), num intervalo mais espaçado que o status compacto."""
        while True:
            await asyncio.sleep(config.INVENTORY_LOG_INTERVAL)
            for line in self.inventory.full_report().splitlines():
                log.info("[%s] %s", self.acc.name, line)

    async def _auto_restock_loop(self) -> None:
        """Verifica periodicamente o estoque da Potion e da Ball equipadas e
        repõe via shop.buy (uma compra por vez, aguardando k:"compra")."""
        while True:
            await asyncio.sleep(config.POTION_CHECK_INTERVAL_S)
            for r in self.restockers:
                await r.check_and_restock()

    # ----------------------------------------------------------- comandos do painel
    @property
    def can_send(self) -> bool:
        return self.state == State.ONLINE and self.hunt._ws is not None

    async def send_frame(self, frame: dict) -> None:
        """Manda um frame qualquer ao jogo por esta conta (só online)."""
        if not self.can_send:
            raise RuntimeError("conta offline")
        await self.hunt._ws.send(json.dumps(frame, ensure_ascii=False))

    async def set_automation(self, patch: dict) -> None:
        """auto.set (confirmado em conta real): clona a automação atual inteira, troca só `patch` e envia.
        Nunca monta o frame do zero: campos que o painel não edita seguem como o jogo os mandou."""
        if not self.can_send:
            raise RuntimeError("conta offline")
        current = dict(self.estado.get("automation") or {})
        await self.hunt._ws.send(json.dumps({"t": "auto.set", **current, **patch}))
        log.info("[%s] auto.set %s enviado", self.acc.name, sorted(patch))

    def combat_lock_ms(self) -> int:
        """Quanto falta (ms) para a conta poder trocar de hunt/ir ao Center. `estado.centroLivreEm` é a hora do
        servidor em que a trava de combate acaba (docs/02); cada hit recebido a reinicia."""
        free_at = self.estado.get("centroLivreEm")
        if not isinstance(free_at, (int, float)):
            return 0
        return max(0, int(free_at) - self.market.server_now_ms())

    def reset_session(self) -> None:
        """Zera a sessão (tempo e itens coletados do card). Não mexe na conta, só nas estatísticas do painel."""
        self.session_started = time.time()
        for k in self.session_items.gained:
            self.session_items.gained[k] = 0
        self.session_items.reset(self.estado)   # novo ponto de partida para contar aumentos
        self.shinies.seen = 0
        self.shinies.captured = 0
        self.balls.caught = 0
        self.balls.failed = 0
        self._save_session()
        log.info("[%s] sessão zerada pelo painel", self.acc.name)

    def queue_hunt(self, slug: str | None) -> None:
        """Guarda a hunt desejada: troca sozinha assim que a trava de combate acabar (None cancela)."""
        self.pending_hunt = slug
        self._hunt_wake.set()
        log.info("[%s] hunt na fila: %s", self.acc.name, slug)

    async def _hunt_queue_loop(self) -> None:
        """Envia `hunt.select` da hunt na fila quando a trava de combate acaba e só dá a fila por cumprida
        quando o jogo confirma (evento `hunt`). Se o jogo ignorar (ex.: um hit chegou na hora), tenta de novo."""
        attempts = 0
        while True:
            eco = config.economy_mode()
            if not eco:
                await asyncio.sleep(0.25)    # padrão: confere de 0,25 em 0,25 s, como sempre foi
            slug = self.pending_hunt
            if not slug:
                attempts = 0
                if eco:                      # modo economia: dorme até queue_hunt avisar (60 s é só rede de segurança)
                    self._hunt_wake.clear()
                    try:
                        await asyncio.wait_for(self._hunt_wake.wait(), timeout=60)
                    except asyncio.TimeoutError:
                        pass
                continue
            s = self.hunt.session
            if s is not None and s.slug == slug:
                self.pending_hunt = None
                continue
            lock = self.combat_lock_ms()
            if lock > 0 or not self.can_send:
                # dorme até a trava acabar (um hit novo a reinicia: acordando, confere de novo)
                if eco:
                    await asyncio.sleep(max(0.25, min(lock / 1000, 2.0)) if lock > 0 else 1.0)
                continue
            try:
                await self.hunt.select_hunt(slug)
            except Exception as e:  # conexão caiu no envio: a fila continua e tenta de novo quando voltar
                log.warning("[%s] não consegui enviar a hunt da fila (%s)", self.acc.name, type(e).__name__)
                await asyncio.sleep(1)
                continue
            attempts += 1
            for _ in range(24):  # até 6s pela confirmação
                await asyncio.sleep(0.25)
                s = self.hunt.session
                if (s is not None and s.slug == slug) or self.pending_hunt != slug:
                    break
            else:
                if attempts >= 4:
                    log.warning("[%s] o jogo não aceitou a hunt %s após %d tentativas; fila cancelada",
                                self.acc.name, slug, attempts)
                    self.pending_hunt = None
                    attempts = 0
                continue
            if self.pending_hunt == slug:
                self.pending_hunt = None
            attempts = 0

    async def restock_now(self, kind: str) -> None:
        """Roda já a reposição de `kind` ("item" = poção, "ball"), sem esperar o próximo ciclo
        (usado logo após trocar poção/bola no painel). Só mexe no tipo pedido."""
        for r in self.restockers:
            if r.kind == kind:
                r._last_try.clear()
                await r.check_and_restock()

    # ----------------------------------------------------------- supervisor
    async def run_forever(self) -> None:
        """Mantém a conta conectada; aplica cooldown de 5 min em rejeição."""
        while True:
            self._online_since = None
            try:
                await self._session()
                motivo = "O jogo parou de responder; reconectando." if self._silent_close else "O jogo encerrou a conexão."
                self._silent_close = False
                self._set(State.DISCONNECTED, "sessão encerrada", motivo)
            except AccountBlocked as e:
                self.block = {"kind": e.kind, "detail": e.detail}
                self.last_reason = e.detail
                self._set(State.BLOCKED, e.detail, e.detail)
                if self.on_auth_status:
                    self.on_auth_status(self.acc.index, e.kind, e.detail)
                while True:  # só o painel (editar/reiniciar a conta) tira daqui, cancelando a task
                    await asyncio.sleep(3600)
            except NetworkFull:
                self.last_reason = "A rede atingiu o limite de contas online."
                self._set(State.DISCONNECTED, f"rede cheia; nova tentativa em {NETWORK_FULL_RETRY_S}s",
                          "A rede atingiu o limite de contas online; nova tentativa em instantes.")
                await asyncio.sleep(NETWORK_FULL_RETRY_S)
                continue
            except AuthRejected as e:
                externo = "login externo" in str(e)
                motivo = ("A conta foi aberta em outro lugar (login externo)." if externo
                          else "O jogo recusou o login da conta.")
                # Login externo: o tempo de espera é uma configuração do painel (padrão 5 min).
                wait = config.external_login_wait_s() if externo else config.COOLDOWN_SECONDS
                self.last_reason = motivo
                self._set(State.PAUSED_COOLDOWN, f"{e}; aguardando {wait}s",
                          f"{motivo} Nova tentativa em {wait / 60:g} min.")
                await asyncio.sleep(wait)
                continue
            except asyncio.CancelledError:
                raise
            except (ProxyError, OSError, aiohttp.ClientError) as e:
                self._set(State.DISCONNECTED, f"falha de proxy/rede: {e!r}", friendly_reason(e))
            except Exception as e:  # noqa: BLE001 - supervisor não pode morrer
                self._set(State.DISCONNECTED, f"erro: {e!r}", friendly_reason(e))
            await asyncio.sleep(self._reconnect_delay())

    def _reconnect_delay(self) -> float:
        """Caiu uma sessão que estava funcionando (ex.: o jogo reiniciou o servidor): tenta voltar na hora, uma vez.
        Se essa tentativa falhar (manutenção, servidor fora), nunca chegou a ficar ONLINE: espera RECONNECT_DELAY
        entre as tentativas seguintes."""
        up = self._online_since
        if up is not None and time.monotonic() - up >= config.MIN_UPTIME_FOR_FAST_RETRY_S:
            return 0.0
        return config.RECONNECT_DELAY


def _parse(raw) -> dict:
    try:
        data = json.loads(raw)
        return data if isinstance(data, dict) else {}
    except (ValueError, TypeError):
        return {}
