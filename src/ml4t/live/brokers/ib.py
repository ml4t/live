"""Interactive Brokers execution for USD stocks using ib_async."""

import asyncio
import hashlib
import logging
import math
import re
from collections.abc import Mapping
from datetime import UTC, datetime
from typing import Any

from ib_async import (
    IB,
    Contract,
    LimitOrder,
    MarketOrder,
    Stock,
    StopLimitOrder,
    StopOrder,
)
from ib_async import (
    Order as IBOrder,
)
from ib_async import (
    OrderStatus as IBOrderStatus,
)
from ib_async import (
    Trade as IBTrade,
)
from ml4t.backtest.types import Order, OrderSide, OrderStatus, OrderType, Position
from ml4t.specs import ExecutionCapability

from ml4t.live.orders import CanonicalOrderRequest
from ml4t.live.persistence import _canonical_json, redact_sensitive

logger = logging.getLogger(__name__)

# ib_async keys API orders by client and number, manual TWS orders by permanent ID.
OrderKey = tuple[int, int] | int

# Every await in connect() is bounded, and these name the bounds rather than leaving them
# as literals at the call sites. The handshake pair keeps the values it has always used;
# the snapshot bound is new, and is the one whose absence let a connect hang indefinitely.
IB_CONNECT_HANDSHAKE_TIMEOUT = 15.0  # ib_async's own connectAsync timeout
IB_CONNECT_TIMEOUT = 20.0  # outer bound, in case connectAsync does not honour its own
IB_CONTRACT_TIMEOUT = 15.0  # Leave time inside the synchronous order timeout.
IB_SNAPSHOT_TIMEOUT = 30.0  # positions and open orders, after the handshake succeeds

IB_PENDING_ORDER_STATUSES = frozenset(
    {*IBOrderStatus.ActiveStates, IBOrderStatus.PendingCancel, "PartiallyFilled"}
)


class _IBAsyncRedactionFilter(logging.Filter):
    _ml4t_ib_redaction = True

    def filter(self, record: logging.LogRecord) -> bool:
        message = record.getMessage()
        if message.startswith("IBKR API validation warning:"):
            codes = re.findall(r"(?:errorCode=|Warning )(\d+)", message)
            code = codes[-1] if codes else "unknown"
            record.msg = f"IBKR API validation warning (code={code}; details redacted)"
        else:
            record.msg = str(redact_sensitive(message))
        record.args = ()
        return True


_ib_async_logger = logging.getLogger("ib_async.wrapper")
if not any(
    getattr(existing_filter, "_ml4t_ib_redaction", False)
    for existing_filter in _ib_async_logger.filters
):
    _ib_async_logger.addFilter(_IBAsyncRedactionFilter())


class IBBroker:
    """Interactive Brokers implementation.

    Design:
    - All broker operations are async
    - Uses asyncio.Lock for thread safety
    - Event handlers use put_nowait() (non-blocking)
    - Reconnection handled externally

    Connection Ports:
    - TWS Paper: 7497
    - TWS Live: 7496
    - Gateway Paper: 4002
    - Gateway Live: 4001

    Example:
        broker = IBBroker(port=7497)  # Paper trading
        await broker.connect()
        positions = await broker.get_positions_async()
        await broker.disconnect()
    """

    def __init__(
        self,
        host: str = "127.0.0.1",
        port: int = 7497,  # Paper trading default
        client_id: int = 1,
        account: str | None = None,
        market_data_type: int | None = None,
        *,
        stock_contract_ids: Mapping[str, int] | None = None,
    ) -> None:
        """Initialize IBBroker.

        Args:
            stock_contract_ids: Expected IB contract IDs by symbol for bound stock targets.
            host: IB Gateway/TWS host (default: '127.0.0.1')
            port: IB Gateway/TWS port (default: 7497 for paper)
            client_id: Unique client ID (default: 1)
            account: IB account ID, required when more than one account is managed
            market_data_type: IB market-data type to request after connect.
                ``None`` (default) leaves TWS at its configured default -
                use this when the account has live Level 1 subscriptions.
                ``1`` = real-time, ``2`` = frozen, ``3`` = delayed,
                ``4`` = delayed-frozen. Paper accounts without market-data
                subscriptions typically need ``3`` to avoid order rejections.
        """
        self._host = host
        self._port = port
        self._client_id = client_id
        self._account = account
        self._configured_account = account
        self._stock_contract_ids = dict(stock_contract_ids or {})
        ids = self._stock_contract_ids.values()
        if any(type(i) is not int or i <= 0 for i in ids) or len(set(ids)) != len(ids):
            raise ValueError("Expected distinct positive IB stock contract IDs")
        self._market_data_type = market_data_type

        self.ib = IB()
        self.ib.RequestTimeout = 60
        self.ib.RaiseRequestErrors = True
        self._connected = False

        # Thread-safe state with locks
        self._positions: dict[str, Position] = {}
        self._position_lock = asyncio.Lock()
        self._pending_orders: dict[str, Order] = {}
        self._order_lock = asyncio.Lock()

        # Order tracking
        self._order_counter = 0
        self._ib_order_map: dict[OrderKey, tuple[str, int]] = {}
        self._snapshot_error: RuntimeError | None = None

        # Contract cache
        self._contracts: dict[str, Contract] = {}

    @property
    def execution_capabilities(self) -> frozenset[ExecutionCapability]:
        """Return order behaviors implemented by this adapter."""
        return frozenset(
            {
                ExecutionCapability.LIMIT,
                ExecutionCapability.STOP,
                ExecutionCapability.STOP_LIMIT,
                ExecutionCapability.CLOSE_AUCTION,
                ExecutionCapability.PARTIAL_FILL,
            }
        )

    async def connect(self) -> None:
        """Connect to IB Gateway/TWS.

        Raises:
            RuntimeError: If connection fails
            asyncio.TimeoutError: If connection times out
        """
        if self._connected and self._snapshot_error is not None:
            await self.disconnect()
        if self._connected:
            logger.info("IBBroker: Already connected")
            return

        logger.info(
            f"IBBroker: Connecting to {self._host}:{self._port} (client_id={self._client_id})"
        )
        self._snapshot_error = None

        callbacks_registered = False
        try:
            # Use outer timeout wrapper like production code
            await asyncio.wait_for(
                self.ib.connectAsync(
                    host=self._host,
                    port=self._port,
                    clientId=self._client_id,
                    account=self._account or "",  # Pass account like production
                    timeout=IB_CONNECT_HANDSHAKE_TIMEOUT,
                ),
                timeout=IB_CONNECT_TIMEOUT,  # Outer timeout wrapper
            )
        except (TimeoutError, ConnectionRefusedError) as e:
            self.ib.disconnect()
            self._connected = False
            detail = str(redact_sensitive(str(e)))
            logger.error("IBBroker: Connection failed: %s", detail)
            raise RuntimeError(f"IB connection failed: {detail}") from None
        except Exception as e:
            self.ib.disconnect()
            self._connected = False
            detail = str(redact_sensitive(str(e)))
            logger.error("IBBroker: Unexpected connect error: %s", detail)
            raise RuntimeError(f"IB connection failed: {detail}") from None

        try:
            accounts = self.ib.managedAccounts()
            if (
                not isinstance(accounts, list)
                or not accounts
                or any(not isinstance(account, str) or not account.strip() for account in accounts)
            ):
                raise RuntimeError("IB returned no managed account identity")
            if self._account is None:
                if len(accounts) != 1:
                    raise RuntimeError("Multiple managed IB accounts require explicit selection")
                self._account = accounts[0]
            elif self._account not in accounts:
                raise RuntimeError("Configured IB account is not managed")

            self._contracts.clear()
            # Subscribe before sync so updates cannot be missed between the snapshot and stream.
            self.ib.orderStatusEvent += self._on_order_status
            self.ib.positionEvent += self._on_position
            callbacks_registered = True

            if self._market_data_type is not None:
                self.ib.reqMarketDataType(self._market_data_type)
                logger.info(
                    "IBBroker: market_data_type=%d "
                    "(1=realtime, 2=frozen, 3=delayed, 4=delayed-frozen)",
                    self._market_data_type,
                )

            # Bounded for the same reason the handshake above is. A Gateway can complete
            # the handshake and then stop answering requests, and reqPositionsAsync waits
            # on a reply that never arrives: the caller gets no error, no log line and no
            # timeout. A notebook run sat 75 minutes here before it was killed, holding the
            # connection and its scheduling slot the whole time. Failing loudly after
            # IB_SNAPSHOT_TIMEOUT reuses the handler below, which removes the callbacks,
            # disconnects and records the snapshot as unavailable.
            await asyncio.wait_for(self._sync_positions(), timeout=IB_SNAPSHOT_TIMEOUT)
            await asyncio.wait_for(self._sync_orders(), timeout=IB_SNAPSHOT_TIMEOUT)
            self._raise_snapshot_error()
        except Exception:
            if callbacks_registered:
                try:
                    self.ib.orderStatusEvent -= self._on_order_status
                    self.ib.positionEvent -= self._on_position
                except Exception:
                    logger.exception("IBBroker: Failed to remove callbacks after connect failure")
            self.ib.disconnect()
            self._connected = False
            self._snapshot_error = RuntimeError("IB initial broker snapshot is unavailable")
            raise

        self._snapshot_error = None
        self._connected = True
        logger.info("IBBroker: Connected successfully")

    async def disconnect(self) -> None:
        """Disconnect from IB."""
        if self._connected:
            self.ib.orderStatusEvent -= self._on_order_status
            self.ib.positionEvent -= self._on_position
            self.ib.disconnect()
            self._connected = False
            # Give time for socket cleanup to prevent zombie connections
            await asyncio.sleep(0.1)
            logger.info("IBBroker: Disconnected")

    @property
    def is_connected(self) -> bool:
        """Check if connected to IB."""
        return self._snapshot_error is None and self._connected and self.ib.isConnected()

    async def is_connected_async(self) -> bool:
        """Return current adapter and vendor connection state."""
        return bool(self.is_connected)

    def assert_paper_trading(self) -> None:
        """Fail unless the connected endpoint and managed account identify IB paper trading."""
        if not self.is_connected or self._account is None:
            raise RuntimeError("IB paper identity requires a connected managed account")
        if self._port not in {4002, 7497}:
            raise RuntimeError("IB endpoint is not a standard paper-trading port")
        if re.fullmatch(r"DU[0-9]+", self._account.upper()) is None:
            raise RuntimeError("IB managed account is not identified as a paper account")

    def assert_live_trading(self) -> None:
        """Fail unless the connected live endpoint matches an explicitly selected account."""
        if not self.is_connected or self._account is None:
            raise RuntimeError("IB live identity requires a connected managed account")
        if self._port not in {4001, 7496}:
            raise RuntimeError("IB endpoint is not a standard live-trading port")
        if self._configured_account is None:
            raise RuntimeError("IB live trading requires explicit account selection")
        if self._account.upper() != self._configured_account.upper():
            raise RuntimeError("IB connected account does not match the selected live account")
        if re.fullmatch(r"DU[0-9]+", self._account.upper()) is not None:
            raise RuntimeError("IB managed account is identified as a paper account")

    # === AsyncBrokerProtocol Implementation ===

    @property
    def positions(self) -> dict[str, Position]:
        """Return a thread-safe snapshot of positions.

        Note: This is called from worker thread via ThreadSafeBrokerWrapper.
        The lock prevents RuntimeError during dict iteration if IB callback
        modifies positions concurrently.

        Returns:
            Dictionary mapping asset symbols to Position objects
        """
        # For sync access from worker thread, we copy under implicit lock
        # The asyncio.Lock is acquired in async methods below
        self._raise_snapshot_error()
        return dict(self._positions)  # Shallow copy is atomic for small dicts

    @property
    def pending_orders(self) -> list[Order]:
        """Get list of pending orders.

        Returns:
            List of pending Order objects
        """
        self._raise_snapshot_error()
        return list(self._pending_orders.values())

    def get_position(self, asset: str) -> Position | None:
        """Thread-safe single position access.

        Args:
            asset: Asset symbol

        Returns:
            Position object if exists, None otherwise
        """
        self._raise_snapshot_error()
        return self._positions.get(asset.upper())

    async def get_positions_async(self) -> dict[str, Position]:
        """Async thread-safe position access with lock.

        Returns:
            Dictionary mapping asset symbols to Position objects
        """
        self._raise_snapshot_error()
        async with self._position_lock:
            return dict(self._positions)

    async def get_position_async(self, asset: str) -> Position | None:
        """Return one position from the synchronized adapter snapshot."""
        self._raise_snapshot_error()
        async with self._position_lock:
            return self._positions.get(asset.upper())

    async def get_pending_orders_async(self, asset: str | None = None) -> list[Order]:
        """Return pending orders, optionally filtered by asset."""
        self._raise_snapshot_error()
        orders = list(self._pending_orders.values())
        if asset is None:
            return orders
        normalized = asset.upper()
        return [order for order in orders if order.asset.upper() == normalized]

    async def get_account_value_async(self) -> float:
        """Get Net Liquidation Value.

        Returns:
            Account net liquidation value in USD
        """
        for av in self.ib.accountValues():
            if (
                av.tag == "NetLiquidation"
                and av.currency == "USD"
                and (av.account == self._account or self._account is None)
            ):
                return self._validate_account_metric(av.value, "NetLiquidation")
        raise RuntimeError("IB NetLiquidation is unavailable for the configured account")

    async def get_cash_async(self) -> float:
        """Get available funds.

        Returns:
            Available funds in USD
        """
        for av in self.ib.accountValues():
            if (
                av.tag == "AvailableFunds"
                and av.currency == "USD"
                and (av.account == self._account or self._account is None)
            ):
                return self._validate_account_metric(av.value, "AvailableFunds")
        raise RuntimeError("IB AvailableFunds is unavailable for the configured account")

    def _raise_snapshot_error(self) -> None:
        if self._snapshot_error is not None:
            raise RuntimeError(str(self._snapshot_error)) from self._snapshot_error

    @staticmethod
    def _validate_account_metric(value: Any, name: str) -> float:
        try:
            metric = float(value)
        except (TypeError, ValueError) as error:
            raise RuntimeError(f"IB {name} is not numeric") from error
        if not math.isfinite(metric) or metric < 0:
            raise RuntimeError(f"IB {name} must be finite and non-negative")
        return metric

    async def submit_order_async(
        self,
        asset: str,
        quantity: float,
        side: OrderSide | None = None,
        order_type: OrderType = OrderType.MARKET,
        limit_price: float | None = None,
        stop_price: float | None = None,
        **kwargs: Any,
    ) -> Order:
        """Submit order to IB.

        TASK-013: Full order submission implementation with IB order tracking.

        Args:
            asset: USD stock symbol routed via SMART
            quantity: Signed shares when side is omitted, positive shares otherwise
            side: BUY or SELL, inferred from signed quantity if omitted
            order_type: Market, limit, stop, or stop-limit
            limit_price: Limit price for limit orders
            stop_price: Stop price for stop orders

        Returns:
            Order object

        Raises:
            RuntimeError: If not connected
            ValueError: If order parameters are invalid
        """
        if not self.is_connected:
            raise RuntimeError("Not connected to IB")

        self._validate_order_options(kwargs)
        request = CanonicalOrderRequest.from_input(
            asset,
            quantity,
            side,
            order_type,
            limit_price,
            stop_price,
            capabilities=self.execution_capabilities,
        )
        asset = request.asset
        quantity = request.quantity
        side = request.side
        order_type = request.order_type
        limit_price = request.limit_price
        stop_price = request.stop_price

        # Create IB order
        action = "BUY" if side == OrderSide.BUY else "SELL"
        outside_rth = bool(kwargs.get("outsideRth", False))
        order_ref = kwargs.get("order_ref")
        if order_ref is not None and (
            not isinstance(order_ref, str)
            or not order_ref
            or len(order_ref) > 32
            or not order_ref.replace("-", "").replace("_", "").isalnum()
        ):
            raise ValueError("order_ref must be 1-32 letters, numbers, hyphens, or underscores")
        if order_type == OrderType.MOC and outside_rth:
            raise ValueError("IB MOC orders do not support outsideRth=True")
        ib_order = self._create_ib_order(
            action, quantity, order_type, limit_price, stop_price, outside_rth
        )
        if order_ref is not None:
            ib_order.orderRef = order_ref

        if self._account is not None:
            ib_order.account = self._account

        contract = await self._get_contract(asset)
        # Recheck after qualification and lock acquisition in case a callback invalidated state.
        async with self._order_lock:
            self._raise_snapshot_error()
            if not self.is_connected or self._contracts.get(contract.symbol) is not contract:
                raise RuntimeError("Disconnected during IB contract qualification")
            self._order_counter += 1
            order_id = f"ML4T-{self._order_counter}"

            # Place order with IB
            try:
                trade = self.ib.placeOrder(contract, ib_order)
            except Exception as e:
                # Surface a clear error; nothing has been tracked yet, so state stays consistent.
                detail = str(redact_sensitive(str(e)))
                raise RuntimeError(
                    f"IBBroker: failed to place order for {asset}: {detail}"
                ) from None

            # Create our order
            order = Order(
                asset=asset,
                side=side,
                quantity=quantity,
                order_type=order_type,
                limit_price=limit_price,
                stop_price=stop_price,
                order_id=order_id,
                status=OrderStatus.PENDING,
                created_at=datetime.now(UTC),
            )

            key, permanent = self._order_identity(trade)
            if key in self._ib_order_map and self._ib_order_map[key][0] in self._pending_orders:
                self._invalidate_snapshot("IB submission reused an active order identity")
                self._raise_snapshot_error()
            self._pending_orders[order_id] = order
            self._ib_order_map[key] = (order_id, permanent)

        logger.info(f"IBBroker: Order {order_id} submitted: {side.value} {quantity} {asset}")
        return order

    async def cancel_order_async(self, order_id: str) -> bool:
        """Cancel pending order.

        TASK-016: Full order cancellation implementation.

        Only a positive order number owned by this client can be cancelled.
        The provider accepts a number without the account or permanent ID.

        Args:
            order_id: Order ID to cancel (e.g., 'ML4T-1')

        Returns:
            True if cancellation request sent successfully, False otherwise

        Note:
            The actual cancellation is confirmed via _on_order_status callback
            when IB sends the 'Cancelled' status update.
        """
        self._raise_snapshot_error()
        pending = self._pending_orders.get(order_id)
        if pending is None:
            return False

        # The wire request carries only the order number on this client connection.
        for trade in self.ib.openTrades():
            if self._tracked_order_id(trade) != order_id:
                continue
            if trade.order.clientId != self._client_id or trade.order.orderId <= 0:
                return False
            if self._matches_order(trade, pending):
                self.ib.cancelOrder(trade.order)
                logger.info(f"IBBroker: Cancellation requested for order {order_id}")
                return True
            self._raise_snapshot_error()
        return False

    async def replace_order_async(
        self,
        order_id: str,
        *,
        quantity: float | None = None,
        limit_price: float | None = None,
        stop_price: float | None = None,
        **kwargs: Any,
    ) -> Order:
        """Replace a pending order via cancel-and-resubmit."""
        self._raise_snapshot_error()
        self._validate_order_options(kwargs)
        original = self._pending_orders.get(order_id)
        if original is None:
            raise RuntimeError(f"Order {order_id} not found in pending orders")

        replacement_quantity = original.quantity if quantity is None else quantity
        replacement_limit = original.limit_price if limit_price is None else limit_price
        replacement_stop = original.stop_price if stop_price is None else stop_price

        cancelled = await self.cancel_order_async(order_id)
        if not cancelled:
            raise RuntimeError(f"Failed to cancel order {order_id} before replacement")

        return await self.submit_order_async(
            asset=original.asset,
            quantity=replacement_quantity,
            side=original.side,
            order_type=original.order_type,
            limit_price=replacement_limit,
            stop_price=replacement_stop,
            **kwargs,
        )

    async def close_position_async(self, asset: str) -> Order | None:
        """Close position in asset.

        Args:
            asset: Asset symbol

        Returns:
            Order object if position exists, None otherwise

        Raises:
            NotImplementedError: Depends on TASK-013
        """
        pos = self.get_position(asset)
        if not pos or pos.quantity == 0:
            return None

        side = OrderSide.SELL if pos.quantity > 0 else OrderSide.BUY
        return await self.submit_order_async(asset, abs(pos.quantity), side)

    # === Internal Methods ===

    @staticmethod
    def _validate_order_options(options: dict[str, Any]) -> None:
        if options.keys() - {
            "outsideRth",
            "order_ref",
            "reducing_risk",
            "reason",
            "intent_idempotency_key",
            "target_intent_id",
            "child_intent_id",
            "opening_auction",
        }:
            raise ValueError(
                "Unsupported IB order option. Only USD stock orders in the selected account "
                "are supported. Use outsideRth or order_ref for broker options."
            )

    def _selected_account(self, account: str) -> bool:
        if self._account is None:
            return True
        if not isinstance(account, str) or not account.strip():
            raise ValueError("IB record has no account identity")
        return account == self._account

    def _order_identity(self, trade: IBTrade) -> tuple[OrderKey, int]:
        client = trade.order.clientId
        number = trade.order.orderId
        permanent = trade.order.permId
        reported = trade.orderStatus.permId
        if (
            any(type(value) is not int for value in (client, number, permanent, reported))
            or client < 0
            or min(permanent, reported) < 0
            or (permanent and reported and permanent != reported)
            or (number <= 0 and not (permanent or reported))
        ):
            self._invalidate_snapshot("IB order identity is missing or inconsistent")
            self._raise_snapshot_error()
        permanent = permanent or reported
        return ((client, number) if number > 0 else permanent), permanent

    def _tracked_order_id(self, trade: IBTrade) -> str | None:
        if not self._selected_account(trade.order.account):
            return None
        return self._lookup_order(*self._order_identity(trade))

    def _lookup_order(self, key: OrderKey, permanent: int) -> str | None:
        entry = self._ib_order_map.get(key)
        if entry is None:
            return None
        order_id, known = entry
        if known and permanent and known != permanent:
            self._invalidate_snapshot("IB order identity changed after acknowledgement")
            self._raise_snapshot_error()
        if permanent and not known:
            self._ib_order_map[key] = (order_id, permanent)
        return order_id

    def _matches_order(self, trade: IBTrade, order: Order) -> bool:
        try:
            if not self._selected_account(trade.order.account):
                return False
            if trade.contract.symbol != order.asset:
                raise ValueError("Unexpected stock symbol")
            self._stock_symbol(trade.contract)
        except (AttributeError, ValueError) as error:
            self._invalidate_snapshot("IB order update has invalid account or contract", error)
            return False
        return True

    def _stock_route(self, assets: list[str]) -> str:
        if not self._configured_account or self._account != self._configured_account:
            raise ValueError("Bound stock targets require an explicit matching IB account")
        if not self._stock_contract_ids.keys() >= set(assets):
            raise ValueError("Missing IB stock contract ID")
        ids = {asset: self._stock_contract_ids[asset] for asset in assets}
        return hashlib.sha256(_canonical_json([self._account, self._client_id, ids])).hexdigest()

    async def _preflight_stocks(self, assets: list[str]) -> None:
        if self._stock_contract_ids:
            self._stock_route(assets)
        contracts = [await self._resolve_stock(asset) for asset in assets]
        # No cache writes until every symbol has a unique match. Check again
        # after awaits because callbacks can introduce conflicting identities.
        self._raise_snapshot_error()
        for contract in contracts:
            self._stock_symbol(contract, remember=False)
        for contract in contracts:
            self._stock_symbol(contract)

    def _stock_symbol(self, contract: Contract, *, remember: bool = True) -> str:
        symbol = contract.symbol.strip().upper()
        if (
            not symbol
            or contract.secType != "STK"
            or contract.currency != "USD"
            or getattr(contract, "multiplier", "") not in {"", "1"}
            or type(contract.conId) is not int
            or contract.conId <= 0
        ):
            raise ValueError("Expected a qualified USD stock contract")
        expected = self._stock_contract_ids.get(symbol)
        if expected is not None and expected != contract.conId:
            raise ValueError("Configured IB stock contract ID differs from qualified contract")
        known = self._contracts.get(symbol)
        if known is not None and known.conId != contract.conId:
            raise ValueError("Conflicting IB contract IDs for one symbol")
        if known is None and remember:
            self._contracts[symbol] = Stock(symbol, "SMART", "USD", conId=contract.conId)
        return symbol

    async def _resolve_stock(self, symbol: str) -> Contract:
        if symbol in self._contracts:
            return self._contracts[symbol]
        matches = await asyncio.wait_for(
            self.ib.qualifyContractsAsync(Stock(symbol, "SMART", "USD")),
            timeout=IB_CONTRACT_TIMEOUT,
        )
        if len(matches) != 1 or not isinstance(matches[0], Contract) or matches[0].symbol != symbol:
            raise ValueError(f"Could not resolve a unique USD stock contract for {symbol}")
        return matches[0]

    async def _get_contract(self, asset: str) -> Contract:
        """Resolve each USD stock to one IB contract before sending an order."""
        symbol = asset.strip().upper()
        self._stock_symbol(await self._resolve_stock(symbol))
        return self._contracts[symbol]

    def _create_ib_order(
        self,
        action: str,
        quantity: float,
        order_type: OrderType,
        limit_price: float | None,
        stop_price: float | None,
        outside_rth: bool = False,
    ) -> Any:
        """Create IB order object.

        Args:
            action: 'BUY' or 'SELL'
            quantity: Number of shares
            order_type: Market, limit, stop, or stop-limit
            limit_price: Limit price for limit orders
            stop_price: Stop price for stop orders
            outside_rth: Allow the order to fill outside regular trading hours

        Returns:
            IB order object (MarketOrder, LimitOrder, etc.)

        Raises:
            ValueError: If order type is unsupported
        """
        if order_type == OrderType.MARKET:
            order = MarketOrder(action, quantity)
        elif order_type == OrderType.LIMIT:
            if limit_price is None:
                raise ValueError("limit_price required for LIMIT orders")
            order = LimitOrder(action, quantity, limit_price)
        elif order_type == OrderType.STOP:
            if stop_price is None:
                raise ValueError("stop_price required for STOP orders")
            order = StopOrder(action, quantity, stop_price)
        elif order_type == OrderType.STOP_LIMIT:
            if limit_price is None or stop_price is None:
                raise ValueError("limit_price and stop_price required for STOP_LIMIT orders")
            order = StopLimitOrder(action, quantity, limit_price, stop_price)
        elif order_type == OrderType.MOC:
            # Market-on-close is session-bound; outside_rth is rejected upstream.
            return IBOrder(action=action, totalQuantity=quantity, orderType="MOC", tif="DAY")
        else:
            raise ValueError(f"Unsupported order type: {order_type}")

        # Send a concrete TIF so TWS presets cannot change it after submission.
        order.tif = "DAY"
        # Honor the caller's extended-hours intent (no-op before this was set).
        order.outsideRth = outside_rth
        return order

    def _on_order_status(self, trade: IBTrade) -> None:
        """Handle IB order status update.

        TASK-014: Full order status callback implementation with memory leak prevention.

        This callback is invoked by the IB event loop when order status changes.
        It updates our internal order tracking and handles filled/cancelled orders.

        Args:
            trade: IB Trade object containing order and status information
        """
        try:
            if not self._selected_account(trade.order.account):
                return
            ib_order_id, permanent = self._order_identity(trade)
            order_id = self._lookup_order(ib_order_id, permanent)
        except (ValueError, AttributeError, RuntimeError) as error:
            self._invalidate_snapshot("Invalid IB order identity", error)
            return
        if order_id is None:
            return
        order = self._pending_orders.get(order_id)
        if not order:
            # Order already processed or removed
            return

        if not self._matches_order(trade, order):
            return
        status_str = str(trade.orderStatus.status)
        try:
            filled_quantity = float(trade.orderStatus.filled or 0.0)
            filled_price = float(trade.orderStatus.avgFillPrice or 0.0)
        except (TypeError, ValueError) as error:
            self._invalidate_snapshot("IB order update contains non-numeric fill data", error)
            return
        if (
            not math.isfinite(filled_quantity)
            or filled_quantity < 0
            or filled_quantity > order.quantity
            or filled_quantity < order.filled_quantity
        ):
            if filled_quantity < order.filled_quantity:
                logger.warning(
                    "IBBroker: Ignoring out-of-order fill update for %s: %s < %s",
                    order_id,
                    filled_quantity,
                    order.filled_quantity,
                )
                return
            self._invalidate_snapshot("IB order update contains an invalid cumulative fill")
            return

        if status_str == "Filled":
            if (
                filled_quantity != order.quantity
                or not math.isfinite(filled_price)
                or filled_price <= 0
            ):
                self._invalidate_snapshot("IB filled update is incomplete or invalid")
                return
            # Order filled - update status and remove from pending
            order.status = OrderStatus.FILLED
            order.filled_price = filled_price
            order.filled_quantity = filled_quantity
            order.filled_at = datetime.now(UTC)
            del self._pending_orders[order_id]
            logger.info(f"IBBroker: Order {order_id} FILLED @ {order.filled_price}")

            # Memory leak fix: schedule cleanup of _ib_order_map entry after 1 hour
            # We delay cleanup to allow time for any late callbacks or queries
            def cleanup_ib_order() -> None:
                entry = self._ib_order_map.get(ib_order_id)
                if entry and entry[0] == order_id:
                    self._ib_order_map.pop(ib_order_id)

            try:
                loop = asyncio.get_running_loop()
            except RuntimeError:
                try:
                    loop = asyncio.get_event_loop()
                except RuntimeError:
                    loop = None

            closed = False
            if loop is not None:
                is_closed = getattr(loop, "is_closed", None)
                if callable(is_closed):
                    result = is_closed()
                    if isinstance(result, bool):
                        closed = result

            if loop is not None and not closed:
                loop.call_later(3600, cleanup_ib_order)
        elif status_str in ("Cancelled", "ApiCancelled"):
            # Order cancelled - update status and cleanup immediately
            order.status = OrderStatus.CANCELLED
            if order_id in self._pending_orders:
                del self._pending_orders[order_id]
            # Memory leak fix: cleanup immediately for cancelled orders (no need to keep)
            self._ib_order_map.pop(ib_order_id, None)
            logger.info(f"IBBroker: Order {order_id} CANCELLED")
        elif status_str == "Inactive":
            order.status = OrderStatus.REJECTED
            self._pending_orders.pop(order_id, None)
            self._ib_order_map.pop(ib_order_id, None)
            logger.info("IBBroker: Order %s REJECTED", order_id)
        elif status_str in IB_PENDING_ORDER_STATUSES:
            if filled_quantity > order.filled_quantity:
                order.filled_quantity = filled_quantity
                if filled_price > 0 and math.isfinite(filled_price):
                    order.filled_price = filled_price
        else:
            self._invalidate_snapshot(f"unsupported IB order status {status_str!r}")

    def _on_position(self, position: Any) -> None:
        """Handle IB position update (with lock for thread safety).

        Args:
            position: IB Position object
        """
        try:
            if not self._selected_account(position.account):
                return
            asset = self._stock_symbol(position.contract)
            quantity = float(position.position)
            average_cost = float(position.avgCost or 0.0)
        except (AttributeError, TypeError, ValueError) as error:
            self._invalidate_snapshot(
                "Invalid IB position. Check account, USD stock contract ID and position values",
                error,
            )
            return
        if not asset or not math.isfinite(quantity):
            self._invalidate_snapshot("IB position update has invalid identity or quantity")
            return
        if quantity != 0 and (not math.isfinite(average_cost) or average_cost <= 0):
            self._invalidate_snapshot("IB position update has invalid average cost")
            return

        # Note: This runs in the IB event loop. We update directly since
        # _positions is only read via copy in the positions property.
        if quantity != 0:
            # IB position events carry only average cost, not a live mark (unlike
            # Alpaca). avgCost seeds current_price as the initial reference for the
            # risk layer's price-deviation check; the live data feed overwrites it
            # with the real mark on the first tick.
            self._positions[asset] = Position(
                asset=asset,
                quantity=quantity,
                entry_price=average_cost,
                entry_time=datetime.now(UTC),
                current_price=average_cost,
            )
        elif asset in self._positions:
            del self._positions[asset]

    async def _sync_positions(self) -> None:
        """Sync positions from IB."""
        positions = await self.ib.reqPositionsAsync()
        if not isinstance(positions, list):
            raise RuntimeError("IB positions snapshot must be a list")
        original_positions = self._positions
        candidate_positions: dict[str, Position] = {}
        self._positions = candidate_positions
        try:
            for pos in positions:
                self._on_position(pos)
                self._raise_snapshot_error()
        except Exception:
            self._positions = original_positions
            raise
        logger.info(f"IBBroker: Synced {len(self._positions)} positions")

    async def _sync_orders(self) -> None:
        """Sync open orders from IB.

        TASK-013: Full order sync implementation.
        """
        trades = self.ib.openTrades()
        if not isinstance(trades, list):
            raise RuntimeError("IB open-orders snapshot must be a list")
        candidate_orders: dict[str, Order] = {}
        candidate_map: dict[OrderKey, tuple[str, int]] = {}
        permanent_ids: set[int] = set()
        order_counter = self._order_counter
        for trade in trades:
            if str(trade.orderStatus.status) in IB_PENDING_ORDER_STATUSES:
                try:
                    if not self._selected_account(trade.order.account):
                        continue
                    asset = self._stock_symbol(trade.contract)
                except (AttributeError, ValueError) as error:
                    self._invalidate_snapshot(
                        "IB open order has invalid account or contract", error
                    )
                    raise RuntimeError("IB open order has invalid account or contract") from error
                # Generate order ID for existing order
                order_counter += 1
                order_id = f"ML4T-{order_counter}"

                ib_order_type = str(getattr(trade.order, "orderType", "")).upper()
                order_types = {
                    "MKT": OrderType.MARKET,
                    "MOC": OrderType.MOC,
                    "LMT": OrderType.LIMIT,
                    "STP": OrderType.STOP,
                    "STP LMT": OrderType.STOP_LIMIT,
                }
                if ib_order_type not in order_types:
                    raise RuntimeError("IB open-orders snapshot contains an unsupported order type")
                order_type = order_types[ib_order_type]

                # Create our order object
                quantity = float(trade.order.totalQuantity)
                action = str(trade.order.action).upper()
                limit_value = getattr(trade.order, "lmtPrice", None)
                stop_value = getattr(trade.order, "auxPrice", None)
                limit_price = (
                    float(limit_value)
                    if order_type in (OrderType.LIMIT, OrderType.STOP_LIMIT)
                    and limit_value is not None
                    else None
                )
                stop_price = (
                    float(stop_value)
                    if order_type in (OrderType.STOP, OrderType.STOP_LIMIT)
                    and stop_value is not None
                    else None
                )
                venue_id, permanent = self._order_identity(trade)
                if venue_id in candidate_map or (permanent and permanent in permanent_ids):
                    self._invalidate_snapshot("Duplicate IB order identity")
                    self._raise_snapshot_error()
                if permanent:
                    permanent_ids.add(permanent)
                filled = float(trade.orderStatus.filled)
                price = float(trade.orderStatus.avgFillPrice)
                if (
                    not asset
                    or action not in ("BUY", "SELL")
                    or not math.isfinite(quantity)
                    or quantity <= 0
                    or (
                        order_type in (OrderType.LIMIT, OrderType.STOP_LIMIT)
                        and limit_price is None
                    )
                    or (order_type in (OrderType.STOP, OrderType.STOP_LIMIT) and stop_price is None)
                    or (
                        limit_price is not None
                        and (not math.isfinite(limit_price) or limit_price <= 0)
                    )
                    or (
                        stop_price is not None
                        and (not math.isfinite(stop_price) or stop_price <= 0)
                    )
                    or not 0 <= filled <= quantity
                    or (filled and (not math.isfinite(price) or price <= 0))
                ):
                    raise RuntimeError("IB open-orders snapshot contains an invalid order")
                candidate_orders[order_id] = Order(
                    asset=asset,
                    side=OrderSide.BUY if action == "BUY" else OrderSide.SELL,
                    quantity=quantity,
                    order_type=order_type,
                    limit_price=limit_price,
                    stop_price=stop_price,
                    order_id=order_id,
                    status=OrderStatus.PENDING,
                    created_at=datetime.now(UTC),
                )
                if filled:
                    candidate_orders[order_id].filled_quantity = filled
                    candidate_orders[order_id].filled_price = price
                candidate_map[venue_id] = (order_id, permanent)

        async with self._order_lock:
            self._order_counter = order_counter
            self._pending_orders = candidate_orders
            self._ib_order_map = candidate_map

        logger.info(f"IBBroker: Synced {len(self._pending_orders)} open orders")

    def _invalidate_snapshot(self, message: str, cause: Exception | None = None) -> None:
        error = RuntimeError(message)
        if cause is not None:
            error.__cause__ = cause
        self._snapshot_error = error
        logger.error("IBBroker: %s", message)
