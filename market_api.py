"""Rotas do Mercado do painel: preços, anúncios, histórico, carteira (só leitura), alertas e sniper.

Todas exigem login no painel (ou o TELEMETRY_TOKEN), como as rotas de gestão. Nada aqui saca
Gemas nem envia Coins: o painel só LÊ a carteira.
"""
from __future__ import annotations

import asyncio
import logging
import time
from typing import TYPE_CHECKING, Annotated, Literal

from fastapi import FastAPI, Query, Request
from fastapi.responses import JSONResponse, Response
from pydantic import BaseModel, Field, model_validator

from auth import Auth
import idempotency
import market_hub
import market_stats
from market import MarketError, MarketValidationError
from market_hub import HubClient, HubError
from market_service import MarketService, today_key

if TYPE_CHECKING:
    from manager import AccountManager
    from store import Store

log = logging.getLogger("market")
MAX_RULES = 40
ELEMENTS = {"", "NORMAL", "FIRE", "WATER", "GRASS", "ELECTRIC", "ICE", "FIGHTING", "POISON", "GROUND", "FLYING",
            "PSYCHIC", "BUG", "ROCK", "GHOST", "DRAGON", "DARK", "STEEL", "FAIRY"}


class RuleIn(BaseModel):
    kind: Literal["alert", "snipe"]
    enabled: bool = True
    target: Literal["item", "pokemon"] = "item"
    item_id: int | None = Field(None, ge=1, le=10_000_000)
    name: str = Field("", max_length=80)
    busca: str = Field("", max_length=40)
    elemento: str = Field("", max_length=12)
    so_shiny: bool = False
    so_p5: bool = False
    iv_min: int | None = Field(None, ge=0, le=100)
    nivel_min: int | None = Field(None, ge=1, le=1000)
    moeda: Literal["gold", "orb"] = "gold"
    max_price: int = Field(0, ge=0, le=10**12)
    below_avg_pct: float = Field(0, ge=0, le=95)
    account_id: int | None = Field(None, ge=1)                      # legado: use account_ids
    account_ids: list[Annotated[int, Field(ge=1)]] = Field(default_factory=list, max_length=8)
    qty_max: int = Field(0, ge=0, le=1_000_000)
    budget_daily: int = Field(0, ge=0, le=10**13)
    poll_s: int = Field(10, ge=5, le=600)

    @model_validator(mode="after")
    def _check(self):
        if self.target == "item" and not self.item_id:
            raise ValueError("escolha o item")
        if self.target == "pokemon" and self.below_avg_pct:
            raise ValueError("\"abaixo da média\" só existe para itens")
        if self.elemento.upper() not in ELEMENTS:
            raise ValueError("elemento inválido")
        if self.max_price <= 0 and self.below_avg_pct <= 0:
            raise ValueError("defina o preço máximo ou a porcentagem abaixo da média")
        if self.kind == "snipe":
            if not (self.account_ids or self.account_id):
                raise ValueError("escolha ao menos uma conta para comprar")
        return self

    def spec(self) -> dict:
        d = self.model_dump(exclude={"kind", "enabled"})
        d["elemento"] = d["elemento"].upper()
        d["busca"] = d["busca"].strip()
        ids = list(dict.fromkeys(self.account_ids or ([self.account_id] if self.account_id else [])))
        d["account_ids"] = ids if self.kind == "snipe" else []
        d["account_id"] = ids[0] if ids and self.kind == "snipe" else None   # compatível com regras antigas
        return d


class FavIn(BaseModel):
    item_id: int = Field(ge=1)
    on: bool = True


class SniperIn(BaseModel):
    enabled: bool


class BuyIn(BaseModel):
    listing_id: int = Field(ge=1)
    qty: int = Field(ge=1, le=1_000_000)
    price: int = Field(ge=1)          # preço unitário que o painel mostrou
    moeda: Literal["gold", "orb"]
    account_id: int = Field(ge=1)


class SellIn(BaseModel):
    account_id: int = Field(ge=1)
    pokemon_id: int | None = Field(None, ge=1)
    item_id: int | None = Field(None, ge=1)
    price: int = Field(ge=1)
    currency: Literal["orb", "gold"]
    days: int | None = Field(None, ge=1)   # obrigatório p/ pokémon (faixa validada em MarketClient.criar); None p/ item
    qty: int = Field(1, ge=1)              # pokemon exige 1 (400 qtd_invalida na rota); item aceita >= 1

    @model_validator(mode="before")
    @classmethod
    def _reject_bools(cls, data):
        if isinstance(data, dict):
            for field in ("account_id", "pokemon_id", "item_id", "price", "days", "qty"):
                if isinstance(data.get(field), bool):
                    raise ValueError(f"{field} não pode ser booleano")
        return data

    @model_validator(mode="after")
    def _check_target(self):
        has_pk = self.pokemon_id is not None
        has_item = self.item_id is not None
        if has_pk == has_item:
            raise ValueError("informe exclusivamente pokemon_id ou item_id")
        if has_pk and self.days is None:
            raise ValueError("days é obrigatório para anúncio de pokémon")
        if has_item and self.days is not None:
            raise ValueError("days deve ser omitido (None) para anúncio de item")
        return self


def register_market_routes(app: FastAPI, manager: "AccountManager", store: "Store", auth: Auth) -> MarketService:
    svc: MarketService = manager.market

    def guard(request: Request, tok: str | None):
        return auth.guard(request, tok)

    def fail(e: MarketError) -> JSONResponse:
        return JSONResponse({"error": str(e)}, status_code=409)

    def rule_view(r: dict) -> dict:
        s = r["spec"]
        return {"id": r["id"], "kind": r["kind"], "enabled": r["enabled"], "spec": s, "label": svc.describe(s),
                "spentToday": store.rule_spent(r["id"], today_key()),
                "lastFire": int(r["last_fire"] * 1000) if r["last_fire"] else None}

    # ---------------------------------------------------------------- leitura
    @app.get("/api/market/overview")
    async def overview(request: Request, tok: str | None = Query(None, alias="token"), force: bool = False):
        if (r := guard(request, tok)):
            return r
        try:
            return await svc.overview(force)
        except MarketError as e:
            return fail(e)

    _pokemon_names: list[dict] = []

    @app.get("/api/market/pokemon-names")
    async def pokemon_names(request: Request, tok: str | None = Query(None, alias="token")):
        """Espécies (nome e id, sem repetir nome, em ordem alfabética), para a busca com sugestões e o sprite."""
        if (r := guard(request, tok)):
            return r
        if not _pokemon_names:
            from game_data import POKEMON_NAMES
            first: dict[str, int] = {}
            for sid, n in sorted(POKEMON_NAMES.items()):
                if n:
                    first.setdefault(str(n), int(sid))
            _pokemon_names.extend({"name": n, "id": i} for n, i in sorted(first.items(), key=lambda kv: kv[0].lower()))
        return {"names": _pokemon_names}

    @app.get("/api/market/item")
    async def item(request: Request, itemId: int = Query(ge=1), moeda: Literal["gold", "orb"] = "gold",
                   account: int | None = None, tok: str | None = Query(None, alias="token")):
        if (r := guard(request, tok)):
            return r
        try:
            return await svc.item_listings(itemId, moeda, account)
        except MarketError as e:
            return fail(e)

    @app.get("/api/market/vitrine")
    async def vitrine(request: Request, moeda: Literal["gold", "orb"] = "gold",
                      ordem: Literal["recentes", "baratos", "caros"] = "baratos", busca: str = Query("", max_length=40),
                      elemento: str = "", pagina: int = Query(0, ge=0, le=500), soShiny: bool = False,
                      soP5: bool = False, ivMin: int | None = Query(None, ge=0, le=100),
                      nivelMin: int | None = Query(None, ge=1, le=1000), account: int | None = None,
                      tok: str | None = Query(None, alias="token")):
        if (r := guard(request, tok)):
            return r
        if elemento.upper() not in ELEMENTS:
            return JSONResponse({"error": "elemento inválido"}, status_code=422)
        try:
            return await svc.vitrine({"tipo": "pokemon", "moeda": moeda, "ordem": ordem, "busca": busca,
                                      "elemento": elemento.upper(), "pagina": pagina, "so_shiny": soShiny,
                                      "so_p5": soP5, "iv_min": ivMin if ivMin is not None else "",
                                      "nivel_min": nivelMin if nivelMin is not None else ""}, account)
        except MarketError as e:
            return fail(e)

    @app.get("/api/market/tape")
    async def tape(request: Request, mode: Literal["global", "vendas", "compras"] = "global",
                   page: int = Query(0, ge=0, le=500), tipo: Literal["", "item", "pokemon", "deposito", "saque"] = "",
                   moeda: Literal["", "gold", "orb"] = "", itemId: int | None = Query(None, ge=1),
                   busca: str = Query("", max_length=40), elemento: str = "", soShiny: bool = False,
                   soP5: bool = False, ordem: str = Query("", max_length=30), account: int | None = None,
                   tok: str | None = Query(None, alias="token")):
        """Histórico de vendas do servidor inteiro (global) ou da conta (vendas/compras)."""
        if (r := guard(request, tok)):
            return r
        if elemento.upper() not in ELEMENTS:
            return JSONResponse({"error": "elemento inválido"}, status_code=422)
        f: dict = {}
        if tipo:
            f["tipo"] = tipo
        if moeda and tipo not in ("deposito", "saque"):
            f["moeda"] = moeda
        if tipo == "item" and itemId:
            f["itemId"] = itemId
        if tipo == "pokemon":
            if busca.strip():
                f["busca"] = busca.strip()
            if elemento:
                f["elemento"] = elemento.upper()
            if soShiny:
                f["soShiny"] = 1
            if soP5:
                f["soP5"] = 1
            if ordem:
                f["ordem"] = ordem
        try:
            res = await svc.history(mode, page, f, account)
        except MarketError as e:
            return fail(e)
        for row in res["rows"]:
            if not isinstance(row, dict) or row.get("tipo") in ("pokemon", "deposito", "saque"):
                continue
            row["itemIcon"] = (svc.item_info(int(row["itemId"]))["icon"] if row.get("itemId")
                               else svc.icon_by_name(row.get("descricao")))
        return res

    @app.get("/api/market/sales")
    async def sales(request: Request, itemId: int = Query(ge=1), moeda: Literal["gold", "orb"] = "gold",
                    account: int | None = None, tok: str | None = Query(None, alias="token")):
        """Preço médio de venda por dia (vendas reais do servidor) e histórico local do menor preço."""
        if (r := guard(request, tok)):
            return r
        try:
            series = await svc.sales_series(itemId, moeda, account_id=account)
        except MarketError as e:
            return fail(e)
        since = int((time.time() - 30 * 86400) * 1000)
        return {"itemId": itemId, "moeda": moeda, "sales": series, "floor": store.price_history(itemId, since)}

    hub = HubClient()

    async def hub_overview(moeda: str, period: str) -> dict:
        days = market_stats.PERIODS[period]
        now = int(time.time() * 1000)
        prev_days = days * 2 if days * 2 <= market_hub.MAX_DAYS else 0
        res, prev = await asyncio.gather(hub.resumo(days), hub.resumo(prev_days) if prev_days else asyncio.sleep(0, None),
                                         return_exceptions=True)
        if isinstance(res, BaseException):
            raise res if isinstance(res, HubError) else HubError(str(res))
        try:
            names = await hub.names()
        except HubError:
            names = {}                          # sem o índice de nomes, só os Pokémon já vistos pelo painel têm sprite
        return market_hub.normalize(res, prev if isinstance(prev, dict) else None, moeda, period, days,
                                    market_stats.looks(store), svc.icon_by_name, now, names,
                                    market_stats.looks_by_species(store))

    @app.get("/api/market/stats")
    async def stats(request: Request, moeda: Literal["gold", "orb"] = "gold",
                    period: Literal["24h", "7d", "30d"] = "7d", tok: str | None = Query(None, alias="token")):
        """Análise do mercado. 24 h vem do coletor do painel (por hora); 7 e 30 dias vêm do pokeidleguide.io,
        que já guarda semanas de vendas, e o painel cai para os dados locais se o site estiver fora."""
        if (r := guard(request, tok)):
            return r
        days = market_stats.PERIODS[period]
        res = None
        if period != "24h":
            try:
                res = await hub_overview(moeda, period)
                since = int(time.time() * 1000) - days * 86_400_000
                res["hours"] = market_stats.hours_of_day(store, moeda, since)
                res["hoursFrom"] = market_stats.hours_from(store, since)
            except HubError as e:
                log.warning("análise: %s; usando os dados locais", e)
        if res is None:
            res = market_stats.overview(store, moeda, period)
            res["hubDown"] = period != "24h"
            for g in (*res["groups"], *res["up"], *res["down"]):
                if g["kind"] == "item":
                    g["icon"] = svc.icon_by_name(g["name"])
        return res

    @app.get("/api/market/species-sprite/{species}")
    async def species_sprite(species: int, request: Request, tok: str | None = Query(None, alias="token")):
        """Sprite de uma espécie (folha de 3 quadros), baixada uma vez do pokeidleguide.io e guardada no painel."""
        if (r := auth.read_guard(request, tok)):
            return r
        if not 1 <= species <= 99_999:
            return JSONResponse({"error": "espécie inválida"}, status_code=422)
        try:
            png = await hub.sprite(species)
        except HubError:
            return JSONResponse({"error": "sprite indisponível"}, status_code=503)
        if png is None:
            return JSONResponse({"error": "sem sprite"}, status_code=404)
        return Response(png, media_type="image/png", headers={"Cache-Control": "private, max-age=604800, immutable"})

    @app.get("/api/market/stats/detail")
    async def stats_detail(request: Request, kind: Literal["item", "pokemon"], name: str = Query(max_length=80),
                           shiny: bool = False, moeda: Literal["gold", "orb"] = "gold",
                           period: Literal["24h", "7d", "30d"] = "7d", tok: str | None = Query(None, alias="token")):
        """Preço ao longo do tempo de um item ou Pokémon (mediana e faixa do meio, por dia no site; por hora no 24 h)."""
        if (r := guard(request, tok)):
            return r
        if period != "24h" and not shiny:
            try:
                pts = market_hub.normalize_serie(await hub.serie(name, moeda, market_stats.PERIODS[period]))
                if pts:
                    return {"kind": kind, "name": name, "shiny": False, "moeda": moeda, "period": period,
                            "hourly": False, "source": "hub", "points": pts}
            except HubError as e:
                log.debug("série do site: %s", e)
        d = market_stats.detail(store, kind, name, shiny, moeda, period)
        d["source"] = "local"
        return d

    @app.get("/api/market/mine")
    async def mine(request: Request, account: int | None = None, tok: str | None = Query(None, alias="token")):
        if (r := guard(request, tok)):
            return r
        try:
            return await svc.mine(account)
        except MarketError as e:
            return fail(e)

    @app.get("/api/market/wallet")
    async def wallet(request: Request, account: int | None = None, tok: str | None = Query(None, alias="token")):
        if (r := guard(request, tok)):
            return r
        try:
            return await svc.wallet(account)
        except MarketError as e:
            return fail(e)

    @app.get("/api/market/valuation")
    async def valuation(request: Request, tok: str | None = Query(None, alias="token")):
        """Preço estimado dos itens e dos shiny (em Gemas) e US$ por Gema, para o valor do inventário."""
        if (r := guard(request, tok)):
            return r
        try:
            return await svc.valuation()
        except MarketError as e:
            return fail(e)

    @app.get("/api/market/log")
    async def mlog(request: Request, tok: str | None = Query(None, alias="token")):
        if (r := guard(request, tok)):
            return r
        return {"log": store.market_log(100)}

    # ---------------------------------------------------------------- favoritos
    @app.get("/api/market/favs")
    async def favs(request: Request, tok: str | None = Query(None, alias="token")):
        if (r := guard(request, tok)):
            return r
        return {"favs": store.market_favs()}

    @app.post("/api/market/favs")
    async def set_fav(request: Request, body: FavIn, tok: str | None = Query(None, alias="token")):
        if (r := guard(request, tok)):
            return r
        store.set_market_fav(body.item_id, body.on)
        return {"favs": store.market_favs()}

    # ---------------------------------------------------------------- regras
    @app.get("/api/market/rules")
    async def rules(request: Request, tok: str | None = Query(None, alias="token")):
        if (r := guard(request, tok)):
            return r
        return {"rules": [rule_view(x) for x in store.list_rules()],
                "sniperEnabled": store.get_setting("sniper_enabled") == "1"}

    def _check_account(body: RuleIn):
        if body.kind == "snipe" and any(manager.get(i) is None for i in (body.account_ids or [body.account_id or 0])):
            return JSONResponse({"error": "conta não encontrada (ou desligada)"}, status_code=422)
        return None

    @app.post("/api/market/rules")
    async def add_rule(request: Request, body: RuleIn, tok: str | None = Query(None, alias="token")):
        if (r := guard(request, tok)):
            return r
        if len(store.list_rules()) >= MAX_RULES:
            return JSONResponse({"error": f"limite de {MAX_RULES} regras"}, status_code=409)
        if (bad := _check_account(body)):
            return bad
        rid = store.add_rule(body.kind, body.spec(), body.enabled)
        return rule_view(store.get_rule(rid))

    @app.put("/api/market/rules/{rule_id}")
    async def edit_rule(rule_id: int, request: Request, body: RuleIn, tok: str | None = Query(None, alias="token")):
        if (r := guard(request, tok)):
            return r
        cur = store.get_rule(rule_id)
        if cur is None:
            return JSONResponse({"error": "regra não encontrada"}, status_code=404)
        if body.kind != cur["kind"]:
            return JSONResponse({"error": "não dá para trocar o tipo da regra"}, status_code=422)
        if (bad := _check_account(body)):
            return bad
        store.update_rule(rule_id, spec=body.spec(), enabled=body.enabled)
        return rule_view(store.get_rule(rule_id))

    @app.post("/api/market/rules/{rule_id}/toggle")
    async def toggle_rule(rule_id: int, request: Request, tok: str | None = Query(None, alias="token")):
        if (r := guard(request, tok)):
            return r
        cur = store.get_rule(rule_id)
        if cur is None:
            return JSONResponse({"error": "regra não encontrada"}, status_code=404)
        store.update_rule(rule_id, enabled=not cur["enabled"])
        return rule_view(store.get_rule(rule_id))

    @app.delete("/api/market/rules/{rule_id}")
    async def del_rule(rule_id: int, request: Request, tok: str | None = Query(None, alias="token")):
        if (r := guard(request, tok)):
            return r
        store.delete_rule(rule_id)
        return {"ok": True}

    # ---------------------------------------------------------------- sniper
    @app.put("/api/market/sniper")
    async def set_sniper(request: Request, body: SniperIn, tok: str | None = Query(None, alias="token")):
        """Chave geral das compras automáticas (padrão: desligada)."""
        if (r := guard(request, tok)):
            return r
        store.set_setting("sniper_enabled", "1" if body.enabled else "0")
        store.add_market_log(None, None, "sniper", "sniper LIGADO" if body.enabled else "sniper DESLIGADO")
        return {"sniperEnabled": body.enabled}

    @app.post("/api/market/buy")
    async def buy(request: Request, body: BuyIn, tok: str | None = Query(None, alias="token")):
        """Compra manual de um anúncio, pelo painel (o painel confirma com o usuário antes)."""
        if (r := guard(request, tok)):
            return r

        async def _run():
            c = svc.pick(body.account_id)
            if c is None:
                return JSONResponse({"error": "a conta escolhida está offline"}, status_code=409)
            try:
                res = await c.market.comprar(body.listing_id, body.qty, body.price, body.moeda)
            except MarketError as e:
                return fail(e)
            store.add_market_log(body.account_id, None, res["status"],
                                 f"compra manual #{body.listing_id} ×{body.qty} a {body.price} ({body.moeda}): {res['status']}")
            return res

        # Dinheiro: exige X-Idempotency-Key; o replay devolve a compra já feita sem entrar no sorteio de novo.
        return await idempotency.execute(request, store, body.account_id, _run, required=True)

    @app.post("/api/market/sell", responses={
        200: {"description": "Resultado cru de MarketClient.criar: status criado|limite|recusado|tfa_requerido|"
                             "timeout|protocol_drift|indeterminado. Recusa de negócio vem em `code` (chave crua); "
                             "nunca um 200 \"ok\"."},
        400: {"description": "X-Idempotency-Key ausente ou fora de 8–200 caracteres, ou recusa local tipada "
                             "(code qtd_invalida / preco_abaixo_min): nenhum frame é enviado."},
        409: {"description": "Conta offline, validação local (preço/moeda/dias), erro de mercado, conflito de "
                             "idempotência (idempotency_key_reused / command_in_flight) ou venda já em curso "
                             "na conta (compra_em_curso): corpo {error, code}."},
        503: {"description": "Idempotência indisponível (aplicação sem banco): a rota não executa."},
    })
    async def sell(request: Request, body: SellIn, tok: str | None = Query(None, alias="token")):
        """Cria um anúncio de Pokémon (venda). O servidor responde por evento, não request/response.

        Anúncio cobra taxa diária, então exige `X-Idempotency-Key`: o replay devolve o resultado
        gravado (inclusive recusa/timeout/tfa_requerido/protocol_drift) sem reenviar frame nem
        cobrar de novo. A chave é por conta + `pokemon_id` (o corpo entra no hash do comando): uma
        remessa com 10 Pokémon usa 10 chaves distintas; a mesma chave com outro `pokemon_id` é 409
        `idempotency_key_reused`, nunca dedupe silencioso.

        `single_flight`: no máximo uma venda em execução por conta (o frame de cada venda fica no
        ar até o evento casar); outra chave na mesma conta durante a execução recebe 409
        `compra_em_curso`, sem enviar frame. `pokemon` é instância única: `qty` != 1 é 400 local."""
        if (r := guard(request, tok)):
            return r
        if body.pokemon_id is not None and body.qty != 1:      # valida antes de reservar a chave: nada vai ao socket
            return JSONResponse({"error": "o anúncio de pokémon é de 1 unidade (qty precisa ser 1)",
                                 "code": "qtd_invalida"}, status_code=400)

        async def _run():
            c = svc.pick(body.account_id)
            if c is None:
                return JSONResponse({"error": "a conta escolhida está offline"}, status_code=409)
            try:
                res = await c.market.criar(body.pokemon_id, body.price, body.currency, body.days,
                                           qtd=body.qty, item_id=body.item_id)
            except MarketValidationError as e:
                # recusa local tipada (ex.: preço abaixo do mínimo do welcome): nenhum frame saiu
                return JSONResponse({"error": str(e), "code": e.code}, status_code=400)
            except MarketError as e:
                return fail(e)
            if body.item_id is not None:
                desc_log = (f"anúncio manual: item {body.item_id} ×{body.qty} a {body.price} "
                            f"({body.currency}): {res['status']}")
            else:
                desc_log = (f"anúncio manual: pokemon {body.pokemon_id} ×{body.qty} a {body.price} "
                            f"({body.currency}, {body.days}d): {res['status']}")
            store.add_market_log(body.account_id, None, res["status"], desc_log)
            return res

        # Dinheiro (taxa diária): exige X-Idempotency-Key; recusa/timeout/tfa/drift ficam gravados
        # como desfecho terminal e liberam a reserva. `single_flight` serializa as vendas da conta
        # (sem lock, erro sem id não distingue a operação: no máximo 1 frame de mercado por vez).
        return await idempotency.execute(request, store, body.account_id, _run, required=True,
                                         single_flight=True)

    return svc
