"""Angel One adapters for the built-in strategy engine.

The manual TradingService uses AngelOneGateway/OrderTicket. The built-in Engine
uses the smaller Orders/OrderRequest protocol, so keep this adapter separate.
"""
from __future__ import annotations

import time

from .brokers.base import Subscription
from .brokers.angelone import ANGEL_INDEX_CARDS, map_angel_order_status
from .market.catalog import Catalog
from .models import Contract, OrderError, OrderRequest, OrderStatus, OrderUnknown
from .config import Config


class AngelOneInstruments:
    """Resolve engine index subscriptions and option candidates from Angel One's scrip master."""

    def __init__(self, cfg: Config, catalog: Catalog) -> None:
        self.cfg, self.catalog = cfg, catalog

    def index_subscription(self, instrument: str) -> Subscription:
        icfg = self.cfg.instruments[instrument]
        wanted = {str(icfg.underlying).upper(), str(icfg.index_token).upper(),
                  *(str(x).upper() for x in icfg.index_aliases)}
        card = next((c for c in ANGEL_INDEX_CARDS
                     if c["name"].upper() in wanted or c["label"].upper() in wanted
                     or c["token"] in wanted), None)
        if card is None:
            raise RuntimeError(f"No Angel One index token is configured for {icfg.underlying}")
        segment, token = card["key"].split("|", 1)
        return Subscription(segment, token, "INDEX")

    def candidates(self, instrument: str, ref_price: float, window: int,
                   expiry_offset: int = 0) -> dict[float, tuple[Contract, Contract]]:
        icfg = self.cfg.instruments[instrument]
        # The scrip master is downloaded in the background at login. Wait for it
        # before declaring that contracts or expiries are missing.
        deadline = time.monotonic() + 60.0
        while not getattr(self.catalog, "_mcx_loaded", True):
            if getattr(self.catalog, "status", "") == "error":
                raise RuntimeError("Angel One scrip master failed to load; reconnect and retry.")
            if time.monotonic() >= deadline:
                raise RuntimeError("Angel One scrip master is still loading; retry the Algo after it finishes.")
            time.sleep(0.25)
        expiries = self.catalog.expiries_for(icfg.underlying)
        if expiry_offset < 0 or expiry_offset >= len(expiries):
            raise RuntimeError(f"Angel One expiry #{expiry_offset} is unavailable for {icfg.underlying}")
        expiry = expiries[expiry_offset]
        rows = self.catalog.options_for(icfg.underlying, expiry)
        if not rows:
            raise RuntimeError(f"Angel One option contracts are not loaded for {icfg.underlying} {expiry}")
        strikes = sorted({float(x.strike) for x in rows if x.strike is not None})
        if not strikes:
            raise RuntimeError(f"No option strikes found for {icfg.underlying} {expiry}")
        atm = min(strikes, key=lambda x: abs(x - ref_price))
        centre = strikes.index(atm)
        chosen = strikes[max(0, centre - window):centre + window + 1]
        out: dict[float, tuple[Contract, Contract]] = {}
        for strike in chosen:
            pair = {}
            for row in rows:
                if row.strike == strike and row.kind in ("CE", "PE"):
                    pair[row.kind] = Contract(row.symbol, row.token, row.segment, strike,
                                              row.kind, row.expiry, row.lot)
            if "CE" in pair and "PE" in pair:
                out[strike] = (pair["CE"], pair["PE"])
        if not out:
            raise RuntimeError(f"No paired CE/PE contracts found for {icfg.underlying} {expiry}")
        return out


class AngelOneOrders:
    """Translate Engine OrderRequest operations to Angel One SmartAPI."""

    def __init__(self, session, catalog: Catalog) -> None:
        self.session, self.catalog = session, catalog

    @property
    def client(self):
        client = getattr(self.session, "client", None)
        if not client or not getattr(self.session, "logged_in", False):
            raise OrderError("Angel One session is not logged in")
        return client

    @staticmethod
    def _exchange(segment: str) -> str:
        return {"nse_fo": "NFO", "bse_fo": "BFO", "mcx_fo": "MCX",
                "bse_cm": "BSE", "nse_cm": "NSE"}.get(segment.lower(), "NSE")

    def place(self, req: OrderRequest) -> str:
        c = req.contract
        order_type = {"L": "LIMIT", "SL": "STOPLOSS_LIMIT", "MKT": "MARKET"}.get(req.order_type)
        if order_type is None:
            raise OrderError(f"Unsupported Angel One engine order type: {req.order_type}")
        params = {
            "variety": "STOPLOSS" if req.order_type == "SL" else "NORMAL",
            "tradingsymbol": c.symbol, "symboltoken": str(c.token),
            "transactiontype": "BUY" if req.side == "B" else "SELL",
            "exchange": self._exchange(c.segment), "ordertype": order_type,
            "producttype": "INTRADAY", "duration": "DAY",
            "price": f"{req.price:.2f}" if req.order_type in ("L", "SL") else "0",
            "triggerprice": f"{req.trigger:.2f}" if req.order_type == "SL" else "0",
            "quantity": str(req.qty),
        }
        try:
            client = self.client
            response = (client.placeOrderFullResponse(params) if hasattr(client, "placeOrderFullResponse")
                        else client.placeOrder(params))
        except Exception as exc:
            # A transport exception does not prove that the broker rejected the order.
            raise OrderUnknown(f"Angel One order reply is unclear: {exc}") from exc
        if isinstance(response, dict):
            if response.get("status") is False:
                raise OrderError(str(response.get("message") or response.get("errorcode") or "Angel One rejected order"))
            data = response.get("data")
            oid = data.get("orderid") if isinstance(data, dict) else response.get("orderid")
            if oid:
                return str(oid)
        elif isinstance(response, (str, int)) and str(response):
            return str(response)
        raise OrderUnknown(f"Angel One returned no order id: {response!r}")

    def cancel(self, order_id: str) -> None:
        client = self.client
        first_error = None
        for variety in ("NORMAL", "STOPLOSS"):
            try:
                response = client.cancelOrder(str(order_id), variety)
                if not isinstance(response, dict) or response.get("status") is not False:
                    return
                first_error = response.get("message") or response.get("errorcode")
            except Exception as exc:
                first_error = str(exc)
        raise OrderError(f"Angel One could not cancel order {order_id}: {first_error or 'unknown error'}")

    def status(self, order_id: str) -> OrderStatus:
        oid = str(order_id)
        try:
            response = self.client.orderBook()
        except Exception as exc:
            return OrderStatus(oid, "UNKNOWN", 0, 0.0, repr(exc))
        if not isinstance(response, dict):
            return OrderStatus(oid, "UNKNOWN", 0, 0.0, "Unreadable Angel One order book")
        if response.get("status") is False:
            return OrderStatus(oid, "UNKNOWN", 0, 0.0, str(response.get("message") or "Order book failed"))
        rows = response.get("data")
        if not isinstance(rows, list):
            return OrderStatus(oid, "UNKNOWN", 0, 0.0, "Angel One order book has no data list")
        row = next((r for r in rows if isinstance(r, dict) and str(r.get("orderid") or "") == oid), None)
        if row is None:
            return OrderStatus(oid, "UNKNOWN", 0, 0.0, "Order not present in Angel One order book")
        state = map_angel_order_status(str(row.get("orderstatus") or row.get("status") or ""))
        try:
            filled = int(float(row.get("filledshares") or 0))
            average = float(row.get("averageprice") or 0)
        except (TypeError, ValueError):
            filled, average = 0, 0.0
        reason = str(row.get("text") or row.get("rejectionreason") or "")
        return OrderStatus(oid, state, filled, average, reason)

    def positions(self) -> dict[str, int] | None:
        try:
            response = self.client.position()
        except Exception:
            return None
        if not isinstance(response, dict):
            return None
        if response.get("status") is False:
            msg = str(response.get("message") or "").lower()
            return {} if "no data" in msg or "no position" in msg else None
        rows = response.get("data")
        if rows is None:
            return {}
        if not isinstance(rows, list):
            return None
        out: dict[str, int] = {}
        for row in rows:
            if not isinstance(row, dict):
                continue
            symbol = str(row.get("tradingsymbol") or "").strip()
            if not symbol:
                continue
            try:
                net = int(float(row.get("netqty") or 0))
            except (TypeError, ValueError):
                return None
            out[symbol] = out.get(symbol, 0) + net
        return out
