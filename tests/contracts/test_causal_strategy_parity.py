from __future__ import annotations

import asyncio
import json
from dataclasses import dataclass, field, replace
from datetime import UTC, date, datetime
from typing import Any

import polars as pl
import pytest
from ml4t.backtest import (
    BacktestConfig,
    DataFeed,
    Engine,
    StopLoss,
    Strategy,
)
from ml4t.backtest import callback_trace as backtest_callback_trace
from ml4t.backtest.config import DataFrequency
from ml4t.backtest.execution import RebalanceSchedule
from ml4t.backtest.strategies import LongShortStrategy
from ml4t.specs import (
    AssetTarget,
    BarLabel,
    CanonicalTargetIntent,
    ExecutionBehavior,
    ExecutionPolicy,
    FeedSpec,
    HistoricalStrategyCompatibilityError,
    IntentReason,
    LifecyclePhase,
    ResidualPolicy,
    RoundingPolicy,
    TargetMeasure,
    TimestampSemantics,
)

from ml4t.live import (
    LiveEngine,
    LiveRiskConfig,
    SafeBroker,
    UnsupportedLiveCapabilityError,
    default_live_execution_policy,
)
from ml4t.live import (
    callback_trace as live_callback_trace,
)


@dataclass
class StrategyTrace:
    callbacks: list[str] = field(default_factory=list)
    observations: list[dict[str, Any]] = field(default_factory=list)


class ContractStrategy(Strategy):
    """One strategy source used without runtime branches by both real engines."""

    def __init__(
        self,
        trace: StrategyTrace,
        initial_target: CanonicalTargetIntent,
        scheduled_target: CanonicalTargetIntent | None = None,
    ) -> None:
        self.trace = trace
        self.initial_target = initial_target
        self.scheduled_target = scheduled_target

    def on_start(self, broker) -> None:
        self.trace.callbacks.append("on_start")

    def on_prepare(self, broker, config=None) -> None:
        self.trace.callbacks.append("on_prepare")
        rules = StopLoss(0.05) if self.initial_target.position_rule_policy_id is not None else None
        broker.register_target_intent(self.initial_target, position_rules=rules)

    def on_data(self, timestamp, data, context, broker) -> None:
        self.trace.callbacks.append("on_data")
        self.trace.observations.append(
            {
                "timestamp": _utc(timestamp).isoformat(),
                "fields": tuple(sorted(data["SPY"])),
                "position": (
                    broker.get_position("SPY").quantity
                    if broker.get_position("SPY") is not None
                    else 0.0
                ),
                "pending": tuple(
                    (order.asset, order.side.value, order.quantity, order.order_type.value)
                    for order in broker.get_pending_orders("SPY")
                ),
                "target_ids": tuple(intent.intent_id for intent in broker.get_target_intents()),
            }
        )
        if self.scheduled_target is not None and timestamp.date() == date(2026, 8, 10):
            broker.register_target_intent(self.scheduled_target)

    def on_end(self, broker) -> None:
        self.trace.callbacks.append("on_end")


class DeterministicLiveBroker:
    def __init__(self) -> None:
        self._connected = False
        self._positions = {}
        self._pending_orders = []
        self.connect_calls = 0

    @property
    def positions(self):
        return dict(self._positions)

    @property
    def pending_orders(self):
        return list(self._pending_orders)

    @property
    def is_connected(self) -> bool:
        return self._connected

    @property
    def execution_capabilities(self) -> frozenset[str]:
        return frozenset()

    async def connect(self) -> None:
        self.connect_calls += 1
        self._connected = True

    async def disconnect(self) -> None:
        self._connected = False

    async def is_connected_async(self) -> bool:
        return self._connected

    async def get_positions_async(self):
        return self.positions

    async def get_pending_orders_async(self, asset: str | None = None):
        if asset is None:
            return self.pending_orders
        return [order for order in self._pending_orders if order.asset == asset]

    async def get_position_async(self, asset: str):
        return self._positions.get(asset)

    def get_position(self, asset: str):
        return self._positions.get(asset)

    async def get_account_value_async(self) -> float:
        return 100_000.0

    async def get_cash_async(self) -> float:
        return 100_000.0

    async def submit_order_async(self, *args, **kwargs):
        raise AssertionError("shadow execution must not submit to the venue")

    async def cancel_order_async(self, order_id: str) -> bool:
        return False

    async def replace_order_async(self, order_id: str, **kwargs):
        raise AssertionError("contract fixture does not replace orders")

    async def close_position_async(self, asset: str):
        return None


class DeterministicLiveFeed:
    def __init__(
        self,
        events: list[tuple[datetime, dict[str, dict[str, float]], dict]],
        *,
        feed_spec: FeedSpec | None = None,
    ) -> None:
        self.feed_spec = feed_spec
        self._events = [
            (
                timestamp,
                {
                    asset: {
                        **values,
                        "price": values["close"],
                        "signals": values.get("signals", {}),
                    }
                    for asset, values in data.items()
                },
                context,
            )
            for timestamp, data, context in events
        ]
        self._running = False

    async def start(self) -> None:
        self._running = True

    def stop(self) -> None:
        self._running = False

    def __aiter__(self):
        return self

    async def __anext__(self):
        if not self._running or not self._events:
            raise StopAsyncIteration
        await asyncio.sleep(0)
        return self._events.pop(0)


@dataclass
class EngineEvidence:
    callback_trace: tuple[tuple[str, str, datetime | None], ...]
    strategy_trace: StrategyTrace
    policy: dict[str, Any]
    targets: tuple[dict[str, Any], ...]
    children: tuple[dict[str, Any], ...]
    reconciliations: tuple[dict[str, Any], ...]
    exit_reason: str | None


def target_intent(
    *,
    intent_id: str = "initial-portfolio",
    session: date = date(2026, 8, 10),
    decision_time: datetime = datetime(2026, 8, 9, 20, tzinfo=UTC),
    weight: float = 0.5,
    position_rule_policy_id: str | None = "stop-5",
) -> CanonicalTargetIntent:
    return CanonicalTargetIntent(
        intent_id=intent_id,
        decision_time=decision_time,
        information_cutoff=decision_time,
        effective_session=session,
        effective_phase=LifecyclePhase.PRE_OPEN,
        targets=(AssetTarget("SPY", TargetMeasure.WEIGHT, weight),),
        idempotency_key=f"{intent_id}-key",
        measure=TargetMeasure.WEIGHT,
        cash_buffer=0.0,
        rounding=RoundingPolicy.TOWARD_ZERO,
        residual=ResidualPolicy.KEEP_CASH,
        reason=IntentReason.REBALANCE,
        position_rule_policy_id=position_rule_policy_id,
    )


def market_events() -> list[tuple[datetime, dict[str, dict[str, float]], dict]]:
    return [
        (
            datetime(2026, 8, 10, 13, 30, tzinfo=UTC),
            {
                "SPY": {
                    "open": 100.0,
                    "high": 100.0,
                    "low": 100.0,
                    "close": 100.0,
                    "volume": 1_000_000.0,
                }
            },
            {},
        ),
        (
            datetime(2026, 8, 11, 13, 30, tzinfo=UTC),
            {
                "SPY": {
                    "open": 100.0,
                    "high": 101.0,
                    "low": 94.0,
                    "close": 94.0,
                    "volume": 1_000_000.0,
                }
            },
            {},
        ),
    ]


def backtest_feed(
    events: list[tuple[datetime, dict[str, dict[str, float]], dict]],
    *,
    feed_spec: FeedSpec | None = None,
) -> DataFeed:
    records = [
        {"timestamp": timestamp, "asset": asset, **values}
        for timestamp, data, _ in events
        for asset, values in data.items()
    ]
    return DataFeed(prices_df=pl.DataFrame(records), feed_spec=feed_spec)


def policy() -> ExecutionPolicy:
    return replace(
        default_live_execution_policy(opening_auction=ExecutionBehavior.CLIENT),
        policy_id="cross-engine-contract-v1",
    )


def _normalized_reconciliation(record) -> dict[str, Any]:
    value = record.to_dict()
    del value["order_id"]
    return value


def _utc(value: datetime) -> datetime:
    if value.tzinfo is None:
        return value.replace(tzinfo=UTC)
    return value.astimezone(UTC)


def run_backtest(
    strategy: Strategy,
    events: list[tuple[datetime, dict[str, dict[str, float]], dict]],
    execution_policy: ExecutionPolicy,
    *,
    feed_spec: FeedSpec | None = None,
) -> EngineEvidence:
    engine = Engine(
        backtest_feed(events, feed_spec=feed_spec),
        strategy,
        replace(BacktestConfig(), retain_lifecycle_history=True),
        execution_policy=execution_policy,
    )
    result = engine.run()
    reconciliations = engine.broker.get_intent_reconciliations()
    return EngineEvidence(
        callback_trace=tuple(
            (phase, callback, _utc(timestamp) if timestamp is not None else None)
            for phase, callback, timestamp in backtest_callback_trace(
                engine.lifecycle_dispatcher.invocations
            )
        ),
        strategy_trace=strategy.trace,
        policy=engine.execution_policy.to_dict(),
        targets=tuple(intent.to_dict() for intent in engine.broker.get_target_intents()),
        children=tuple(child.to_dict() for child in engine.broker.get_child_order_intents()),
        reconciliations=tuple(_normalized_reconciliation(record) for record in reconciliations),
        exit_reason=result.fills[-1].exit_reason if len(result.fills) > 1 else None,
    )


async def run_live(
    strategy: Strategy,
    events: list[tuple[datetime, dict[str, dict[str, float]], dict]],
    execution_policy: ExecutionPolicy,
    tmp_path,
    *,
    feed_spec: FeedSpec | None = None,
) -> EngineEvidence:
    raw = DeterministicLiveBroker()
    safe = SafeBroker(
        raw,
        LiveRiskConfig(
            shadow_mode=True,
            max_position_value=200_000.0,
            max_order_value=200_000.0,
            max_position_shares=10_000,
            max_order_shares=10_000,
            dedup_window_seconds=0.0,
            state_file=str(tmp_path / "cross-engine-state.json"),
        ),
    )
    engine = LiveEngine(
        strategy,
        safe,
        DeterministicLiveFeed(events, feed_spec=feed_spec),
        execution_policy=execution_policy,
    )
    await engine.connect()
    await engine.run()
    reconciliations = engine.strategy_runtime.reconciliations
    states = engine.strategy_runtime.position_rule_states
    return EngineEvidence(
        callback_trace=live_callback_trace(engine.lifecycle_dispatcher.invocations),
        strategy_trace=strategy.trace,
        policy=engine.execution_policy.to_dict(),
        targets=tuple(intent.to_dict() for intent in engine.strategy_runtime.targets),
        children=tuple(child.to_dict() for child in engine.strategy_runtime.children),
        reconciliations=tuple(_normalized_reconciliation(record) for record in reconciliations),
        exit_reason=states[-1].exit_reason.value if states else None,
    )


@pytest.mark.asyncio
async def test_largest_remainder_cannot_silently_fall_back_to_keep_cash(tmp_path) -> None:
    intent = replace(
        target_intent(position_rule_policy_id=None),
        targets=(
            AssetTarget("SPY", TargetMeasure.WEIGHT, 0.1007),
            AssetTarget("QQQ", TargetMeasure.WEIGHT, 0.1005),
        ),
        residual=ResidualPolicy.LARGEST_REMAINDER,
    )
    events = market_events()
    for _, data, _ in events:
        data["QQQ"] = data["SPY"].copy()
    backtest = run_backtest(ContractStrategy(StrategyTrace(), intent), events, policy())
    assert {c["asset"]: c["quantity"] for c in backtest.children} == {"SPY": 101, "QQQ": 100}
    with pytest.raises(UnsupportedLiveCapabilityError, match="largest_remainder"):
        await run_live(ContractStrategy(StrategyTrace(), intent), events, policy(), tmp_path)


@pytest.mark.asyncio
async def test_same_strategy_matches_lifecycle_target_rule_and_reconciliation_contract(
    tmp_path,
) -> None:
    events = market_events()
    execution_policy = policy()
    backtest_trace = StrategyTrace()
    live_trace = StrategyTrace()

    backtest = run_backtest(
        ContractStrategy(backtest_trace, target_intent()),
        events,
        execution_policy,
    )
    live = await run_live(
        ContractStrategy(live_trace, target_intent()),
        events,
        execution_policy,
        tmp_path,
    )

    assert live.callback_trace == backtest.callback_trace
    assert live.strategy_trace == backtest.strategy_trace
    assert live.policy == backtest.policy
    assert live.targets == backtest.targets
    assert live.children == backtest.children
    assert live.reconciliations == backtest.reconciliations
    assert live.exit_reason == backtest.exit_reason == "stop_loss"


@pytest.mark.asyncio
async def test_overnight_same_session_target_is_rejected_before_persisting_or_submitting(
    tmp_path,
) -> None:
    spec = FeedSpec(
        time_contract_version=2,
        calendar="CME_Equity",
        timezone="UTC",
        data_frequency=DataFrequency.HOURLY,
        timestamp_semantics=TimestampSemantics.EVENT_TIME,
    )
    timestamp = datetime(2025, 7, 6, 23, 30, tzinfo=UTC)
    events = [(timestamp, market_events()[0][1], {})]
    late = target_intent(
        session=date(2025, 7, 7), decision_time=timestamp, position_rule_policy_id=None
    )

    class LateOvernightStrategy(Strategy):
        def on_data(self, timestamp, data, context, broker) -> None:
            broker.register_target_intent(late)

    backtest = Engine(
        backtest_feed(events, feed_spec=spec), LateOvernightStrategy(), execution_policy=policy()
    )
    with pytest.raises(Exception, match="market_event|future effective session"):
        backtest.run()
    assert not backtest.broker.orders
    assert not backtest.broker.get_target_intents()

    raw = DeterministicLiveBroker()
    safe = SafeBroker(
        raw,
        LiveRiskConfig(shadow_mode=True, state_file=str(tmp_path / "late-overnight-state.json")),
    )
    live = LiveEngine(
        LateOvernightStrategy(),
        safe,
        DeterministicLiveFeed(events, feed_spec=spec),
        execution_policy=policy(),
    )
    await live.connect()
    with pytest.raises(Exception, match="future effective session"):
        await live.run()
    assert not live.strategy_runtime.targets
    assert not safe.positions


@pytest.mark.asyncio
async def test_scheduled_target_matches_when_observable_state_is_equivalent(tmp_path) -> None:
    events = market_events()
    execution_policy = policy()
    initial = target_intent(weight=0.0, position_rule_policy_id=None)
    scheduled = target_intent(
        intent_id="scheduled",
        session=date(2026, 8, 11),
        decision_time=datetime(2026, 8, 10, 13, 29, tzinfo=UTC),
        position_rule_policy_id=None,
    )
    backtest_trace = StrategyTrace()
    live_trace = StrategyTrace()

    backtest = run_backtest(
        ContractStrategy(backtest_trace, initial, scheduled),
        events,
        execution_policy,
    )
    live = await run_live(
        ContractStrategy(live_trace, initial, scheduled),
        events,
        execution_policy,
        tmp_path,
    )

    assert live.targets == backtest.targets
    assert live.children == backtest.children
    assert live.strategy_trace.observations == backtest.strategy_trace.observations


@pytest.mark.asyncio
@pytest.mark.parametrize("symbol", ["spy", " spy "])
async def test_lowercase_close_reduces_the_position_created_by_the_strategy(
    tmp_path, symbol
) -> None:
    class CloseStrategy(Strategy):
        def __init__(self):
            self.observations = []

        def on_data(self, timestamp, data, context, broker):
            if not self.observations:
                broker.submit_order(symbol, 1)
                self.observations.append(broker.get_position("SPY").quantity)
            else:
                position = broker.get_position(symbol)
                self.observations.append(None if position is None else position.quantity)
                broker.close_position(symbol)

    safe = SafeBroker(
        DeterministicLiveBroker(),
        LiveRiskConfig(execution_mode="shadow", state_file=str(tmp_path / "state.json")),
    )
    strategy = CloseStrategy()
    engine = LiveEngine(strategy, safe, DeterministicLiveFeed(market_events()))
    await engine.connect()
    await engine.run()

    assert strategy.observations == [1, 1]
    assert safe.positions == {}


@pytest.mark.asyncio
async def test_shadow_order_identities_do_not_collide_within_ticks_or_after_restart(
    tmp_path, monkeypatch
) -> None:
    monkeypatch.setattr("ml4t.live.safety.time.time", lambda: 1_700_000_000.0)
    orders = []

    class SubmitStrategy(Strategy):
        def on_data(self, timestamp, data, context, broker):
            orders.append(broker.submit_order("SPY", 1))
            orders.append(broker.submit_order("SPY", 1))
            orders.append(broker.close_position("SPY"))

    for _ in range(2):
        safe = SafeBroker(
            DeterministicLiveBroker(),
            LiveRiskConfig(
                execution_mode="shadow",
                dedup_window_seconds=0,
                state_file=str(tmp_path / "state.json"),
            ),
        )
        engine = LiveEngine(SubmitStrategy(), safe, DeterministicLiveFeed(market_events()[:1]))
        await engine.connect()
        await engine.run()
        assert safe.positions == {}

    assert len(orders) == 6
    assert len({order.order_id for order in orders}) == 6


@pytest.mark.asyncio
async def test_late_same_session_target_is_rejected_without_submission_in_both_engines(
    tmp_path,
) -> None:
    late = target_intent(decision_time=datetime(2026, 8, 10, 13, 29, tzinfo=UTC))

    class LateStrategy(Strategy):
        def on_data(self, timestamp, data, context, broker) -> None:
            broker.register_target_intent(late, position_rules=StopLoss(0.05))

    backtest = Engine(backtest_feed(market_events()[:1]), LateStrategy(), execution_policy=policy())
    with pytest.raises(Exception, match="market_event|future effective session"):
        backtest.run()
    assert backtest.broker.orders == []
    assert backtest.broker.get_target_intents() == ()

    raw = DeterministicLiveBroker()
    safe = SafeBroker(
        raw,
        LiveRiskConfig(shadow_mode=True, state_file=str(tmp_path / "late-state.json")),
    )
    live = LiveEngine(
        LateStrategy(),
        safe,
        DeterministicLiveFeed(market_events()[:1]),
        execution_policy=policy(),
    )
    await live.connect()
    with pytest.raises(Exception, match="future effective session"):
        await live.run()
    assert live.strategy_runtime.targets == ()
    assert safe.positions == {}


def test_unsupported_native_policy_and_historical_strategy_fail_before_live_connection() -> None:
    raw = DeterministicLiveBroker()
    native_policy = replace(policy(), opening_auction=ExecutionBehavior.BROKER_NATIVE)
    with pytest.raises(UnsupportedLiveCapabilityError, match="opening_auction"):
        LiveEngine(
            ContractStrategy(StrategyTrace(), target_intent()),
            raw,
            DeterministicLiveFeed([]),
            execution_policy=native_policy,
        )
    assert raw.connect_calls == 0

    def historical_prepare(self, broker, timestamps, config=None) -> None:
        return None

    def historical_data(self, timestamp, data, context, broker) -> None:
        return None

    historical_strategy_type = type(
        "HistoricalStrategy",
        (Strategy,),
        {"on_prepare": historical_prepare, "on_data": historical_data},
    )

    with pytest.raises(HistoricalStrategyCompatibilityError, match="on_prepare"):
        LiveEngine(historical_strategy_type(), raw, DeterministicLiveFeed([]))
    assert raw.connect_calls == 0


@pytest.mark.asyncio
async def test_contract_comparator_detects_runtime_branch_fault(tmp_path) -> None:
    class FaultInjectedStrategy(ContractStrategy):
        def on_data(self, timestamp, data, context, broker) -> None:
            super().on_data(timestamp, data, context, broker)
            if type(broker).__name__ == "Broker":
                self.trace.observations[-1]["fault"] = "backtest-only"

    events = market_events()
    execution_policy = policy()
    backtest = run_backtest(
        FaultInjectedStrategy(StrategyTrace(), target_intent()),
        events,
        execution_policy,
    )
    live = await run_live(
        FaultInjectedStrategy(StrategyTrace(), target_intent()),
        events,
        execution_policy,
        tmp_path,
    )

    assert live.strategy_trace != backtest.strategy_trace


@pytest.mark.asyncio
async def test_builtin_schedule_strategy_makes_equal_completed_sequence_decisions(tmp_path) -> None:
    schedule_time = datetime(2026, 8, 10, 20, tzinfo=UTC)

    class ScheduledLongShort(LongShortStrategy):
        signal_column = "signal"
        long_count = 1
        short_count = 1
        position_size = 0.1
        rebalance_schedule = RebalanceSchedule.explicit_timestamps([schedule_time])

        def __init__(self) -> None:
            super().__init__()
            self.decisions: list[tuple[datetime, tuple[str, ...], tuple[str, ...]]] = []

        def rank_assets(self, data):
            long_assets, short_assets = super().rank_assets(data)
            self.decisions.append((schedule_time, tuple(long_assets), tuple(short_assets)))
            return long_assets, short_assets

    events = [
        (
            schedule_time,
            {
                "AAA": {
                    "open": 100.0,
                    "high": 101.0,
                    "low": 99.0,
                    "close": 100.0,
                    "volume": 1_000_000.0,
                    "signals": {"signal": 1.0},
                },
                "BBB": {
                    "open": 100.0,
                    "high": 101.0,
                    "low": 99.0,
                    "close": 100.0,
                    "volume": 1_000_000.0,
                    "signals": {"signal": -1.0},
                },
            },
            {},
        )
    ]
    records = [
        {
            "timestamp": timestamp,
            "asset": asset,
            **{name: value for name, value in values.items() if name != "signals"},
        }
        for timestamp, data, _ in events
        for asset, values in data.items()
    ]
    signals = [
        {
            "timestamp": timestamp,
            "asset": asset,
            **values["signals"],
        }
        for timestamp, data, _ in events
        for asset, values in data.items()
    ]
    backtest_strategy = ScheduledLongShort()
    Engine(
        DataFeed(prices_df=pl.DataFrame(records), signals_df=pl.DataFrame(signals)),
        backtest_strategy,
    ).run()

    live_strategy = ScheduledLongShort()
    raw = DeterministicLiveBroker()
    safe = SafeBroker(
        raw,
        LiveRiskConfig(
            shadow_mode=True,
            max_position_value=200_000.0,
            max_order_value=200_000.0,
            max_position_shares=10_000,
            max_order_shares=10_000,
            dedup_window_seconds=0.0,
            state_file=str(tmp_path / "built-in-schedule-state.json"),
        ),
    )
    live = LiveEngine(
        live_strategy,
        safe,
        DeterministicLiveFeed(events),
        strategy_config=BacktestConfig(),
    )
    await live.connect()
    await live.run()

    assert (
        live_strategy.decisions
        == backtest_strategy.decisions
        == [(schedule_time, ("AAA",), ("BBB",))]
    )


@pytest.mark.parametrize(
    ("calendar", "now", "expected", "boundary"),
    [
        (
            "NYSE",
            datetime(2025, 7, 4, 15, tzinfo=UTC),
            "closed",
            datetime(2025, 7, 7, 13, 30, tzinfo=UTC),
        ),
        (
            "NYSE",
            datetime(2025, 7, 3, 18, tzinfo=UTC),
            "closed",
            datetime(2025, 7, 7, 13, 30, tzinfo=UTC),
        ),
        (
            "HKEX",
            datetime(2025, 7, 7, 4, 30, tzinfo=UTC),
            "break",
            datetime(2025, 7, 7, 5, tzinfo=UTC),
        ),
    ],
)
def test_declared_calendar_prevents_false_open_on_holidays_early_closes_and_breaks(
    calendar: str, now: datetime, expected: str, boundary: datetime
) -> None:
    spec = FeedSpec(
        time_contract_version=2,
        calendar=calendar,
        timestamp_semantics=TimestampSemantics.EVENT_TIME,
    )
    feed = DeterministicLiveFeed([], feed_spec=spec)
    engine = LiveEngine(
        ContractStrategy(StrategyTrace(), target_intent()), DeterministicLiveBroker(), feed
    )

    status = engine.runtime_status(now)

    assert status["session_state"] == expected
    assert status["next_session_boundary"] == boundary


@pytest.mark.parametrize("calendar", [None, "CME_Equity", "NYSE"])
def test_serialized_feed_calendar_reaches_causal_strategy_configuration(
    calendar: str | None,
) -> None:
    source = FeedSpec(time_contract_version=2, calendar=calendar, timezone="UTC")
    payload = json.loads(json.dumps(source.to_dict()))
    projected = FeedSpec.from_mapping(payload)
    engine = LiveEngine(
        ContractStrategy(StrategyTrace(), target_intent()),
        DeterministicLiveBroker(),
        DeterministicLiveFeed([], feed_spec=projected),
    )

    assert engine.strategy_config.resolved_calendar == calendar
    assert engine.strategy_config.resolved_feed_spec.time_contract_version == 2
    assert projected.to_dict() == payload


def test_direct_calendar_none_overrides_declared_feed_calendar_without_mutation() -> None:
    spec = FeedSpec(time_contract_version=2, calendar="CME_Equity")
    engine = LiveEngine(
        ContractStrategy(StrategyTrace(), target_intent()),
        DeterministicLiveBroker(),
        DeterministicLiveFeed([], feed_spec=spec),
        calendar=None,
    )

    assert engine.strategy_config.resolved_calendar is None
    assert (
        engine.runtime_status(datetime(2025, 7, 4, 15, tzinfo=UTC))["session_state"] == "continuous"
    )
    assert spec.calendar == "CME_Equity"


def test_unknown_calendar_rejects_before_broker_connection_or_feed_start() -> None:
    raw = DeterministicLiveBroker()
    feed = DeterministicLiveFeed(
        [], feed_spec=FeedSpec(time_contract_version=2, calendar="not-a-market-calendar")
    )

    with pytest.raises(ValueError, match="calendar"):
        LiveEngine(ContractStrategy(StrategyTrace(), target_intent()), raw, feed)

    assert raw.connect_calls == 0
    assert not raw.pending_orders
    assert not feed._running


class OvernightCalendarStrategy(Strategy):
    def __init__(self, trace: StrategyTrace, intent: CanonicalTargetIntent) -> None:
        self.trace = trace
        self.intent = intent

    def on_start(self, broker) -> None:
        self.trace.callbacks.append("on_start")

    def on_prepare(self, broker, config=None) -> None:
        self.trace.callbacks.append("on_prepare")
        self.trace.observations.append({"resolved_calendar": config.resolved_calendar})
        broker.register_target_intent(self.intent)

    def on_data(self, timestamp, data, context, broker) -> None:
        self.trace.callbacks.append("on_data")
        position = broker.get_position("ES")
        self.trace.observations.append(
            {
                "timestamp": _utc(timestamp).isoformat(),
                "quantity": position.quantity if position else 0,
            }
        )

    def on_end(self, broker) -> None:
        self.trace.callbacks.append("on_end")


@pytest.mark.asyncio
async def test_cme_overnight_target_has_the_same_session_and_observable_position(tmp_path) -> None:
    spec = FeedSpec(
        time_contract_version=2,
        calendar="CME_Equity",
        timezone="UTC",
        data_frequency=DataFrequency.HOURLY,
        timestamp_semantics=TimestampSemantics.EVENT_TIME,
    )
    declared = FeedSpec.from_mapping(json.loads(json.dumps(spec.to_dict())))
    prices = {
        "ES": {"open": 100.0, "high": 100.0, "low": 100.0, "close": 100.0, "volume": 1_000_000.0}
    }
    events = [
        (datetime(2025, 7, 6, 22, 0, tzinfo=UTC), prices, {}),
        (datetime(2025, 7, 7, 0, 30, tzinfo=UTC), prices, {}),
    ]
    initial = replace(
        target_intent(
            session=date(2025, 7, 7),
            decision_time=datetime(2025, 7, 6, 20, tzinfo=UTC),
            position_rule_policy_id=None,
        ),
        targets=(AssetTarget("ES", TargetMeasure.WEIGHT, 0.5),),
    )
    backtest = run_backtest(
        OvernightCalendarStrategy(StrategyTrace(), initial), events, policy(), feed_spec=declared
    )
    live = await run_live(
        OvernightCalendarStrategy(StrategyTrace(), initial),
        events,
        policy(),
        tmp_path,
        feed_spec=declared,
    )

    assert backtest.children
    assert live.children == backtest.children
    assert live.targets == backtest.targets
    assert live.callback_trace == backtest.callback_trace
    assert live.strategy_trace == backtest.strategy_trace


@pytest.mark.asyncio
@pytest.mark.parametrize("calendar", ["HKEX", None, "24/7"])
async def test_feed_freshness_excludes_only_declared_calendar_closures(
    monkeypatch, calendar: str | None
) -> None:
    import ml4t.live.engine as engine_module

    loop = asyncio.get_running_loop()
    observed = asyncio.Event()
    clock = [datetime(2025, 7, 7, 4, tzinfo=UTC)]

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return clock[0].astimezone(tz)

    class WaitingFeed:
        feed_spec = FeedSpec(
            time_contract_version=2,
            calendar=calendar,
            timestamp_semantics=TimestampSemantics.BAR_CLOSE,
            bar_label=BarLabel.RIGHT,
        )

        def __init__(self):
            self.queue = asyncio.Queue()

        async def start(self):
            self.queue.put_nowait((clock[0], {"0005.HK": {"close": 100.0}}, {}))

        def stop(self):
            self.queue.put_nowait(None)

        def __aiter__(self):
            return self

        async def __anext__(self):
            item = await self.queue.get()
            if item is None:
                raise StopAsyncIteration
            return item

    class Observer(Strategy):
        def on_data(self, timestamp, data, context, broker):
            loop.call_soon_threadsafe(observed.set)

    monkeypatch.setattr(engine_module, "datetime", Clock)
    engine = LiveEngine(
        Observer(),
        DeterministicLiveBroker(),
        WaitingFeed(),
        feed_silence_seconds=5,
        watchdog_poll_seconds=60,
    )
    await engine.connect()
    task = asyncio.create_task(engine.run())
    try:
        await asyncio.wait_for(observed.wait(), timeout=5)
        clock[0] = datetime(2025, 7, 7, 5, 0, 2, tzinfo=UTC)
        status = engine.runtime_status()
        assert status["health"] == ("ok" if calendar == "HKEX" else "feed_silent")
        assert status["last_bar_age_seconds"] == 3602
        assert status["last_bar_trading_age_seconds"] == (2 if calendar == "HKEX" else 3602)
        clock[0] = datetime(2025, 7, 7, 5, 0, 6, tzinfo=UTC)
        assert engine.runtime_status()["health"] == "feed_silent"
    finally:
        await engine.stop()
        await task


@pytest.mark.parametrize("provider", ["okx", "alpaca"])
def test_actual_crypto_feed_declares_weekend_calendar_to_engine(provider: str) -> None:
    from ml4t.live.feeds import OKXFundingFeed

    feed = OKXFundingFeed(["BTC-USDT-SWAP"]) if provider == "okx" else _offline_alpaca_crypto_feed()
    engine = LiveEngine(
        ContractStrategy(StrategyTrace(), target_intent()), DeterministicLiveBroker(), feed
    )
    status = engine.runtime_status(datetime(2025, 7, 6, 15, tzinfo=UTC))
    assert status["session_state"] == "continuous"
    assert status["calendar"] == "24/7"


def _offline_alpaca_crypto_feed():
    from ml4t.live.feeds import AlpacaDataFeed
    from ml4t.live.feeds.experimental import ExperimentalFeedWarning

    with pytest.warns(ExperimentalFeedWarning):
        return AlpacaDataFeed("offline", "offline", ["BTC/USD"], experimental=True)


@pytest.mark.parametrize("calendar", [None, "CME_Equity"])
def test_aggregated_feed_preserves_the_source_calendar_in_engine_health(calendar):
    from ml4t.live.feeds import BarAggregator

    source = DeterministicLiveFeed(
        [], feed_spec=FeedSpec(time_contract_version=2, calendar=calendar)
    )
    feed = BarAggregator(source)
    engine = LiveEngine(
        ContractStrategy(StrategyTrace(), target_intent()), DeterministicLiveBroker(), feed
    )
    status = engine.runtime_status(datetime(2025, 7, 6, 23, 30, tzinfo=UTC))
    assert status["session_state"] == ("continuous" if calendar is None else "open")
    assert status["calendar"] == calendar


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("calendar", "semantics", "expected_indices"),
    [
        ("NYSE", TimestampSemantics.EVENT_TIME, [1]),
        ("NYSE", TimestampSemantics.BAR_CLOSE, [2]),
        (None, TimestampSemantics.EVENT_TIME, [0, 1, 2, 3]),
    ],
)
async def test_session_enforcement_matches_actual_backtest_at_early_close(
    calendar, semantics, expected_indices
):
    class Observer(Strategy):
        def __init__(self):
            self.timestamps = []

        def on_data(self, timestamp, data, context, broker):
            self.timestamps.append(_utc(timestamp))

    timestamps = [
        datetime(2025, 7, 3, hour, minute, tzinfo=UTC)
        for hour, minute in [(13, 0), (13, 30), (17, 0), (17, 1)]
    ]
    data = {"SPY": {"open": 100.0, "high": 100.0, "low": 100.0, "close": 100.0, "volume": 1000.0}}
    events = [(timestamp, data, {}) for timestamp in timestamps]
    spec = FeedSpec(
        time_contract_version=2,
        calendar=calendar,
        data_frequency=DataFrequency.MINUTE_1,
        timestamp_semantics=semantics,
    )
    backtest = Observer()
    Engine(
        backtest_feed(events, feed_spec=spec), backtest, BacktestConfig(enforce_sessions=True)
    ).run()
    expected = [timestamps[index] for index in expected_indices]
    assert backtest.timestamps == expected
    live = Observer()
    engine = LiveEngine(
        live,
        DeterministicLiveBroker(),
        DeterministicLiveFeed(events, feed_spec=spec),
        strategy_config=BacktestConfig(enforce_sessions=True),
    )
    await engine.connect()
    await engine.run()
    assert live.timestamps == backtest.timestamps


@pytest.mark.parametrize(
    ("clock", "expected"),
    [(datetime(2025, 7, 3, 12), "open"), (datetime(2025, 7, 3, 14), "closed")],
)
def test_status_naive_clock_uses_declared_timezone_across_early_close(clock, expected):
    spec = FeedSpec(time_contract_version=2, calendar="NYSE", timezone="America/New_York")
    engine = LiveEngine(
        ContractStrategy(StrategyTrace(), target_intent()),
        DeterministicLiveBroker(),
        DeterministicLiveFeed([], feed_spec=spec),
    )
    assert engine.runtime_status(clock)["session_state"] == expected


@pytest.mark.parametrize("clock", [datetime(2025, 3, 9, 2, 30), datetime(2025, 11, 2, 1, 30)])
def test_status_rejects_nonexistent_or_ambiguous_local_clock_before_connection(clock):
    raw = DeterministicLiveBroker()
    spec = FeedSpec(time_contract_version=2, calendar="NYSE", timezone="America/New_York")
    engine = LiveEngine(
        ContractStrategy(StrategyTrace(), target_intent()),
        raw,
        DeterministicLiveFeed([], feed_spec=spec),
    )
    with pytest.raises(ValueError, match="ambiguous or nonexistent"):
        engine.runtime_status(clock)
    assert raw.connect_calls == 0


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "semantics", [TimestampSemantics.SESSION_LABEL, TimestampSemantics.EVENT_TIME]
)
async def test_explicit_daily_semantics_match_backtest_across_holiday(semantics):
    class Observer(Strategy):
        def __init__(self):
            self.timestamps = []

        def on_data(self, timestamp, data, context, broker):
            self.timestamps.append(_utc(timestamp))

    timestamps = [datetime(2025, 7, day, tzinfo=UTC) for day in (3, 4, 7)]
    data = {"SPY": {"open": 100.0, "high": 100.0, "low": 100.0, "close": 100.0, "volume": 1000.0}}
    events = [(timestamp, data, {}) for timestamp in timestamps]
    spec = FeedSpec(
        time_contract_version=2,
        calendar="NYSE",
        data_frequency=DataFrequency.DAILY,
        timestamp_semantics=semantics,
    )
    historical = Observer()
    historical_engine = Engine(
        backtest_feed(events, feed_spec=spec), historical, BacktestConfig(enforce_sessions=True)
    )
    if semantics is TimestampSemantics.EVENT_TIME:
        with pytest.warns(UserWarning, match="retained 0 of 3 intraday bars"):
            historical_engine.run()
    else:
        historical_engine.run()
    expected = (
        [timestamps[0], timestamps[2]] if semantics is TimestampSemantics.SESSION_LABEL else []
    )
    assert historical.timestamps == expected
    live = Observer()
    engine = LiveEngine(
        live,
        DeterministicLiveBroker(),
        DeterministicLiveFeed(events, feed_spec=spec),
        strategy_config=BacktestConfig(enforce_sessions=True),
    )
    await engine.connect()
    await engine.run()
    assert live.timestamps == historical.timestamps


@pytest.mark.asyncio
async def test_aggregation_preserves_declared_timezone_for_calendar_free_session_targets(tmp_path):
    from ml4t.live.feeds import BarAggregator

    timestamp = datetime(2025, 7, 6, 19, 30, tzinfo=UTC)
    spec = FeedSpec(
        time_contract_version=2,
        calendar=None,
        timezone="America/New_York",
        session_start_time="17:00",
        data_frequency=DataFrequency.MINUTE_1,
        timestamp_semantics=TimestampSemantics.EVENT_TIME,
    )
    data = {"SPY": {"open": 100.0, "high": 100.0, "low": 100.0, "close": 100.0, "volume": 1000.0}}
    events = [(timestamp, data, {})]
    intent = target_intent(
        session=date(2025, 7, 7), decision_time=timestamp, position_rule_policy_id=None
    )

    class ScheduleNextSession(Strategy):
        def __init__(self):
            self.accepted = []

        def on_data(self, timestamp, data, context, broker):
            self.accepted.append(broker.register_target_intent(intent).intent_id)

    historical = ScheduleNextSession()
    Engine(backtest_feed(events, feed_spec=spec), historical, execution_policy=policy()).run()
    assert historical.accepted == [intent.intent_id]
    for name in ("direct", "aggregated"):
        feed = DeterministicLiveFeed(list(events), feed_spec=spec)
        if name == "aggregated":
            feed = BarAggregator(feed)
        safe = SafeBroker(
            DeterministicLiveBroker(),
            LiveRiskConfig(execution_mode="shadow", state_file=str(tmp_path / f"{name}.json")),
        )
        strategy = ScheduleNextSession()
        engine = LiveEngine(strategy, safe, feed, execution_policy=policy())
        await engine.connect()
        await engine.run()
        assert strategy.accepted == historical.accepted


@pytest.mark.parametrize("asset", ["MESZ26", "MES.c.0", "ES1!"])
async def test_untyped_contract_or_series_never_fills_as_stock(tmp_path, asset):
    intent = replace(
        target_intent(position_rule_policy_id=None),
        targets=(AssetTarget(asset, TargetMeasure.WEIGHT, 0.5),),
    )
    timestamp = market_events()[0][0]
    events = [(timestamp, {asset: {"open": 5000.0, "close": 5000.0}}, {})]

    class Prepare(ContractStrategy):
        def on_data(self, timestamp, data, context, broker):
            pass

    with pytest.raises(UnsupportedLiveCapabilityError, match="stock"):
        await run_live(Prepare(StrategyTrace(), intent), events, policy(), tmp_path)


async def test_oversized_second_child_leaves_no_first_fill_or_interrupted_batch(tmp_path):
    from ml4t.live import LiveStrategyRuntime, RiskLimitError

    safe = SafeBroker(
        DeterministicLiveBroker(),
        LiveRiskConfig(
            execution_mode="shadow", max_order_shares=10, state_file=str(tmp_path / "s")
        ),
    )
    intent = replace(
        target_intent(position_rule_policy_id=None),
        targets=(
            AssetTarget("A", TargetMeasure.WEIGHT, 0.005),
            AssetTarget("B", TargetMeasure.WEIGHT, 0.02),
        ),
    )
    runtime = LiveStrategyRuntime(safe, policy(), intent.lifecycle_version)
    runtime.active_phase = LifecyclePhase.CAUSAL_INITIALIZATION
    runtime.register_target_intent(intent)
    before = safe.load_portable_strategy_state()
    timestamp, data, context = market_events()[0]
    with pytest.raises(RiskLimitError, match="exceeds max 10"):
        await runtime.process_market_event(
            timestamp, dict.fromkeys(("A", "B"), data["SPY"]), context
        )
    assert not safe.positions and await safe.get_cash_async() == 100000
    assert not runtime.children and safe.load_portable_strategy_state() == before
    safe.close_persistence()


def test_catalog_explicitly_requires_shared_sizing(tmp_path, monkeypatch):
    import ml4t.specs as specs

    monkeypatch.delattr(specs, "size_target_orders", raising=False)
    with pytest.raises(ValueError, match="ml4t-specs"):
        SafeBroker(
            DeterministicLiveBroker(),
            LiveRiskConfig(execution_mode="shadow", state_file=str(tmp_path / "s")),
            instrument_catalog={},
        )


@pytest.fixture
def terms():
    import ml4t.specs as specs

    if not hasattr(specs, "BoundTargetIntent"):
        pytest.skip("The locked Specs distribution predates bound targets")
    return specs.InstrumentBinding(
        asset="SPY",
        instrument_id="us-spy",
        instrument_type="equity",
        exchange="ARCX",
        currency="USD",
        multiplier=1,
        tick_size=0.01,
        quantity_increment=1,
        available_at=datetime(2026, 8, 8, tzinfo=UTC),
    )


def _bound_portfolio(*legs, **changes):
    from ml4t.specs import BoundTargetIntent

    intent = replace(
        target_intent(position_rule_policy_id=None),
        targets=tuple(AssetTarget(b.asset, TargetMeasure.WEIGHT, w) for b, w in legs),
        **changes,
    )
    return BoundTargetIntent(intent, tuple(b for b, _ in legs))


def _target_broker(tmp_path, *entries, ib=None, **limits):
    return SafeBroker(
        ib or DeterministicLiveBroker(),
        LiveRiskConfig(
            execution_mode="paper" if ib else "shadow",
            state_file=str(tmp_path / "bound.json"),
            **({"max_order_value": 100000, "max_position_value": 100000} | limits),
        ),
        instrument_catalog={b.asset: b for b in entries},
    )


def _target_runtime(safe, fee_bps=0, semantics=TimestampSemantics.EVENT_TIME, **policy_changes):
    from ml4t.live import LiveStrategyRuntime

    runtime = LiveStrategyRuntime(
        safe,
        replace(policy(), fee_bps=fee_bps, **policy_changes),
        policy().lifecycle_version,
        feed_spec=FeedSpec(
            time_contract_version=2,
            calendar="NYSE",
            timestamp_semantics=semantics,
        ),
    )
    runtime.active_phase = LifecyclePhase.CAUSAL_INITIALIZATION
    return runtime


@pytest.mark.parametrize("weight,shares,cash", [(0.5, 10, 50000), (-0.5, -10, 150000)])
async def test_signed_bound_stock_is_held_once_across_gap_and_restart(
    tmp_path, terms, weight, shares, cash
):
    bound = _bound_portfolio((terms, weight))

    class Prepare(Strategy):
        def on_prepare(self, broker, config=None):
            assert broker.register_target_intent(bound) == bound.intent

        def on_data(self, timestamp, data, context, broker):
            pass

    timestamp = market_events()[0][0]
    events = [(timestamp, {"SPY": {"open": 5000.0, "close": 5000.0}}, {})]
    safe = _target_broker(tmp_path, terms)
    engine = LiveEngine(Prepare(), safe, DeterministicLiveFeed(events), execution_policy=policy())
    await engine.connect()
    await engine.run()
    (child,) = engine.strategy_runtime.children
    assert (child.side.value, child.quantity) == ("buy" if shares > 0 else "sell", 10)
    assert safe.positions["SPY"].quantity == shares
    assert await safe.get_cash_async() == cash
    assert await safe.get_account_value_async() == 100000
    safe.close_persistence()

    safe = _target_broker(tmp_path, terms)
    runtime = _target_runtime(safe)
    runtime.register_target_intent(bound)
    next_target = replace(
        bound,
        intent=replace(
            bound.intent,
            intent_id="repeat",
            idempotency_key="second",
            effective_session=date(2026, 8, 13),
        ),
    )
    runtime.register_target_intent(next_target)
    await runtime.process_market_event(
        timestamp.replace(day=13), {"SPY": {"open": 5000.0, "close": 6000.0}}, {}
    )
    assert runtime.children == (child,)
    assert await safe.get_cash_async() == cash
    assert await safe.get_account_value_async() == 100000 + shares * 1000
    safe.close_persistence()


@pytest.mark.parametrize(
    "residual,expected", [(ResidualPolicy.LARGEST_REMAINDER, 101), (ResidualPolicy.KEEP_CASH, 100)]
)
async def test_bound_residual_policy_changes_actual_shadow_fill(
    tmp_path, terms, residual, expected
):
    second = replace(terms, asset="QQQ", instrument_id="us-qqq")
    safe = _target_broker(tmp_path, terms, second)
    runtime = _target_runtime(safe)
    runtime.register_target_intent(
        _bound_portfolio((terms, 0.1007), (second, 0.1005), residual=residual)
    )
    timestamp, data, ctx = market_events()[0]
    await runtime.process_market_event(timestamp, data | {"QQQ": data["SPY"]}, ctx)
    assert {a: p.quantity for a, p in safe.positions.items()} == {"SPY": expected, "QQQ": 100}
    assert await safe.get_cash_async() == 90000 - 100 * expected
    safe.close_persistence()


async def test_bound_lot_and_fee_affect_both_quantity_and_cash(tmp_path, terms):
    lot = replace(terms, quantity_increment=5)
    safe = _target_broker(tmp_path, lot)
    runtime = _target_runtime(safe, fee_bps=10)
    runtime.register_target_intent(_bound_portfolio((lot, 0.5)))
    await runtime.process_market_event(*market_events()[0])
    assert safe.positions["SPY"].quantity == 495
    assert await safe.get_cash_async() == pytest.approx(50450.5)
    assert await safe.get_account_value_async() == pytest.approx(99950.5)
    safe.close_persistence()


@pytest.mark.parametrize(
    "error", ["future", "wrong_id", "currency", "fractional", "late", "missing"]
)
def test_ineligible_second_leg_never_registers_first(tmp_path, terms, error):
    stock = replace(terms, asset="ZZZ", instrument_id="other")
    leg = {
        "future": replace(
            stock, instrument_type="future", multiplier=5, root="Z", expiry=date(2026, 12, 18)
        ),
        "currency": replace(stock, currency="EUR"),
        "fractional": replace(stock, quantity_increment=0.5),
    }.get(error, stock)
    catalog_entry = {
        "wrong_id": replace(stock, instrument_id="different"),
        "late": replace(stock, available_at=market_events()[0][0]),
        "missing": replace(stock, asset="XYZ"),
    }.get(error, leg)
    safe = _target_broker(tmp_path, terms, catalog_entry)
    runtime = _target_runtime(safe)
    with pytest.raises(
        (ValueError, UnsupportedLiveCapabilityError), match="stock|conflicting|unavailable"
    ):
        runtime.register_target_intent(_bound_portfolio((terms, 0.2), (leg, 0.5)))
    assert not runtime.targets and not safe.load_portable_strategy_state()
    assert not safe.positions and not (tmp_path / "bound.json").exists()
    safe.close_persistence()


def test_two_contracts_cannot_be_dispatched_as_shadow_shares(tmp_path, terms):
    from ml4t.specs import size_target_orders

    future = replace(
        terms,
        asset="MESZ26",
        instrument_id="CME-MES-202612",
        instrument_type="future",
        exchange="CME",
        root="MES",
        expiry=date(2026, 12, 18),
        multiplier=5,
        tick_size=0.25,
    )
    bound = _bound_portfolio((future, 0.5))
    opening = market_events()[0][0]
    assert size_target_orders(
        bound,
        equity=100000,
        cash=100000,
        holdings={"MESZ26": 0},
        prices={"MESZ26": (5000, opening)},
        as_of=opening,
        policy=policy(),
        opening_session=opening.date(),
    ) == {"MESZ26": 2}
    safe = _target_broker(tmp_path, future)
    with pytest.raises(ValueError, match="stock"):
        _target_runtime(safe).register_target_intent(bound)
    assert not safe.positions and not safe.load_portable_strategy_state()
    safe.close_persistence()


@pytest.mark.parametrize(
    "limits,weight,reason",
    [
        ({"max_total_exposure": 15000}, -0.1, "Total exposure"),
        ({"max_order_shares": 1000}, -0.6, "collateral"),
        ({"max_orders_per_minute": 1}, 0.1, "Rate limit"),
        ({"blocked_assets": {"SPY"}}, 0.1, "blocked"),
        ({"max_positions": 1}, 0.1, "Max positions"),
    ],
)
async def test_second_stock_cannot_bypass_portfolio_limits(tmp_path, terms, limits, weight, reason):
    second = replace(terms, asset="QQQ", instrument_id="us-qqq")
    safe = _target_broker(tmp_path, terms, second, **limits)
    runtime = _target_runtime(safe)
    runtime.register_target_intent(_bound_portfolio((terms, weight), (second, abs(weight))))
    before = (tmp_path / "bound.json").read_bytes()
    timestamp, data, ctx = market_events()[0]
    from ml4t.live import RiskLimitError

    with pytest.raises(RiskLimitError, match=reason):
        await runtime.process_market_event(timestamp, data | {"QQQ": data["SPY"]}, ctx)
    assert not safe.positions and not runtime.children
    assert await safe.get_cash_async() == 100000
    assert (tmp_path / "bound.json").read_bytes() == before
    safe.close_persistence()


@pytest.fixture
def offline_ib(monkeypatch):
    from unittest.mock import AsyncMock, MagicMock

    from ib_async import AccountValue, Stock

    import ml4t.live.runtime as runtime_module
    from ml4t.live import IBBroker

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return market_events()[0][0].astimezone(tz)

    monkeypatch.setattr(runtime_module, "datetime", Clock)

    def create(account="DU1", ids=None, cash=100000):
        broker = IBBroker(account=account, stock_contract_ids={"SPY": 123} if ids is None else ids)
        broker._connected = True
        broker.ib.client._apiReady = True
        broker.ib.wrapper.clientId = 1
        broker.ib.client._reqIdSeq = 1
        broker.ib.positionEvent += broker._on_position
        place = MagicMock()
        monkeypatch.setattr(broker.ib.client, "placeOrder", place)
        monkeypatch.setattr(
            broker.ib,
            "accountValues",
            lambda: [
                AccountValue("DU2", "AvailableFunds", "500000", "USD", ""),
                AccountValue("DU1", "AvailableFunds", str(cash), "USD", ""),
                AccountValue("DU1", "NetLiquidation", "100000", "USD", ""),
            ],
        )

        def qualify(stock):
            return [
                Stock(stock.symbol, "SMART", "USD", conId={"SPY": 123, "QQQ": 456}[stock.symbol])
            ]

        monkeypatch.setattr(broker.ib, "qualifyContractsAsync", AsyncMock(side_effect=qualify))
        return broker, place

    return create


@pytest.mark.parametrize(
    "error",
    [
        "missing",
        "empty",
        "unknown_account",
        "stale",
        "short_cash",
        "inventory",
        "foreign_id",
        "duplicate",
    ],
)
async def test_ib_rejects_entire_target_before_first_order(tmp_path, terms, offline_ib, error):
    from ib_async import Future

    from ml4t.live import RiskLimitError

    second = replace(terms, asset="QQQ", instrument_id="us-qqq")
    ids = {"SPY": 123, "QQQ": 456}
    if error == "duplicate":
        with pytest.raises(ValueError, match="distinct"):
            offline_ib(ids={"SPY": 123, "QQQ": 123})
        return
    ib, place = offline_ib(
        account=None if error == "unknown_account" else "DU1",
        ids={"empty": {}, "missing": {"QQQ": 456}, "foreign_id": ids | {"SPY": 321}}.get(
            error, ids
        ),
        cash=15000 if error == "short_cash" else 100000,
    )
    safe = _target_broker(tmp_path, terms, second, ib=ib)
    runtime = _target_runtime(safe)
    bound = _bound_portfolio((terms, 0.1), (second, 0.1))
    if error in {"empty", "missing", "unknown_account"}:
        with pytest.raises(ValueError, match="contract ID|explicit"):
            runtime.register_target_intent(bound)
        assert not safe.load_portable_strategy_state()
    else:
        runtime.register_target_intent(bound)
        before = (tmp_path / "bound.json").read_bytes()
        if error == "stale":
            ib._account = "DU2"
        if error == "inventory":
            ib.ib.wrapper.position(
                "DU1", Future("ES", "202612", "CME", currency="USD", conId=80), 1, 4000
            )
        timestamp, data, ctx = market_events()[0]
        with pytest.raises(
            (ValueError, RuntimeError, RiskLimitError), match="contract|account|funds"
        ):
            await runtime.process_market_event(timestamp, data | {"QQQ": data["SPY"]}, ctx)
        assert (tmp_path / "bound.json").read_bytes() == before
    assert not runtime.children
    place.assert_not_called()
    safe.close_persistence()


@pytest.mark.parametrize(
    ("entry_price", "exposure_limit", "rejected_exposure"),
    [(100, 17_000, "20,000"), (160, 20_000, "23,000"), (160, 23_000, None)],
)
async def test_ib_target_reserves_working_sale_before_submitting_any_order(
    tmp_path, terms, offline_ib, entry_price, exposure_limit, rejected_exposure
):
    from ib_async import Stock

    from ml4t.live import RiskLimitError

    ib, place = offline_ib(ids={"SPY": 123, "QQQ": 456})
    ib.ib.wrapper.position("DU1", Stock("QQQ", "SMART", "USD", conId=456), 100, entry_price)
    qqq = replace(terms, asset="QQQ", instrument_id="us-qqq")
    safe = _target_broker(tmp_path, qqq, terms, ib=ib, max_total_exposure=exposure_limit)
    try:
        runtime = _target_runtime(safe)
        runtime.register_target_intent(_bound_portfolio((qqq, 0.05), (terms, 0.05)))
        before = (tmp_path / "bound.json").read_bytes()
        timestamp, data, ctx = market_events()[0]
        quotes = data | {"QQQ": data["SPY"]}
        if rejected_exposure is None:
            await runtime.process_market_event(timestamp, quotes, ctx)
            assert [
                (call.args[1].conId, call.args[2].action, call.args[2].totalQuantity)
                for call in place.call_args_list
            ] == [(456, "SELL", 50), (123, "BUY", 50)]
        else:
            with pytest.raises(RiskLimitError, match=rf"Total exposure \${rejected_exposure}"):
                await runtime.process_market_event(timestamp, quotes, ctx)
            place.assert_not_called()
            assert not runtime.children
            assert (tmp_path / "bound.json").read_bytes() == before
    finally:
        safe.close_persistence()


@pytest.mark.parametrize("lost_reply", [False, True])
async def test_ib_bound_sale_recovers_identity_without_replay(
    tmp_path, terms, offline_ib, monkeypatch, lost_reply
):
    from ml4t.live import CorruptStateError, LiveIntentError

    ib, place = offline_ib()
    safe = _target_broker(tmp_path, terms, ib=ib)
    runtime = _target_runtime(safe)
    bound = _bound_portfolio((terms, -0.1))
    runtime.register_target_intent(bound)
    if lost_reply:
        original = ib.ib.placeOrder

        def lose_reply(*args):
            original(*args)
            raise TimeoutError("reply lost")

        monkeypatch.setattr(ib.ib, "placeOrder", lose_reply)
        with pytest.raises(RuntimeError, match="reply lost"):
            await runtime.process_market_event(*market_events()[0])
    else:
        await runtime.process_market_event(*market_events()[0])
    _, contract, order = place.call_args.args
    assert (contract.conId, order.action, order.totalQuantity, order.account) == (
        123,
        "SELL",
        100,
        "DU1",
    )
    assert len(ib.ib.openTrades()) == 1
    safe.close_persistence()
    before = (tmp_path / "bound.json").read_bytes()
    for adapter, entry in [
        (offline_ib(account="DU2")[0], terms),
        (offline_ib(ids={"SPY": 999})[0], terms),
        (ib, replace(terms, instrument_id="new-id")),
    ]:
        with pytest.raises(CorruptStateError, match="binding or route"):
            _target_broker(tmp_path, entry, ib=adapter)
        assert (tmp_path / "bound.json").read_bytes() == before
    safe = _target_broker(tmp_path, terms, ib=ib)
    if lost_reply:
        with pytest.raises(LiveIntentError, match="Interrupted"):
            _target_runtime(safe)
        report = await safe.preview_reconciliation_async()
        assert report["unconfirmed_submission"]["child_intent_id"] == "initial-portfolio:SPY"
    else:
        runtime = _target_runtime(safe)
        runtime.register_target_intent(bound)
        await runtime.process_market_event(*market_events()[0])
    assert place.call_count == 1 and len(ib.ib.openTrades()) == 1
    safe.close_persistence()


@pytest.mark.parametrize(
    "case", ["conflict", "cash", "rate", "pending", "fractional", "inventory_change", "success"]
)
async def test_legacy_ib_orders_need_whole_batch_admission(tmp_path, offline_ib, case):
    from ib_async import Stock

    from ml4t.live import RiskLimitError

    ib, place = offline_ib(
        ids={"QQQ": 456, "SPY": 321 if case == "conflict" else 123},
        cash=5000 if case == "cash" else 100000,
    )
    safe = SafeBroker(
        ib,
        LiveRiskConfig(
            execution_mode="paper",
            state_file=str(tmp_path / "s"),
            max_orders_per_minute=1 if case == "rate" else 10,
        ),
    )
    runtime = _target_runtime(safe)
    intent = replace(
        target_intent(position_rule_policy_id=None),
        targets=(
            AssetTarget("QQQ", TargetMeasure.WEIGHT, 0.05),
            AssetTarget("SPY", TargetMeasure.WEIGHT, 0.0505),
        ),
        rounding=RoundingPolicy.NONE if case == "fractional" else RoundingPolicy.TOWARD_ZERO,
    )
    runtime.register_target_intent(intent)
    timestamp, data, context = market_events()[0]
    quotes = data | {"QQQ": data["SPY"]}
    if case == "pending":
        await ib.submit_order_async("QQQ", 1)
        place.reset_mock()
    if case == "inventory_change":
        qualify = ib.ib.qualifyContractsAsync.side_effect

        def update(stock):
            ib.ib.wrapper.position("DU1", Stock("QQQ", "SMART", "USD", conId=456), 5, 100)
            return qualify(stock)

        ib.ib.qualifyContractsAsync.side_effect = update
    if case == "success":
        await runtime.process_market_event(timestamp, quotes, context)
        assert [(c.args[1].conId, c.args[2].totalQuantity) for c in place.call_args_list] == [
            (456, 50),
            (123, 50),
        ]
    else:
        with pytest.raises(
            (ValueError, RiskLimitError), match="contract ID|funds|Rate|pending|whole|changed"
        ):
            await runtime.process_market_event(timestamp, quotes, context)
        place.assert_not_called()
        assert not runtime.children
    safe.close_persistence()


def test_stock_terms_observed_after_cutoff_are_not_retroactive(tmp_path, terms):
    bound = _bound_portfolio((terms, 0.1), information_cutoff=terms.available_at)
    observed = replace(terms, available_at=bound.intent.decision_time)
    safe = _target_broker(tmp_path, observed)
    runtime = _target_runtime(safe)
    with pytest.raises(ValueError, match="known"):
        runtime.register_target_intent(bound)
    assert not runtime.targets and not safe.load_portable_strategy_state()
    safe.close_persistence()


@pytest.mark.parametrize(
    "limit,reason",
    [({"max_daily_loss": 2000}, "daily loss"), ({"max_drawdown_pct": 0.01}, "drawdown")],
)
async def test_opening_gap_blocks_the_batch_before_staging(tmp_path, limit, reason):
    from ml4t.live import RiskLimitError

    safe = SafeBroker(
        DeterministicLiveBroker(),
        LiveRiskConfig(execution_mode="shadow", state_file=str(tmp_path / "s"), **limit),
    )
    safe.record_market_snapshot("SPY", 100)
    await safe.submit_order_async("SPY", 100)
    runtime = _target_runtime(safe)
    runtime.register_target_intent(target_intent(weight=0.1, position_rule_policy_id=None))
    before = (tmp_path / "s").read_bytes()
    timestamp, data, context = market_events()[0]
    data["SPY"]["open"] = 70
    with pytest.raises(RiskLimitError, match=reason):
        await runtime.process_market_event(timestamp, data, context)
    assert (tmp_path / "s").read_bytes() == before and not runtime.children
    assert safe.positions["SPY"].current_price == 100
    safe.close_persistence()


@pytest.mark.parametrize("override", [-10, float("nan"), float("inf")])
async def test_direct_order_cannot_override_shadow_fees(tmp_path, override):
    safe = SafeBroker(
        DeterministicLiveBroker(),
        LiveRiskConfig(execution_mode="shadow", state_file=str(tmp_path / "s")),
    )
    safe.record_market_snapshot("SPY", 100)
    with pytest.raises(ValueError, match="fee"):
        await safe.submit_order_async("SPY", 10, _target_fee_bps=override)
    assert not safe.positions and await safe.get_cash_async() == 100000
    safe.close_persistence()


@pytest.mark.parametrize("fault", ["unknown", "late", "price", "exposure"])
async def test_outside_holding_is_checked_before_opening_effects(tmp_path, terms, fault):
    from ml4t.live import LiveIntentError, RiskLimitError

    other = replace(terms, asset="QQQ", instrument_id="us-qqq")
    if fault == "late":
        other = replace(other, available_at=market_events()[0][0])
    catalog = [terms] if fault == "unknown" else [terms, other]
    safe = _target_broker(tmp_path, *catalog, max_total_exposure=15000)
    safe.record_market_snapshot("QQQ", 100)
    await safe.submit_order_async("QQQ", -100)
    runtime = _target_runtime(safe)
    runtime.register_target_intent(_bound_portfolio((terms, 0.1)))
    before = (tmp_path / "bound.json").read_bytes()
    timestamp, data, ctx = market_events()[0]
    if fault != "price":
        data["QQQ"] = {"open": 110.0, "close": 1.0}
    with pytest.raises(
        (ValueError, RiskLimitError, LiveIntentError),
        match={
            "unknown": "known",
            "late": "known",
            "price": "no data",
            "exposure": "Total exposure",
        }[fault],
    ):
        await runtime.process_market_event(timestamp, data, ctx)
    assert (tmp_path / "bound.json").read_bytes() == before
    assert safe.positions["QQQ"].current_price == 100 and not runtime.children
    safe.close_persistence()


async def test_shadow_opg_cancels_remainder_without_recharging_on_restart(tmp_path, terms):
    from ml4t.live import LiveIntentError

    second = replace(terms, asset="QQQ", instrument_id="us-qqq")
    bound = _bound_portfolio((terms, 0.2002), (second, 0.1001))
    safe = _target_broker(tmp_path, terms, second)
    runtime = _target_runtime(safe, fee_bps=10, liquidity_fraction=0.1)
    runtime.register_target_intent(bound)
    timestamp, data, ctx = market_events()[0]
    data["SPY"]["ask_size"] = 800
    data["QQQ"] = {"open": 200, "close": 200, "ask_size": 1000}
    await runtime.process_market_event(timestamp, data, ctx)
    actual = {
        r.child_intent_id: (
            r.requested_quantity,
            r.filled_quantity,
            r.remaining_quantity,
            r.outcome.value,
        )
        for r in runtime.reconciliations
    }
    assert actual == {
        "initial-portfolio:SPY": (200, 80, 120, "partial"),
        "initial-portfolio:QQQ": (50, 50, 0, "full"),
    }
    assert {a: p.quantity for a, p in safe.positions.items()} == {"SPY": 80, "QQQ": 50}
    assert await safe.get_cash_async() == 81982
    assert not safe.pending_orders
    safe.close_persistence()
    journal = tmp_path / "bound-journal.jsonl"
    before = journal.read_bytes()
    fills = [
        json.loads(row)["payload"]
        for row in before.splitlines()
        if json.loads(row)["event"] == "shadow_order_filled"
    ]
    spy = next(f for f in fills if f["asset"] == "SPY")
    assert (spy["filled_quantity"], spy["cancelled_quantity"], spy["order_value"]) == (
        80,
        120,
        8000,
    )
    assert sum(f["commission"] for f in fills) == 18
    safe = _target_broker(tmp_path, terms, second)
    with pytest.raises(LiveIntentError, match="policy"):
        _target_runtime(safe, fee_bps=10)
    resumed = _target_runtime(safe, fee_bps=10, liquidity_fraction=0.1)
    resumed.register_target_intent(bound)
    await resumed.process_market_event(timestamp, data, ctx)
    assert resumed.reconciliations == runtime.reconciliations
    assert await safe.get_cash_async() == 81982
    assert safe.positions["SPY"].quantity == 80
    assert journal.read_bytes() == before
    safe.close_persistence()


@pytest.mark.parametrize(
    "weight,quote,expected",
    [(0.1, {"ask_size": 100}, 10), (-0.1, {"bid_size": 50}, -5), (0.1, {"ask_size": 0}, 0)],
)
async def test_shadow_opg_uses_available_size_by_side(tmp_path, terms, weight, quote, expected):
    safe = _target_broker(tmp_path, terms)
    runtime = _target_runtime(safe, liquidity_fraction=0.1)
    runtime.register_target_intent(_bound_portfolio((terms, weight)))
    timestamp, data, ctx = market_events()[0]
    data["SPY"].update(**quote)
    await runtime.process_market_event(timestamp, data, ctx)
    (record,) = runtime.reconciliations
    assert (record.requested_quantity, record.filled_quantity) == (100, abs(expected))
    assert record.outcome.value == ("partial" if expected else "cancelled")
    assert await safe.get_cash_async() == 100000 - 100 * expected
    if expected:
        assert safe.positions["SPY"].quantity == expected
    else:
        assert not safe.positions
    safe.close_persistence()


@pytest.mark.parametrize("size", [100, None, float("nan"), -1])
async def test_shadow_opg_ineligible_second_leg_blocks_whole_batch(tmp_path, terms, size):
    second = replace(terms, asset="ZZZ", instrument_id="us-zzz")
    safe = _target_broker(tmp_path, terms, second)
    runtime = _target_runtime(safe, liquidity_fraction=0.1, allow_partial_fills=False)
    runtime.register_target_intent(_bound_portfolio((terms, 0.1), (second, 0.1)))
    timestamp, data, ctx = market_events()[0]
    data["SPY"]["ask_size"] = 5000
    data["ZZZ"] = data["SPY"] | {"ask_size": size}
    before = (tmp_path / "bound.json").read_bytes()
    with pytest.raises(ValueError, match="opening size|partial opening"):
        await runtime.process_market_event(timestamp, data, ctx)
    assert not runtime.children and not safe.positions
    assert (tmp_path / "bound.json").read_bytes() == before
    assert not (tmp_path / "bound-journal.jsonl").exists()
    safe.close_persistence()


def test_ib_rejects_simulated_opg_participation_before_admission(tmp_path, terms, offline_ib):
    ib, place = offline_ib()
    safe = _target_broker(tmp_path, terms, ib=ib)
    runtime = _target_runtime(safe, liquidity_fraction=0.1)
    with pytest.raises(ValueError, match="participation"):
        runtime.register_target_intent(_bound_portfolio((terms, 0.1)))
    assert not runtime.targets and not safe.load_portable_strategy_state()
    place.assert_not_called()
    safe.close_persistence()


def test_shadow_opg_never_uses_full_session_volume_at_open(tmp_path, terms):
    safe = _target_broker(tmp_path, terms)
    runtime = _target_runtime(
        safe, semantics=TimestampSemantics.SESSION_LABEL, liquidity_fraction=0.1
    )
    with pytest.raises(UnsupportedLiveCapabilityError, match="event time"):
        runtime.register_target_intent(_bound_portfolio((terms, 0.1)))
    assert not runtime.targets and not safe.load_portable_strategy_state()
    safe.close_persistence()


@pytest.mark.parametrize("fault", ["missing", "inconsistent", "extra"])
async def test_shadow_opg_incomplete_fill_record_blocks_restart(tmp_path, terms, fault):
    from ml4t.live import CorruptStateError

    safe = _target_broker(tmp_path, terms)
    runtime = _target_runtime(safe, liquidity_fraction=0.1)
    runtime.register_target_intent(_bound_portfolio((terms, 0.1)))
    timestamp, data, ctx = market_events()[0]
    data["SPY"]["ask_size"] = 100
    await runtime.process_market_event(timestamp, data, ctx)
    state = safe.load_portable_strategy_state()
    record = state["bound_targets"]["initial-portfolio"]
    if fault == "missing":
        del record["opening_fills"]
    elif fault == "extra":
        record["opening_fills"]["unexpected"] = 10
    else:
        record["opening_fills"]["initial-portfolio:SPY"] = 20
    safe.save_portable_strategy_state(state)
    safe.close_persistence()
    before = (tmp_path / "bound.json").read_bytes()
    with pytest.raises(CorruptStateError, match="fill"):
        _target_broker(tmp_path, terms)
    assert (tmp_path / "bound.json").read_bytes() == before


@pytest.mark.parametrize("weight", [0.1, -0.1])
async def test_shadow_opg_never_substitutes_bar_volume_or_wrong_side(tmp_path, terms, weight):
    safe = _target_broker(tmp_path, terms)
    runtime = _target_runtime(safe, liquidity_fraction=0.1)
    runtime.register_target_intent(_bound_portfolio((terms, weight)))
    timestamp, data, ctx = market_events()[0]
    data["SPY"]["bid_size" if weight > 0 else "ask_size"] = 1000
    with pytest.raises(ValueError, match="opening size"):
        await runtime.process_market_event(timestamp, data, ctx)
    assert not runtime.children and not safe.positions
    assert not (tmp_path / "bound-journal.jsonl").exists()
    safe.close_persistence()


def test_shadow_opg_participation_cannot_split_a_lot(tmp_path, terms):
    lot = replace(terms, quantity_increment=5)
    safe = _target_broker(tmp_path, lot)
    runtime = _target_runtime(safe, liquidity_fraction=0.1)
    with pytest.raises(ValueError, match="unit increments"):
        runtime.register_target_intent(_bound_portfolio((lot, 0.1)))
    assert not runtime.targets and not safe.load_portable_strategy_state()
    safe.close_persistence()
