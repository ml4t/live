"""Unit tests for IBBroker connection and setup (TASK-011, TASK-013, TASK-014)."""

import logging
from datetime import UTC, datetime
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from ib_async import Stock
from ml4t.backtest.types import Order, OrderSide, OrderStatus, OrderType, Position

from ml4t.live.brokers.ib import IBBroker


def ib_trade(number):
    trade = MagicMock()
    trade.order.orderId = number
    trade.order.clientId = 1
    trade.order.permId = 0
    trade.orderStatus.permId = 0
    trade.orderStatus.filled = 0
    trade.orderStatus.avgFillPrice = 0
    return trade


def qualified_stock(contract):
    return [
        Stock(
            contract.symbol,
            "SMART",
            "USD",
            conId={"AAPL": 123, "GOOGL": 456, "MSFT": 7, "TSLA": 8, "AMZN": 9}[contract.symbol],
        )
    ]


class MockAccountValue:
    """Mock IB AccountValue."""

    def __init__(self, tag, value, currency="USD", account="DU12345"):
        self.tag = tag
        self.value = value
        self.currency = currency
        self.account = account


class MockPosition:
    """Mock IB Position."""

    def __init__(self, symbol, position, avgCost):
        self.account = "DU12345"
        self.contract = Stock(symbol, "SMART", "USD", conId=1 if symbol == "AAPL" else 2)
        self.position = position
        self.avgCost = avgCost


class TestIBBrokerSetup:
    """Test suite for IBBroker initialization and connection."""

    def test_initialization(self):
        """Test IBBroker initialization."""
        broker = IBBroker()

        assert broker._host == "127.0.0.1"
        assert broker._port == 7497  # Paper trading default
        assert broker._client_id == 1
        assert broker._account is None
        assert not broker._connected
        assert broker._positions == {}
        assert broker._pending_orders == {}
        assert broker._order_counter == 0

    def test_custom_initialization(self):
        """Test IBBroker with custom parameters."""
        broker = IBBroker(
            host="192.168.1.100",
            port=4002,
            client_id=5,
            account="DU99999",
        )

        assert broker._host == "192.168.1.100"
        assert broker._port == 4002
        assert broker._client_id == 5
        assert broker._account == "DU99999"

    def test_ib_async_logs_redact_account_identifiers(self, caplog):
        dependency_logger = logging.getLogger("ib_async.wrapper")

        with caplog.at_level(logging.WARNING, logger="ib_async.wrapper"):
            dependency_logger.warning(
                "IBKR API validation warning: Trade(permId=987654, "
                "account='DU1234567', errorCode=0, errorCode=399)"
            )

        assert "DU1234567" not in caplog.text
        assert "987654" not in caplog.text
        assert "code=399" in caplog.text
        assert "details redacted" in caplog.text

    @pytest.mark.asyncio
    @patch("ml4t.live.brokers.ib.IB")
    async def test_connect_success(self, mock_ib_class):
        """Test successful connection to IB."""
        mock_ib = MagicMock()
        mock_ib_class.return_value = mock_ib
        mock_ib.managedAccounts = MagicMock(return_value=["DU12345"])
        mock_ib.connectAsync = AsyncMock()
        mock_ib.reqPositionsAsync = AsyncMock(return_value=[])
        mock_ib.orderStatusEvent = MagicMock()
        mock_ib.positionEvent = MagicMock()
        mock_ib.openTrades = MagicMock(return_value=[])

        broker = IBBroker()
        broker.ib = mock_ib

        await broker.connect()

        assert broker._connected
        assert broker._account == "DU12345"
        mock_ib.connectAsync.assert_called_once_with(
            host="127.0.0.1",
            port=7497,
            clientId=1,
            account="",
            timeout=15,
        )

    @pytest.mark.asyncio
    @patch("ml4t.live.brokers.ib.IB")
    async def test_multiple_accounts_require_explicit_selection_before_sync(self, mock_ib_class):
        vendor = mock_ib_class.return_value
        vendor.connectAsync = AsyncMock()
        vendor.managedAccounts.return_value = ["DU12345", "DU67890"]
        vendor.reqPositionsAsync = AsyncMock(return_value=[])
        vendor.openTrades.return_value = []
        broker = IBBroker()
        with pytest.raises(RuntimeError, match="explicit"):
            await broker.connect()
        vendor.reqPositionsAsync.assert_not_awaited()
        assert not broker.is_connected

    @pytest.mark.asyncio
    @patch("ml4t.live.brokers.ib.IB")
    async def test_connect_with_account(self, mock_ib_class):
        """Test connection when account is pre-specified."""
        mock_ib = MagicMock()
        mock_ib_class.return_value = mock_ib
        mock_ib.managedAccounts = MagicMock(return_value=["DU12345", "DU67890"])
        mock_ib.connectAsync = AsyncMock()
        mock_ib.reqPositionsAsync = AsyncMock(return_value=[])
        mock_ib.orderStatusEvent = MagicMock()
        mock_ib.positionEvent = MagicMock()
        mock_ib.openTrades = MagicMock(return_value=[])

        broker = IBBroker(account="DU67890")
        broker.ib = mock_ib

        await broker.connect()

        assert broker._connected
        assert broker._account == "DU67890"  # Pre-specified account

    @pytest.mark.asyncio
    @patch("ml4t.live.brokers.ib.IB")
    async def test_failed_connect_cleans_up_partial_vendor_state(self, mock_ib_class):
        mock_ib = MagicMock()
        mock_ib_class.return_value = mock_ib
        mock_ib.connectAsync = AsyncMock(side_effect=TimeoutError)

        broker = IBBroker()
        broker.ib = mock_ib

        with pytest.raises(RuntimeError, match="IB connection failed"):
            await broker.connect()

        mock_ib.disconnect.assert_called_once()
        assert broker._connected is False

    @pytest.mark.asyncio
    @patch("ml4t.live.brokers.ib.IB")
    async def test_disconnect(self, mock_ib_class):
        """Test disconnect from IB."""
        mock_ib = MagicMock()
        mock_ib_class.return_value = mock_ib

        broker = IBBroker()
        broker.ib = mock_ib
        broker._connected = True

        await broker.disconnect()

        assert not broker._connected
        mock_ib.disconnect.assert_called_once()

    @pytest.mark.asyncio
    @patch("ml4t.live.brokers.ib.IB")
    async def test_disconnect_when_not_connected(self, mock_ib_class):
        """Test disconnect when not connected (should be safe)."""
        mock_ib = MagicMock()
        mock_ib_class.return_value = mock_ib

        broker = IBBroker()
        broker.ib = mock_ib
        broker._connected = False

        await broker.disconnect()

        # Should not call disconnect
        mock_ib.disconnect.assert_not_called()

    def test_is_connected_property(self):
        """Test is_connected property."""
        broker = IBBroker()
        broker._connected = False
        broker.ib.isConnected = MagicMock(return_value=False)

        assert not broker.is_connected

        broker._connected = True
        broker.ib.isConnected = MagicMock(return_value=True)

        assert broker.is_connected

    def test_assert_paper_trading_requires_standard_port_and_paper_account(self):
        broker = IBBroker(port=7497, account="DU1234567")
        broker._connected = True
        broker.ib.isConnected = MagicMock(return_value=True)

        broker.assert_paper_trading()

    @pytest.mark.parametrize(
        ("port", "account", "message"),
        [
            (7496, "DU1234567", "paper-trading port"),
            (7497, "U1234567", "paper account"),
            (7497, "DUMMY", "paper account"),
        ],
    )
    def test_assert_paper_trading_rejects_live_or_ambiguous_identity(self, port, account, message):
        broker = IBBroker(port=port, account=account)
        broker._connected = True
        broker.ib.isConnected = MagicMock(return_value=True)

        with pytest.raises(RuntimeError, match=message):
            broker.assert_paper_trading()

    def test_assert_live_trading_requires_standard_port_and_selected_account(self):
        broker = IBBroker(port=7496, account="U1234567")
        broker._connected = True
        broker.ib.isConnected = MagicMock(return_value=True)

        broker.assert_live_trading()

    @pytest.mark.parametrize(
        ("port", "configured_account", "connected_account", "message"),
        [
            (7497, "U1234567", "U1234567", "live-trading port"),
            (7496, None, "U1234567", "explicit account selection"),
            (7496, "U1234567", "U7654321", "does not match"),
            (7496, "DU1234567", "DU1234567", "paper account"),
        ],
    )
    def test_assert_live_trading_rejects_ambiguous_identity(
        self, port, configured_account, connected_account, message
    ):
        broker = IBBroker(port=port, account=configured_account)
        broker._account = connected_account
        broker._connected = True
        broker.ib.isConnected = MagicMock(return_value=True)

        with pytest.raises(RuntimeError, match=message):
            broker.assert_live_trading()

    def test_positions_property(self):
        """Test positions property returns copy."""
        broker = IBBroker()
        broker._positions = {
            "AAPL": Position(
                asset="AAPL", quantity=100, entry_price=150.0, entry_time=datetime.now()
            ),
            "GOOGL": Position(
                asset="GOOGL", quantity=50, entry_price=2800.0, entry_time=datetime.now()
            ),
        }

        positions = broker.positions

        # Should be a copy
        assert positions is not broker._positions
        assert len(positions) == 2
        assert "AAPL" in positions
        assert "GOOGL" in positions

    def test_pending_orders_property(self):
        """Test pending_orders property returns list."""
        broker = IBBroker()
        broker._pending_orders = {}

        orders = broker.pending_orders

        assert isinstance(orders, list)
        assert len(orders) == 0

    def test_get_position(self):
        """Test get_position method."""
        broker = IBBroker()
        pos = Position(asset="AAPL", quantity=100, entry_price=150.0, entry_time=datetime.now())
        broker._positions = {"AAPL": pos}

        result = broker.get_position("AAPL")
        assert result == pos

        result = broker.get_position("aapl")  # Should work with lowercase
        assert result == pos

        result = broker.get_position("GOOGL")
        assert result is None

    @pytest.mark.asyncio
    @patch("ml4t.live.brokers.ib.IB")
    async def test_get_positions_async(self, mock_ib_class):
        """Test async get_positions_async method."""
        broker = IBBroker()
        pos = Position(asset="AAPL", quantity=100, entry_price=150.0, entry_time=datetime.now())
        broker._positions = {"AAPL": pos}

        positions = await broker.get_positions_async()

        assert positions is not broker._positions  # Should be a copy
        assert "AAPL" in positions

    @pytest.mark.asyncio
    @patch("ml4t.live.brokers.ib.IB")
    async def test_get_account_value_async(self, mock_ib_class):
        """Test get_account_value_async method."""
        mock_ib = MagicMock()
        mock_ib_class.return_value = mock_ib
        mock_ib.accountValues.return_value = [
            MockAccountValue("NetLiquidation", "125000.50", "USD", "DU12345"),
            MockAccountValue("AvailableFunds", "75000.25", "USD", "DU12345"),
        ]

        broker = IBBroker(account="DU12345")
        broker.ib = mock_ib

        value = await broker.get_account_value_async()

        assert value == 125000.50

    @pytest.mark.asyncio
    @patch("ml4t.live.brokers.ib.IB")
    async def test_get_cash_async(self, mock_ib_class):
        """Test get_cash_async method."""
        mock_ib = MagicMock()
        mock_ib_class.return_value = mock_ib
        mock_ib.accountValues.return_value = [
            MockAccountValue("NetLiquidation", "125000.50", "USD", "DU12345"),
            MockAccountValue("AvailableFunds", "75000.25", "USD", "DU12345"),
        ]

        broker = IBBroker(account="DU12345")
        broker.ib = mock_ib

        cash = await broker.get_cash_async()

        assert cash == 75000.25

    @pytest.mark.asyncio
    async def test_submit_order_async_not_connected(self):
        """Test submit_order_async raises when not connected."""
        broker = IBBroker()
        broker._connected = False

        with pytest.raises(RuntimeError, match="Not connected to IB"):
            await broker.submit_order_async("AAPL", 100)

    @pytest.mark.asyncio
    async def test_close_position_async_no_position(self):
        """Test close_position_async returns None when no position."""
        broker = IBBroker()
        broker._positions = {}

        result = await broker.close_position_async("AAPL")

        assert result is None

    async def test_get_contract(self, monkeypatch):
        """Test _get_contract method."""
        broker = IBBroker()

        qualify = AsyncMock(side_effect=qualified_stock)
        monkeypatch.setattr(broker.ib, "qualifyContractsAsync", qualify)
        contract = await broker._get_contract("AAPL")
        assert contract.conId == 123

        assert contract.symbol == "AAPL"
        assert contract.exchange == "SMART"
        assert contract.currency == "USD"

        # Should cache contract
        contract2 = await broker._get_contract("AAPL")
        qualify.assert_awaited_once()
        assert contract2 is contract

    def test_on_position_update(self):
        """Test _on_position method."""
        broker = IBBroker()

        mock_pos = MockPosition("AAPL", 100, 150.0)
        broker._on_position(mock_pos)

        assert "AAPL" in broker._positions
        pos = broker._positions["AAPL"]
        assert pos.asset == "AAPL"
        assert pos.quantity == 100.0
        assert pos.entry_price == 150.0

    def test_on_position_delete(self):
        """Test _on_position deletes position when quantity is 0."""
        broker = IBBroker()
        broker._positions = {
            "AAPL": Position(
                asset="AAPL", quantity=100, entry_price=150.0, entry_time=datetime.now()
            )
        }

        mock_pos = MockPosition("AAPL", 0, 0.0)
        broker._on_position(mock_pos)

        assert "AAPL" not in broker._positions

    @pytest.mark.asyncio
    @patch("ml4t.live.brokers.ib.IB")
    async def test_sync_positions(self, mock_ib_class):
        """Test _sync_positions method."""
        mock_ib = MagicMock()
        mock_ib_class.return_value = mock_ib

        mock_positions = [
            MockPosition("AAPL", 100, 150.0),
            MockPosition("GOOGL", 50, 2800.0),
        ]
        mock_ib.reqPositionsAsync = AsyncMock(return_value=mock_positions)

        broker = IBBroker()
        broker.ib = mock_ib

        await broker._sync_positions()

        assert len(broker._positions) == 2
        assert "AAPL" in broker._positions
        assert "GOOGL" in broker._positions

    @pytest.mark.asyncio
    @patch("ml4t.live.brokers.ib.IB")
    async def test_sync_orders_empty(self, mock_ib_class):
        """Test _sync_orders with no open trades."""
        mock_ib = MagicMock()
        mock_ib.openTrades = MagicMock(return_value=[])

        broker = IBBroker()
        broker.ib = mock_ib

        await broker._sync_orders()

        assert len(broker._pending_orders) == 0
        assert len(broker._ib_order_map) == 0


class TestOrderSubmission:
    """Test suite for order submission (TASK-013)."""

    @pytest.mark.asyncio
    @patch("ml4t.live.brokers.ib.IB")
    async def test_submit_market_order(self, mock_ib_class):
        """Test submitting a market order."""
        from ml4t.backtest.types import OrderSide, OrderStatus, OrderType

        mock_ib = MagicMock()
        mock_ib.isConnected = MagicMock(return_value=True)

        # Mock trade object
        mock_trade = ib_trade(123)
        mock_ib.qualifyContractsAsync = AsyncMock(side_effect=qualified_stock)
        mock_ib.placeOrder = MagicMock(return_value=mock_trade)

        broker = IBBroker()
        broker.ib = mock_ib
        broker._connected = True

        order = await broker.submit_order_async(
            asset="AAPL", quantity=100, side=OrderSide.BUY, order_type=OrderType.MARKET
        )

        # Verify order was created
        assert order.asset == "AAPL"
        assert order.side == OrderSide.BUY
        assert order.quantity == 100
        assert order.order_type == OrderType.MARKET
        assert order.status == OrderStatus.PENDING
        assert order.order_id == "ML4T-1"

        # Verify order was tracked
        assert len(broker._pending_orders) == 1
        assert "ML4T-1" in broker._pending_orders
        assert (1, 123) in broker._ib_order_map
        assert broker._ib_order_map[1, 123][0] == "ML4T-1"

        # Verify IB placeOrder was called
        mock_ib.placeOrder.assert_called_once()

    @pytest.mark.asyncio
    @patch("ml4t.live.brokers.ib.IB")
    async def test_submit_limit_order(self, mock_ib_class):
        """Test submitting a limit order."""
        from ml4t.backtest.types import OrderSide, OrderType

        mock_ib = MagicMock()
        mock_ib.isConnected = MagicMock(return_value=True)

        mock_trade = ib_trade(124)
        mock_ib.qualifyContractsAsync = AsyncMock(side_effect=qualified_stock)
        mock_ib.placeOrder = MagicMock(return_value=mock_trade)

        broker = IBBroker()
        broker.ib = mock_ib
        broker._connected = True

        order = await broker.submit_order_async(
            asset="GOOGL",
            quantity=50,
            side=OrderSide.SELL,
            order_type=OrderType.LIMIT,
            limit_price=150.0,
        )

        assert order.asset == "GOOGL"
        assert order.side == OrderSide.SELL
        assert order.quantity == 50
        assert order.order_type == OrderType.LIMIT
        assert order.limit_price == 150.0
        _, ib_order = mock_ib.placeOrder.call_args.args
        assert ib_order.tif == "DAY"

    @pytest.mark.asyncio
    @patch("ml4t.live.brokers.ib.IB")
    async def test_submit_stop_order(self, mock_ib_class):
        """Test submitting a stop order."""
        from ml4t.backtest.types import OrderSide, OrderType

        mock_ib = MagicMock()
        mock_ib.isConnected = MagicMock(return_value=True)

        mock_trade = ib_trade(125)
        mock_ib.qualifyContractsAsync = AsyncMock(side_effect=qualified_stock)
        mock_ib.placeOrder = MagicMock(return_value=mock_trade)

        broker = IBBroker()
        broker.ib = mock_ib
        broker._connected = True

        order = await broker.submit_order_async(
            asset="TSLA",
            quantity=25,
            side=OrderSide.BUY,
            order_type=OrderType.STOP,
            stop_price=200.0,
        )

        assert order.asset == "TSLA"
        assert order.order_type == OrderType.STOP
        assert order.stop_price == 200.0

    @pytest.mark.asyncio
    @patch("ml4t.live.brokers.ib.IB")
    async def test_submit_stop_limit_order(self, mock_ib_class):
        """Test submitting a stop-limit order."""
        from ml4t.backtest.types import OrderSide, OrderType

        mock_ib = MagicMock()
        mock_ib.isConnected = MagicMock(return_value=True)

        mock_trade = ib_trade(126)
        mock_ib.qualifyContractsAsync = AsyncMock(side_effect=qualified_stock)
        mock_ib.placeOrder = MagicMock(return_value=mock_trade)

        broker = IBBroker()
        broker.ib = mock_ib
        broker._connected = True

        order = await broker.submit_order_async(
            asset="MSFT",
            quantity=75,
            side=OrderSide.SELL,
            order_type=OrderType.STOP_LIMIT,
            limit_price=300.0,
            stop_price=305.0,
        )

        assert order.asset == "MSFT"
        assert order.order_type == OrderType.STOP_LIMIT
        assert order.limit_price == 300.0
        assert order.stop_price == 305.0

    @pytest.mark.asyncio
    @patch("ml4t.live.brokers.ib.IB")
    async def test_submit_moc_order(self, mock_ib_class):
        """Test submitting an MOC order maps to the IB MOC primitive."""
        mock_ib = MagicMock()
        mock_ib.isConnected = MagicMock(return_value=True)

        mock_trade = ib_trade(130)
        mock_ib.qualifyContractsAsync = AsyncMock(side_effect=qualified_stock)
        mock_ib.placeOrder = MagicMock(return_value=mock_trade)

        broker = IBBroker()
        broker.ib = mock_ib
        broker._connected = True

        order = await broker.submit_order_async(
            asset="AAPL",
            quantity=25,
            side=OrderSide.SELL,
            order_type=OrderType.MOC,
        )

        assert order.order_type == OrderType.MOC

        _, ib_order = mock_ib.placeOrder.call_args.args
        assert ib_order.orderType == "MOC"
        assert ib_order.tif == "DAY"
        assert ib_order.action == "SELL"
        assert ib_order.totalQuantity == 25

    @pytest.mark.asyncio
    @patch("ml4t.live.brokers.ib.IB")
    async def test_submit_moc_order_rejects_outside_rth(self, mock_ib_class):
        """Test IB rejects outsideRth=True for MOC orders before submission."""
        mock_ib = MagicMock()
        mock_ib.isConnected = MagicMock(return_value=True)

        broker = IBBroker()
        broker.ib = mock_ib
        broker._connected = True

        with pytest.raises(ValueError, match="outsideRth=True"):
            await broker.submit_order_async(
                asset="AAPL",
                quantity=25,
                side=OrderSide.SELL,
                order_type=OrderType.MOC,
                outsideRth=True,
            )

        mock_ib.placeOrder.assert_not_called()

    @pytest.mark.asyncio
    @patch("ml4t.live.brokers.ib.IB")
    async def test_submit_market_order_honors_outside_rth(self, mock_ib_class):
        """outsideRth=True must reach the IB order object, not be silently dropped."""
        mock_ib = MagicMock()
        mock_ib.isConnected = MagicMock(return_value=True)
        mock_trade = ib_trade(140)
        mock_ib.qualifyContractsAsync = AsyncMock(side_effect=qualified_stock)
        mock_ib.placeOrder = MagicMock(return_value=mock_trade)

        broker = IBBroker()
        broker.ib = mock_ib
        broker._connected = True

        await broker.submit_order_async(
            asset="AAPL",
            quantity=10,
            side=OrderSide.BUY,
            order_type=OrderType.MARKET,
            outsideRth=True,
        )

        _, ib_order = mock_ib.placeOrder.call_args.args
        assert ib_order.outsideRth is True

    @pytest.mark.asyncio
    @patch("ml4t.live.brokers.ib.IB")
    async def test_submit_order_passes_valid_qualification_tag(self, mock_ib_class):
        mock_ib = MagicMock()
        mock_ib.isConnected = MagicMock(return_value=True)
        mock_trade = ib_trade(142)
        mock_ib.qualifyContractsAsync = AsyncMock(side_effect=qualified_stock)
        mock_ib.placeOrder = MagicMock(return_value=mock_trade)
        broker = IBBroker()
        broker.ib = mock_ib
        broker._connected = True

        await broker.submit_order_async("AAPL", 1, order_ref="ml4t-qual-123")

        _, ib_order = mock_ib.placeOrder.call_args.args
        assert ib_order.orderRef == "ml4t-qual-123"

    @pytest.mark.asyncio
    @patch("ml4t.live.brokers.ib.IB")
    async def test_submit_order_rejects_invalid_tag_before_vendor_call(self, mock_ib_class):
        mock_ib = MagicMock()
        mock_ib.isConnected = MagicMock(return_value=True)
        broker = IBBroker()
        broker.ib = mock_ib
        broker._connected = True

        with pytest.raises(ValueError, match="order_ref"):
            await broker.submit_order_async("AAPL", 1, order_ref="contains spaces")

        mock_ib.placeOrder.assert_not_called()

    @pytest.mark.asyncio
    async def test_replace_order_forwards_qualification_tag(self):
        broker = IBBroker()
        original = Order(
            asset="AAPL",
            quantity=1,
            side=OrderSide.BUY,
            order_type=OrderType.LIMIT,
            limit_price=1.0,
            order_id="ML4T-1",
            status=OrderStatus.PENDING,
            created_at=datetime.now(UTC),
        )
        broker._pending_orders[original.order_id] = original
        broker.cancel_order_async = AsyncMock(return_value=True)
        broker.submit_order_async = AsyncMock(return_value=original)

        await broker.replace_order_async(
            original.order_id,
            limit_price=1.01,
            order_ref="ml4t-qual-replacement",
        )

        assert broker.submit_order_async.await_args.kwargs["order_ref"] == ("ml4t-qual-replacement")

    @pytest.mark.asyncio
    @patch("ml4t.live.brokers.ib.IB")
    async def test_submit_market_order_defaults_rth_only(self, mock_ib_class):
        """Without outsideRth, the order stays regular-hours only."""
        mock_ib = MagicMock()
        mock_ib.isConnected = MagicMock(return_value=True)
        mock_trade = ib_trade(141)
        mock_ib.qualifyContractsAsync = AsyncMock(side_effect=qualified_stock)
        mock_ib.placeOrder = MagicMock(return_value=mock_trade)

        broker = IBBroker()
        broker.ib = mock_ib
        broker._connected = True

        await broker.submit_order_async(
            asset="AAPL", quantity=10, side=OrderSide.BUY, order_type=OrderType.MARKET
        )

        _, ib_order = mock_ib.placeOrder.call_args.args
        assert ib_order.outsideRth is False
        assert ib_order.tif == "DAY"

    @pytest.mark.asyncio
    @patch("ml4t.live.brokers.ib.IB")
    async def test_submit_order_not_connected(self, mock_ib_class):
        """Test submitting order when not connected raises error."""
        from ml4t.backtest.types import OrderSide

        broker = IBBroker()
        broker._connected = False

        with pytest.raises(RuntimeError, match="Not connected"):
            await broker.submit_order_async(asset="AAPL", quantity=100, side=OrderSide.BUY)

    @pytest.mark.asyncio
    @patch("ml4t.live.brokers.ib.IB")
    async def test_submit_order_auto_side_detection_long(self, mock_ib_class):
        """Test auto-detecting side for long position."""
        from ml4t.backtest.types import OrderSide, Position

        mock_ib = MagicMock()
        mock_ib.isConnected = MagicMock(return_value=True)

        mock_trade = ib_trade(127)
        mock_ib.qualifyContractsAsync = AsyncMock(side_effect=qualified_stock)
        mock_ib.placeOrder = MagicMock(return_value=mock_trade)

        broker = IBBroker()
        broker.ib = mock_ib
        broker._connected = True

        # Set up long position
        broker._positions["AAPL"] = Position(
            asset="AAPL", quantity=100, entry_price=150.0, entry_time=datetime.now()
        )

        # Don't specify side - should auto-detect as BUY
        order = await broker.submit_order_async(asset="AAPL", quantity=50)

        assert order.side == OrderSide.BUY

    @pytest.mark.asyncio
    @patch("ml4t.live.brokers.ib.IB")
    async def test_submit_order_auto_side_detection_short(self, mock_ib_class):
        """Test auto-detecting side for short position."""
        from ml4t.backtest.types import OrderSide, Position

        mock_ib = MagicMock()
        mock_ib.isConnected = MagicMock(return_value=True)

        mock_trade = ib_trade(128)
        mock_ib.qualifyContractsAsync = AsyncMock(side_effect=qualified_stock)
        mock_ib.placeOrder = MagicMock(return_value=mock_trade)

        broker = IBBroker()
        broker.ib = mock_ib
        broker._connected = True

        # Set up short position
        broker._positions["TSLA"] = Position(
            asset="TSLA", quantity=-100, entry_price=200.0, entry_time=datetime.now()
        )

        # Don't specify side - should auto-detect as BUY (to close short)
        order = await broker.submit_order_async(asset="TSLA", quantity=50)

        assert order.side == OrderSide.BUY

    @pytest.mark.asyncio
    @patch("ml4t.live.brokers.ib.IB")
    async def test_submit_multiple_orders(self, mock_ib_class):
        """Test submitting multiple orders maintains proper counter."""
        from ml4t.backtest.types import OrderSide

        mock_ib = MagicMock()
        mock_ib.isConnected = MagicMock(return_value=True)

        # Mock different trade objects for each order
        mock_trade1 = ib_trade(100)
        mock_trade2 = ib_trade(101)
        mock_trade3 = ib_trade(102)

        mock_ib.qualifyContractsAsync = AsyncMock(side_effect=qualified_stock)
        mock_ib.placeOrder = MagicMock(side_effect=[mock_trade1, mock_trade2, mock_trade3])

        broker = IBBroker()
        broker.ib = mock_ib
        broker._connected = True

        order1 = await broker.submit_order_async("AAPL", 100, OrderSide.BUY)
        order2 = await broker.submit_order_async("GOOGL", 50, OrderSide.SELL)
        order3 = await broker.submit_order_async("MSFT", 75, OrderSide.BUY)

        assert order1.order_id == "ML4T-1"
        assert order2.order_id == "ML4T-2"
        assert order3.order_id == "ML4T-3"
        assert len(broker._pending_orders) == 3
        assert len(broker._ib_order_map) == 3

    @pytest.mark.asyncio
    @patch("ml4t.live.brokers.ib.IB")
    async def test_sync_orders_with_open_trades(self, mock_ib_class):
        """Test _sync_orders with existing open orders (TASK-013)."""
        mock_ib = MagicMock()

        # Create mock trade objects
        mock_trade1 = ib_trade(200)
        mock_trade1.order.action = "BUY"
        mock_trade1.order.totalQuantity = 100
        mock_trade1.order.orderType = "MKT"
        mock_trade1.orderStatus.status = "Submitted"
        mock_trade1.order.account = "DU12345"
        mock_trade1.contract = Stock("AAPL", "SMART", "USD", conId=123)

        mock_trade2 = ib_trade(201)
        mock_trade2.order.action = "SELL"
        mock_trade2.order.totalQuantity = 50
        mock_trade2.order.orderType = "MKT"
        mock_trade2.orderStatus.status = "PreSubmitted"
        mock_trade2.order.account = "DU12345"
        mock_trade2.contract = Stock("GOOGL", "SMART", "USD", conId=456)

        mock_ib.openTrades = MagicMock(return_value=[mock_trade1, mock_trade2])

        broker = IBBroker()
        broker.ib = mock_ib

        await broker._sync_orders()

        # Should have synced both orders
        assert len(broker._pending_orders) == 2
        assert len(broker._ib_order_map) == 2

        # Check first order
        order1 = broker._pending_orders["ML4T-1"]
        assert order1.asset == "AAPL"
        assert order1.quantity == 100

        # Check second order
        order2 = broker._pending_orders["ML4T-2"]
        assert order2.asset == "GOOGL"
        assert order2.quantity == 50

    @pytest.mark.asyncio
    @patch("ml4t.live.brokers.ib.IB")
    async def test_sync_orders_retains_ib_async_validation_warning(self, mock_ib_class):
        mock_ib = MagicMock()
        mock_trade = ib_trade(202)
        mock_trade.order.action = "BUY"
        mock_trade.order.totalQuantity = 1
        mock_trade.order.orderType = "LMT"
        mock_trade.order.lmtPrice = 1.0
        mock_trade.orderStatus.status = "ValidationError"
        mock_trade.order.account = "DU12345"
        mock_trade.contract = Stock("AAPL", "SMART", "USD", conId=123)
        mock_ib.openTrades.return_value = [mock_trade]

        broker = IBBroker()
        broker.ib = mock_ib

        await broker._sync_orders()

        assert len(broker._pending_orders) == 1
        assert broker._ib_order_map[1, 202][0] in broker._pending_orders

    @pytest.mark.asyncio
    @patch("ml4t.live.brokers.ib.IB")
    async def test_sync_orders_detects_moc(self, mock_ib_class):
        """Test _sync_orders preserves MOC orders from IB."""
        mock_ib = MagicMock()

        mock_trade = ib_trade(202)
        mock_trade.order.action = "SELL"
        mock_trade.order.totalQuantity = 40
        mock_trade.order.orderType = "MOC"
        mock_trade.orderStatus.status = "Submitted"
        mock_trade.order.account = "DU12345"
        mock_trade.contract = Stock("AAPL", "SMART", "USD", conId=123)

        mock_ib.openTrades = MagicMock(return_value=[mock_trade])

        broker = IBBroker()
        broker.ib = mock_ib

        await broker._sync_orders()

        order = broker._pending_orders["ML4T-1"]
        assert order.order_type == OrderType.MOC
        assert order.side == OrderSide.SELL

    @pytest.mark.asyncio
    @patch("ml4t.live.brokers.ib.IB")
    async def test_order_counter_persistence(self, mock_ib_class):
        """Test order counter continues across submit and sync."""
        from ml4t.backtest.types import OrderSide

        mock_ib = MagicMock()
        mock_ib.isConnected = MagicMock(return_value=True)

        # First, sync existing orders
        mock_trade_sync = ib_trade(300)
        mock_trade_sync.order.action = "BUY"
        mock_trade_sync.order.totalQuantity = 100
        mock_trade_sync.order.orderType = "MKT"
        mock_trade_sync.orderStatus.status = "Submitted"
        mock_trade_sync.order.account = "DU12345"
        mock_trade_sync.contract = Stock("AAPL", "SMART", "USD", conId=123)

        mock_ib.openTrades = MagicMock(return_value=[mock_trade_sync])

        broker = IBBroker()
        broker.ib = mock_ib
        broker._connected = True

        await broker._sync_orders()

        # Should be ML4T-1
        assert "ML4T-1" in broker._pending_orders

        # Now submit a new order
        mock_trade_new = ib_trade(301)
        mock_ib.qualifyContractsAsync = AsyncMock(side_effect=qualified_stock)
        mock_ib.placeOrder = MagicMock(return_value=mock_trade_new)

        order = await broker.submit_order_async("GOOGL", 50, OrderSide.SELL)

        # Should be ML4T-2 (counter continues)
        assert order.order_id == "ML4T-2"
        assert len(broker._pending_orders) == 2

    @pytest.mark.asyncio
    @patch("ml4t.live.brokers.ib.IB")
    async def test_asset_uppercase_normalization(self, mock_ib_class):
        """Test asset symbols are normalized to uppercase."""
        from ml4t.backtest.types import OrderSide

        mock_ib = MagicMock()
        mock_ib.isConnected = MagicMock(return_value=True)

        mock_trade = ib_trade(129)
        mock_ib.qualifyContractsAsync = AsyncMock(side_effect=qualified_stock)
        mock_ib.placeOrder = MagicMock(return_value=mock_trade)

        broker = IBBroker()
        broker.ib = mock_ib
        broker._connected = True

        order = await broker.submit_order_async(
            asset="aapl",  # lowercase
            quantity=100,
            side=OrderSide.BUY,
        )

        # Should be uppercase in order
        assert order.asset == "AAPL"


class TestOrderStatusCallbacks:
    """Test suite for order status callbacks (TASK-014)."""

    def test_on_order_status_filled(self):
        """Test _on_order_status handles filled orders."""
        from ml4t.backtest.types import Order, OrderSide, OrderStatus, OrderType

        broker = IBBroker()

        # Create a pending order
        order = Order(
            asset="AAPL",
            side=OrderSide.BUY,
            quantity=100,
            order_type=OrderType.MARKET,
            order_id="ML4T-1",
            status=OrderStatus.PENDING,
            created_at=datetime.now(),
        )
        broker._pending_orders["ML4T-1"] = order
        broker._ib_order_map[1, 123] = ("ML4T-1", 0)

        # Create mock trade with filled status
        mock_trade = ib_trade(123)
        mock_trade.contract = qualified_stock(Stock("AAPL"))[0]
        mock_trade.orderStatus.status = "Filled"
        mock_trade.orderStatus.avgFillPrice = 150.5
        mock_trade.orderStatus.filled = 100

        # Call the callback
        broker._on_order_status(mock_trade)

        # Verify order was updated and removed from pending
        assert order.status == OrderStatus.FILLED
        assert order.filled_price == 150.5
        assert order.filled_quantity == 100
        assert order.filled_at is not None
        assert "ML4T-1" not in broker._pending_orders
        # _ib_order_map cleanup is scheduled (not immediate for filled orders)
        assert (1, 123) in broker._ib_order_map

    def test_on_order_status_cancelled(self):
        """Test _on_order_status handles cancelled orders."""
        from ml4t.backtest.types import Order, OrderSide, OrderStatus, OrderType

        broker = IBBroker()

        # Create a pending order
        order = Order(
            asset="GOOGL",
            side=OrderSide.SELL,
            quantity=50,
            order_type=OrderType.LIMIT,
            limit_price=2800.0,
            order_id="ML4T-2",
            status=OrderStatus.PENDING,
            created_at=datetime.now(),
        )
        broker._pending_orders["ML4T-2"] = order
        broker._ib_order_map[1, 124] = ("ML4T-2", 0)

        # Create mock trade with cancelled status
        mock_trade = ib_trade(124)
        mock_trade.contract = qualified_stock(Stock("GOOGL"))[0]
        mock_trade.orderStatus.status = "Cancelled"

        # Call the callback
        broker._on_order_status(mock_trade)

        # Verify order was updated, removed from pending, and cleanup was immediate
        assert order.status == OrderStatus.CANCELLED
        assert "ML4T-2" not in broker._pending_orders
        assert (1, 124) not in broker._ib_order_map  # Immediate cleanup for cancelled

    def test_on_order_status_unknown_order(self):
        """Test _on_order_status ignores unknown IB order IDs."""
        broker = IBBroker()

        # Create mock trade for unknown order
        mock_trade = ib_trade(999)
        mock_trade.orderStatus.status = "Filled"

        # Should not raise, just return early
        broker._on_order_status(mock_trade)

        # Nothing should change
        assert len(broker._pending_orders) == 0
        assert len(broker._ib_order_map) == 0

    def test_on_order_status_already_processed(self):
        """Test _on_order_status handles already processed orders gracefully."""
        broker = IBBroker()

        # Map exists but order already removed
        broker._ib_order_map[1, 125] = ("ML4T-3", 0)

        # Create mock trade
        mock_trade = ib_trade(125)
        mock_trade.orderStatus.status = "Filled"

        # Should not raise, just return early
        broker._on_order_status(mock_trade)

        # Map still exists (no cleanup triggered)
        assert (1, 125) in broker._ib_order_map

    def test_on_order_status_partial_fill(self):
        """Test _on_order_status with partial fill (doesn't remove from pending)."""
        from ml4t.backtest.types import Order, OrderSide, OrderStatus, OrderType

        broker = IBBroker()

        # Create a pending order
        order = Order(
            asset="TSLA",
            side=OrderSide.BUY,
            quantity=100,
            order_type=OrderType.MARKET,
            order_id="ML4T-4",
            status=OrderStatus.PENDING,
            created_at=datetime.now(),
        )
        broker._pending_orders["ML4T-4"] = order
        broker._ib_order_map[1, 126] = ("ML4T-4", 0)

        # Create mock trade with 'PartiallyFilled' status (not 'Filled')
        mock_trade = ib_trade(126)
        mock_trade.contract = qualified_stock(Stock("TSLA"))[0]
        mock_trade.orderStatus.status = "PartiallyFilled"
        mock_trade.orderStatus.avgFillPrice = 200.0
        mock_trade.orderStatus.filled = 50

        # Call the callback
        broker._on_order_status(mock_trade)

        # Order should remain pending (only 'Filled' and 'Cancelled' handled)
        assert order.status == OrderStatus.PENDING
        assert "ML4T-4" in broker._pending_orders
        assert (1, 126) in broker._ib_order_map

    @pytest.mark.parametrize("status", ["ValidationError", "ApiUpdate"])
    def test_on_order_status_retains_ib_async_active_warning_status(self, status):
        broker = IBBroker()
        order = Order(
            asset="AAPL",
            side=OrderSide.BUY,
            quantity=1,
            order_type=OrderType.LIMIT,
            limit_price=1.0,
            order_id="ML4T-5",
            status=OrderStatus.PENDING,
            created_at=datetime.now(UTC),
        )
        broker._connected = True
        broker._pending_orders[order.order_id] = order
        broker._ib_order_map[1, 127] = (order.order_id, 0)
        trade = ib_trade(127)
        trade.contract = qualified_stock(Stock("AAPL"))[0]
        trade.orderStatus.status = status
        trade.orderStatus.filled = 0
        trade.orderStatus.avgFillPrice = 0

        broker._on_order_status(trade)

        assert broker._snapshot_error is None
        assert broker._connected is True
        assert broker._pending_orders[order.order_id] is order
        assert broker._ib_order_map[1, 127][0] == order.order_id

    def test_on_order_status_multiple_orders(self):
        """Test _on_order_status handles multiple orders correctly."""
        from ml4t.backtest.types import Order, OrderSide, OrderStatus, OrderType

        broker = IBBroker()

        # Create multiple pending orders
        order1 = Order(
            asset="AAPL",
            side=OrderSide.BUY,
            quantity=100,
            order_type=OrderType.MARKET,
            order_id="ML4T-10",
            status=OrderStatus.PENDING,
            created_at=datetime.now(),
        )
        order2 = Order(
            asset="GOOGL",
            side=OrderSide.SELL,
            quantity=50,
            order_type=OrderType.LIMIT,
            limit_price=2800.0,
            order_id="ML4T-11",
            status=OrderStatus.PENDING,
            created_at=datetime.now(),
        )

        broker._pending_orders["ML4T-10"] = order1
        broker._pending_orders["ML4T-11"] = order2
        broker._ib_order_map[1, 200] = ("ML4T-10", 0)
        broker._ib_order_map[1, 201] = ("ML4T-11", 0)

        # Fill first order
        mock_trade1 = ib_trade(200)
        mock_trade1.contract = qualified_stock(Stock("AAPL"))[0]
        mock_trade1.orderStatus.status = "Filled"
        mock_trade1.orderStatus.avgFillPrice = 150.0
        mock_trade1.orderStatus.filled = 100
        broker._on_order_status(mock_trade1)

        # Cancel second order
        mock_trade2 = ib_trade(201)
        mock_trade2.contract = qualified_stock(Stock("GOOGL"))[0]
        mock_trade2.orderStatus.status = "Cancelled"
        broker._on_order_status(mock_trade2)

        # Verify both processed correctly
        assert order1.status == OrderStatus.FILLED
        assert order2.status == OrderStatus.CANCELLED
        assert len(broker._pending_orders) == 0
        assert (1, 200) in broker._ib_order_map  # Delayed cleanup
        assert (1, 201) not in broker._ib_order_map  # Immediate cleanup

    @pytest.mark.asyncio
    async def test_order_lifecycle_integration(self):
        """Test full order lifecycle: submit → callback → filled."""
        from ml4t.backtest.types import OrderSide, OrderStatus

        mock_ib = MagicMock()
        mock_ib.isConnected = MagicMock(return_value=True)

        # Mock trade returned by placeOrder
        mock_trade = ib_trade(300)
        mock_trade.contract = qualified_stock(Stock("AAPL"))[0]
        mock_ib.qualifyContractsAsync = AsyncMock(side_effect=qualified_stock)
        mock_ib.placeOrder = MagicMock(return_value=mock_trade)

        broker = IBBroker()
        broker.ib = mock_ib
        broker._connected = True

        # Submit order
        order = await broker.submit_order_async(asset="AAPL", quantity=100, side=OrderSide.BUY)

        # Verify order is pending
        assert order.status == OrderStatus.PENDING
        assert len(broker._pending_orders) == 1
        assert (1, 300) in broker._ib_order_map

        # Simulate IB callback for filled order
        mock_trade_callback = ib_trade(300)
        mock_trade_callback.contract = qualified_stock(Stock("AAPL"))[0]
        mock_trade_callback.orderStatus.status = "Filled"
        mock_trade_callback.orderStatus.avgFillPrice = 150.25
        mock_trade_callback.orderStatus.filled = 100

        broker._on_order_status(mock_trade_callback)

        # Verify order was filled
        assert order.status == OrderStatus.FILLED
        assert order.filled_price == 150.25
        assert order.filled_quantity == 100
        assert len(broker._pending_orders) == 0

    def test_memory_leak_prevention_filled_orders(self):
        """Test that filled orders schedule cleanup (memory leak prevention)."""
        from ml4t.backtest.types import Order, OrderSide, OrderStatus, OrderType

        broker = IBBroker()

        # Create order
        order = Order(
            asset="MSFT",
            side=OrderSide.BUY,
            quantity=75,
            order_type=OrderType.MARKET,
            order_id="ML4T-5",
            status=OrderStatus.PENDING,
            created_at=datetime.now(),
        )
        broker._pending_orders["ML4T-5"] = order
        broker._ib_order_map[1, 127] = ("ML4T-5", 0)

        # Mock asyncio.get_event_loop().call_later
        with patch("asyncio.get_event_loop") as mock_get_loop:
            mock_loop = MagicMock()
            mock_get_loop.return_value = mock_loop

            # Create filled trade
            mock_trade = ib_trade(127)
            mock_trade.contract = qualified_stock(Stock("MSFT"))[0]
            mock_trade.orderStatus.status = "Filled"
            mock_trade.orderStatus.avgFillPrice = 300.0
            mock_trade.orderStatus.filled = 75

            broker._on_order_status(mock_trade)

            # Verify call_later was called with 3600 seconds (1 hour)
            mock_loop.call_later.assert_called_once()
            args = mock_loop.call_later.call_args
            assert args[0][0] == 3600  # 1 hour delay

    def test_memory_leak_prevention_cancelled_orders(self):
        """Test that cancelled orders cleanup immediately (no memory leak)."""
        from ml4t.backtest.types import Order, OrderSide, OrderStatus, OrderType

        broker = IBBroker()

        # Create order
        order = Order(
            asset="AMZN",
            side=OrderSide.SELL,
            quantity=20,
            order_type=OrderType.LIMIT,
            limit_price=3500.0,
            order_id="ML4T-6",
            status=OrderStatus.PENDING,
            created_at=datetime.now(),
        )
        broker._pending_orders["ML4T-6"] = order
        broker._ib_order_map[1, 128] = ("ML4T-6", 0)

        # Create cancelled trade
        mock_trade = ib_trade(128)
        mock_trade.contract = qualified_stock(Stock("AMZN"))[0]
        mock_trade.orderStatus.status = "Cancelled"

        broker._on_order_status(mock_trade)

        # Verify immediate cleanup (not scheduled)
        assert order.status == OrderStatus.CANCELLED
        assert (1, 128) not in broker._ib_order_map  # Immediate removal
        assert "ML4T-6" not in broker._pending_orders


class TestOrderCancellation:
    """Test suite for order cancellation (TASK-016)."""

    @pytest.mark.asyncio
    async def test_cancel_order_success(self):
        """Test successful order cancellation."""
        from ml4t.backtest.types import Order, OrderSide, OrderStatus, OrderType

        broker = IBBroker()

        # Create pending order
        order = Order(
            asset="AAPL",
            side=OrderSide.BUY,
            quantity=100,
            order_type=OrderType.MARKET,
            order_id="ML4T-1",
            status=OrderStatus.PENDING,
            created_at=datetime.now(),
        )
        broker._pending_orders["ML4T-1"] = order
        broker._ib_order_map[1, 123] = ("ML4T-1", 0)

        # Mock open trade
        mock_trade = ib_trade(123)
        mock_trade.contract = qualified_stock(Stock("AAPL"))[0]
        mock_ib = MagicMock()
        mock_ib.openTrades = MagicMock(return_value=[mock_trade])
        mock_ib.cancelOrder = MagicMock()
        broker.ib = mock_ib

        # Cancel order
        result = await broker.cancel_order_async("ML4T-1")

        # Verify cancellation requested
        assert result is True
        mock_ib.cancelOrder.assert_called_once_with(mock_trade.order)

    @pytest.mark.asyncio
    async def test_cancel_order_not_found_in_map(self):
        """Test cancelling order not in tracking map returns False."""
        broker = IBBroker()
        broker.ib = MagicMock()

        # Try to cancel non-existent order
        result = await broker.cancel_order_async("ML4T-999")

        # Should return False
        assert result is False

    @pytest.mark.asyncio
    async def test_cancel_order_not_in_open_trades(self):
        """Test cancelling order not in open trades (already filled/cancelled)."""
        broker = IBBroker()

        # Order in map but not in open trades
        broker._ib_order_map[1, 124] = ("ML4T-2", 0)

        # Mock empty open trades
        mock_ib = MagicMock()
        mock_ib.openTrades = MagicMock(return_value=[])
        broker.ib = mock_ib

        # Try to cancel
        result = await broker.cancel_order_async("ML4T-2")

        # Should return False (order not found in open trades)
        assert result is False

    @pytest.mark.asyncio
    async def test_cancel_order_already_filled(self):
        """Test cancelling order that was already filled."""

        broker = IBBroker()

        # Order ML4T-3 was filled (still in tracking map but not in open trades)
        broker._ib_order_map[1, 125] = ("ML4T-3", 0)

        # Not in open trades (filled orders are removed)
        mock_ib = MagicMock()
        mock_ib.openTrades = MagicMock(return_value=[])
        broker.ib = mock_ib

        # Try to cancel
        result = await broker.cancel_order_async("ML4T-3")

        # Should return False
        assert result is False

    @pytest.mark.asyncio
    async def test_cancel_multiple_orders(self):
        """Test cancelling specific order when multiple orders exist."""
        from ml4t.backtest.types import Order, OrderSide, OrderStatus, OrderType

        broker = IBBroker()

        # Create two pending orders
        order1 = Order(
            asset="AAPL",
            side=OrderSide.BUY,
            quantity=100,
            order_type=OrderType.MARKET,
            order_id="ML4T-10",
            status=OrderStatus.PENDING,
            created_at=datetime.now(),
        )
        order2 = Order(
            asset="GOOGL",
            side=OrderSide.SELL,
            quantity=50,
            order_type=OrderType.LIMIT,
            limit_price=2800.0,
            order_id="ML4T-11",
            status=OrderStatus.PENDING,
            created_at=datetime.now(),
        )

        broker._pending_orders["ML4T-10"] = order1
        broker._pending_orders["ML4T-11"] = order2
        broker._ib_order_map[1, 200] = ("ML4T-10", 0)
        broker._ib_order_map[1, 201] = ("ML4T-11", 0)

        # Mock two open trades
        mock_trade1 = ib_trade(200)
        mock_trade1.contract = qualified_stock(Stock("AAPL"))[0]
        mock_trade2 = ib_trade(201)
        mock_trade2.contract = qualified_stock(Stock("GOOGL"))[0]

        mock_ib = MagicMock()
        mock_ib.openTrades = MagicMock(return_value=[mock_trade1, mock_trade2])
        mock_ib.cancelOrder = MagicMock()
        broker.ib = mock_ib

        # Cancel only the second order
        result = await broker.cancel_order_async("ML4T-11")

        # Verify only second order cancelled
        assert result is True
        mock_ib.cancelOrder.assert_called_once_with(mock_trade2.order)

    @pytest.mark.asyncio
    async def test_cancel_order_lifecycle_integration(self):
        """Test full lifecycle: submit → cancel → callback."""
        from ml4t.backtest.types import OrderSide, OrderStatus

        mock_ib = MagicMock()
        mock_ib.isConnected = MagicMock(return_value=True)

        # Mock trade for submission
        mock_trade_submit = ib_trade(300)
        mock_trade_submit.contract = qualified_stock(Stock("TSLA"))[0]
        mock_ib.qualifyContractsAsync = AsyncMock(side_effect=qualified_stock)
        mock_ib.placeOrder = MagicMock(return_value=mock_trade_submit)

        broker = IBBroker()
        broker.ib = mock_ib
        broker._connected = True

        # Submit order
        order = await broker.submit_order_async(asset="TSLA", quantity=25, side=OrderSide.BUY)

        # Verify order is pending
        assert order.status == OrderStatus.PENDING
        assert len(broker._pending_orders) == 1

        # Mock open trades for cancellation
        mock_trade_cancel = ib_trade(300)
        mock_trade_cancel.contract = qualified_stock(Stock("TSLA"))[0]
        mock_ib.openTrades = MagicMock(return_value=[mock_trade_cancel])
        mock_ib.cancelOrder = MagicMock()

        # Cancel order
        result = await broker.cancel_order_async(order.order_id)
        assert result is True

        # Simulate IB callback for cancelled order
        mock_trade_callback = ib_trade(300)
        mock_trade_callback.contract = qualified_stock(Stock("TSLA"))[0]
        mock_trade_callback.orderStatus.status = "Cancelled"

        broker._on_order_status(mock_trade_callback)

        # Verify order was cancelled
        assert order.status == OrderStatus.CANCELLED
        assert len(broker._pending_orders) == 0
        assert (1, 300) not in broker._ib_order_map  # Immediate cleanup

    @pytest.mark.asyncio
    async def test_cancel_order_with_wrong_ib_order_id(self):
        """Test that cancel matches correct IB order ID."""
        broker = IBBroker()

        broker._pending_orders["ML4T-2"] = Order(
            asset="AAPL",
            side=OrderSide.BUY,
            quantity=1,
            order_type=OrderType.MARKET,
            order_id="ML4T-2",
        )
        # Multiple orders in tracking map
        broker._ib_order_map[1, 100] = ("ML4T-1", 0)
        broker._ib_order_map[1, 101] = ("ML4T-2", 0)
        broker._ib_order_map[1, 102] = ("ML4T-3", 0)

        # Mock open trades
        mock_trade1 = ib_trade(100)
        mock_trade2 = ib_trade(101)
        mock_trade2.contract = qualified_stock(Stock("AAPL"))[0]
        mock_trade3 = ib_trade(102)

        mock_ib = MagicMock()
        mock_ib.openTrades = MagicMock(return_value=[mock_trade1, mock_trade2, mock_trade3])
        mock_ib.cancelOrder = MagicMock()
        broker.ib = mock_ib

        # Cancel ML4T-2 specifically
        result = await broker.cancel_order_async("ML4T-2")

        # Verify correct order cancelled (IB order ID 101)
        assert result is True
        mock_ib.cancelOrder.assert_called_once()
        cancelled_order = mock_ib.cancelOrder.call_args[0][0]
        assert cancelled_order.orderId == 101

    @pytest.mark.asyncio
    async def test_cancel_order_returns_false_gracefully(self):
        """Test cancel_order returns False without raising on edge cases."""
        broker = IBBroker()
        mock_ib = MagicMock()
        mock_ib.openTrades = MagicMock(return_value=[])
        broker.ib = mock_ib

        # Should not raise, just return False
        result1 = await broker.cancel_order_async("NONEXISTENT")
        assert result1 is False

        # Add to map but not in open trades
        broker._ib_order_map[1, 999] = ("ML4T-999", 0)
        result2 = await broker.cancel_order_async("ML4T-999")
        assert result2 is False

    @pytest.mark.asyncio
    async def test_close_position_uses_cancel(self):
        """Test that close_position_async uses cancel_order if order submitted."""
        from ml4t.backtest.types import OrderSide, Position

        mock_ib = MagicMock()
        mock_ib.isConnected = MagicMock(return_value=True)

        # Mock trade for submission
        mock_trade = ib_trade(400)
        mock_ib.qualifyContractsAsync = AsyncMock(side_effect=qualified_stock)
        mock_ib.placeOrder = MagicMock(return_value=mock_trade)

        broker = IBBroker()
        broker.ib = mock_ib
        broker._connected = True

        # Create a long position
        broker._positions["MSFT"] = Position(
            asset="MSFT", quantity=100, entry_price=300.0, entry_time=datetime.now()
        )

        # Close position (submits SELL order)
        order = await broker.close_position_async("MSFT")

        # Verify order submitted
        assert order is not None
        assert order.side == OrderSide.SELL
        assert order.quantity == 100


@pytest.mark.asyncio
async def test_ib_foreign_account_cannot_overwrite_stock_or_receive_order(monkeypatch):
    broker = IBBroker(account="DU1")
    broker.ib.positionEvent += broker._on_position
    stock = Stock("AAPL", "SMART", "USD", conId=123)
    broker.ib.wrapper.position("DU1", stock, 100, 190)
    broker.ib.wrapper.position("DU2", stock, 80, 202)
    assert (await broker.get_positions_async())["AAPL"].quantity == 100
    broker._connected = True
    broker.ib.client._apiReady = True
    broker.ib.wrapper.clientId = 1
    broker.ib.client._reqIdSeq = 1
    place = MagicMock()
    monkeypatch.setattr(broker.ib.client, "placeOrder", place)
    await broker.submit_order_async("AAPL", 1)
    _, contract, order = place.call_args.args
    assert order.account == "DU1"
    assert contract.conId == 123


@pytest.mark.asyncio
@pytest.mark.parametrize("collision", ["expiry", "option", "currency", "stock"])
async def test_ib_ambiguous_position_invalidates_inventory_before_routing(collision):
    from ib_async import Future, Option

    broker = IBBroker(account="DU1")
    broker._connected = True
    broker.ib.client._apiReady = True
    broker.ib.positionEvent += broker._on_position
    broker.ib.wrapper.position("DU1", Stock("ES", "SMART", "USD", conId=1), 100, 190)
    contract = {
        "expiry": Future("ES", "202703", "CME", currency="USD", conId=2),
        "option": Option("ES", "20270115", 210, "C", "SMART", currency="USD", conId=3),
        "currency": Stock("ES", "TSE", "CAD", conId=4),
        "stock": Stock("ES", "SMART", "USD", conId=5),
    }[collision]
    broker.ib.wrapper.position("DU1", contract, 2, 350)
    with pytest.raises(RuntimeError, match="contract"):
        await broker.get_positions_async()
    with pytest.raises(RuntimeError):
        _ = broker.positions
    with pytest.raises(RuntimeError):
        await broker.submit_order_async("ES", 1)
    assert not broker.ib.openTrades()


@pytest.mark.asyncio
async def test_ib_open_orders_exclude_foreign_account_and_reject_futures(monkeypatch):
    from ib_async import Future, MarketOrder, Trade

    broker = IBBroker(account="DU1")
    trade = Trade(
        Future("ES", "202703", "CME", currency="USD", conId=2),
        MarketOrder("BUY", 1, account="DU2", orderId=10),
    )
    trade.orderStatus.status = "Submitted"
    monkeypatch.setattr(broker.ib, "openTrades", lambda: [trade])
    await broker._sync_orders()
    assert await broker.get_pending_orders_async() == []
    trade.order.account = "DU1"
    with pytest.raises(RuntimeError, match="contract"):
        await broker._sync_orders()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "matches",
    [
        [None],
        [],
        [Stock("OTHER", "SMART", "USD", conId=12)],
        [Stock("ES", "SMART", "USD", conId=12), Stock("ES", "SMART", "USD", conId=13)],
    ],
)
async def test_unresolved_stock_cannot_reach_ib(monkeypatch, matches):
    broker = IBBroker(account="DU1")
    broker._connected = True
    broker.ib.client._apiReady = True
    broker.ib.wrapper.clientId = 1
    broker.ib.client._reqIdSeq = 1
    place = MagicMock()
    monkeypatch.setattr(broker.ib.client, "placeOrder", place)
    monkeypatch.setattr(broker.ib, "qualifyContractsAsync", AsyncMock(return_value=matches))
    with pytest.raises(ValueError, match="contract"):
        await broker.submit_order_async("ES", 1)
    place.assert_not_called()
    assert not broker.pending_orders


@pytest.mark.asyncio
async def test_ib_status_for_another_contract_cannot_fill_or_cancel_tracked_stock(monkeypatch):
    from ib_async import Future, MarketOrder, Trade

    broker = IBBroker(account="DU1")
    trade = Trade(
        Stock("ES", "SMART", "USD", conId=1), MarketOrder("BUY", 1, account="DU1", orderId=10)
    )
    trade.orderStatus.status = "Submitted"
    monkeypatch.setattr(broker.ib, "openTrades", lambda: [trade])
    cancel = MagicMock()
    monkeypatch.setattr(broker.ib, "cancelOrder", cancel)
    await broker._sync_orders()
    tracked = broker.pending_orders[0]
    trade.contract = Future("ES", "202703", "CME", currency="USD", conId=2)
    trade.orderStatus.status = "Filled"
    trade.orderStatus.filled = 1
    trade.orderStatus.avgFillPrice = 5000
    broker._on_order_status(trade)
    assert tracked.status == OrderStatus.PENDING
    with pytest.raises(RuntimeError, match="contract"):
        await broker.get_pending_orders_async()
    with pytest.raises(RuntimeError, match="contract"):
        await broker.cancel_order_async(tracked.order_id)
    cancel.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("terms", [{"secType": "FUT"}, {"account": "DU2"}, {"contract": None}])
async def test_ib_cannot_silently_ignore_routing_overrides(monkeypatch, terms):
    broker = IBBroker(account="DU1")
    broker._connected = True
    broker.ib.client._apiReady = True
    broker.ib.wrapper.clientId = 1
    broker.ib.client._reqIdSeq = 1
    place = MagicMock()
    monkeypatch.setattr(broker.ib.client, "placeOrder", place)
    monkeypatch.setattr(broker.ib, "qualifyContractsAsync", AsyncMock(side_effect=qualified_stock))
    with pytest.raises(ValueError, match="USD stock"):
        await broker.submit_order_async("AAPL", 1, **terms)
    place.assert_not_called()


def open_stock(broker, client, permanent, number=27, quantity=2):
    from ib_async import MarketOrder, OrderState

    broker.ib.wrapper.openOrder(
        number,
        Stock("AAPL", "SMART", "USD", conId=123),
        MarketOrder(
            "BUY", quantity, account="DU1", orderId=number, clientId=client, permId=permanent
        ),
        OrderState(status="Submitted"),
    )


@pytest.mark.asyncio
async def test_other_client_fill_cannot_clear_still_open_order():
    broker = IBBroker(account="DU1")
    broker.ib.orderStatusEvent += broker._on_order_status
    open_stock(broker, 1, 101)
    await broker._sync_orders()
    (first,) = await broker.get_pending_orders_async()
    open_stock(broker, 2, 102)
    wrapper = broker.ib.wrapper
    wrapper.orderStatus(27, "Filled", 2, 0, 190, 102, 0, 190, 2, "")
    assert [t.order.clientId for t in broker.ib.openTrades()] == [1]
    assert await broker.get_pending_orders_async() == [first]
    assert first.filled_quantity == 0


@pytest.mark.asyncio
async def test_two_clients_restore_partial_fills_and_cancel_only_the_owned_order(monkeypatch):
    broker = IBBroker(account="DU1", client_id=1)
    broker.ib.orderStatusEvent += broker._on_order_status
    open_stock(broker, 2, 102, quantity=3)
    open_stock(broker, 1, 101)
    wrapper = broker.ib.wrapper
    wrapper.orderStatus(27, "Submitted", 1, 1, 180, 101, 0, 180, 1, "")
    await broker._sync_orders()
    other, ours = await broker.get_pending_orders_async()
    assert ours.filled_quantity == 1
    assert ours.filled_price == 180
    for filled in (1, 0):
        wrapper.orderStatus(27, "Submitted", filled, 2 - filled, 180, 101, 0, 180, 1, "")
    assert ours.filled_quantity == 1
    assert other.filled_quantity == 0
    cancel = MagicMock()
    monkeypatch.setattr(broker.ib.client, "cancelOrder", cancel)
    assert not await broker.cancel_order_async(other.order_id)
    cancel.assert_not_called()
    assert await broker.cancel_order_async(ours.order_id)
    cancel.assert_called_once()
    assert wrapper.trades[1, 27].orderStatus.status == "PendingCancel"
    assert wrapper.trades[2, 27].orderStatus.status == "Submitted"
    wrapper.orderStatus(27, "Cancelled", 1, 1, 180, 101, 0, 180, 1, "")
    assert await broker.get_pending_orders_async() == [other]


@pytest.mark.asyncio
async def test_manual_orders_share_zero_number_without_sharing_fills(monkeypatch):
    broker = IBBroker(account="DU1", client_id=0)
    broker.ib.orderStatusEvent += broker._on_order_status
    open_stock(broker, 0, 101, 0)
    open_stock(broker, 0, 102, 0)
    await broker._sync_orders()
    first, second = await broker.get_pending_orders_async()
    cancel = MagicMock()
    monkeypatch.setattr(broker.ib.client, "cancelOrder", cancel)
    assert not await broker.cancel_order_async(first.order_id)
    cancel.assert_not_called()
    broker.ib.wrapper.orderStatus(0, "Filled", 2, 0, 190, 102, 0, 190, 0, "")
    assert second.status == OrderStatus.FILLED
    assert await broker.get_pending_orders_async() == [first]


@pytest.mark.asyncio
async def test_permanent_id_conflict_invalidates_snapshot_without_consuming_fill():
    broker = IBBroker(account="DU1")
    broker.ib.orderStatusEvent += broker._on_order_status
    open_stock(broker, 1, 101)
    await broker._sync_orders()
    (first,) = await broker.get_pending_orders_async()
    broker.ib.wrapper.orderStatus(27, "Filled", 2, 0, 190, 999, 0, 190, 1, "")
    with pytest.raises(RuntimeError, match="identity"):
        await broker.get_pending_orders_async()
    assert first.filled_quantity == 0
    assert first.status == OrderStatus.PENDING


@pytest.mark.asyncio
async def test_missing_manual_identity_cannot_partially_replace_snapshot():
    broker = IBBroker(account="DU1")
    open_stock(broker, 1, 101)
    await broker._sync_orders()
    original = await broker.get_pending_orders_async()
    open_stock(broker, 0, 0, 0)
    with pytest.raises(RuntimeError, match="identity"):
        await broker._sync_orders()
    assert list(broker._pending_orders.values()) == original


@pytest.mark.asyncio
async def test_foreign_client_order_cannot_cancel_local_order_with_same_number(monkeypatch):
    broker = IBBroker(account="DU1", client_id=1)
    open_stock(broker, 2, 102)
    await broker._sync_orders()
    (foreign,) = await broker.get_pending_orders_async()
    open_stock(broker, 1, 101)
    cancel = MagicMock()
    monkeypatch.setattr(broker.ib.client, "cancelOrder", cancel)
    assert not await broker.cancel_order_async(foreign.order_id)
    cancel.assert_not_called()


@pytest.mark.asyncio
async def test_submission_learns_permanent_id_before_reused_number_can_cancel(monkeypatch):
    broker = IBBroker(account="DU1", client_id=1)
    broker._connected = True
    broker.ib.client._apiReady = True
    broker.ib.wrapper.clientId = 1
    broker.ib.client._reqIdSeq = 27
    broker.ib.orderStatusEvent += broker._on_order_status
    monkeypatch.setattr(broker.ib.client, "placeOrder", MagicMock())
    monkeypatch.setattr(broker.ib, "qualifyContractsAsync", AsyncMock(side_effect=qualified_stock))
    order = await broker.submit_order_async("AAPL", 2)
    broker.ib.wrapper.orderStatus(27, "Submitted", 0, 2, 0, 101, 0, 0, 1, "")
    broker.ib.wrapper.orderStatus(27, "Cancelled", 0, 2, 0, 102, 0, 0, 1, "")
    with pytest.raises(RuntimeError, match="identity"):
        await broker.get_pending_orders_async()
    assert order.status == OrderStatus.PENDING
