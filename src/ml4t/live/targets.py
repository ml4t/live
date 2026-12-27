"""Eligibility of portable targets at the Live account boundary."""

from __future__ import annotations

import math
from collections.abc import Mapping
from datetime import datetime
from typing import Any

import ml4t.specs as specs
from ml4t.backtest.execution import VolumeParticipationLimit

from .brokers.ib import IBBroker
from .persistence import CorruptStateError


class _TargetCatalog:
    """Match one strategy decision to an independently configured stock universe."""

    def __init__(
        self, catalog: Mapping[str, specs.InstrumentBinding] | None, broker: object, shadow: bool
    ) -> None:
        self.entries = None if catalog is None else dict(catalog)
        self.ib = None if shadow or not isinstance(broker, IBBroker) else broker
        if self.entries is not None:
            if not hasattr(specs, "size_target_orders"):
                raise ValueError(
                    "Bound targets require ml4t-specs with BoundTargetIntent and size_target_orders"
                )
            if not shadow and self.ib is None:
                raise ValueError("Bound targets require shadow or IB execution")
            ids = set()
            for key, item in self.entries.items():
                if (
                    not isinstance(item, specs.InstrumentBinding)
                    or item.asset != key
                    or item.instrument_id in ids
                ):
                    raise ValueError("Instrument catalog requires unique, matching identities")
                ids.add(item.instrument_id)

    def prepare(
        self,
        bound: specs.BoundTargetIntent,
        policy: specs.ExecutionPolicy,
    ) -> str:
        if self.entries is None or not isinstance(bound, specs.BoundTargetIntent):
            raise ValueError("Supply both a BoundTargetIntent and a SafeBroker instrument_catalog")
        self._check_policy(bound, policy)
        return self.validate(bound, bound.intent.decision_time)

    def _check_policy(self, bound: specs.BoundTargetIntent, policy: specs.ExecutionPolicy) -> None:
        if self.ib is not None and (
            policy.liquidity_fraction < 1 or not policy.allow_partial_fills
        ):
            raise ValueError("IB cannot enforce simulated participation or prevent partial fills")
        if policy.liquidity_fraction < 1 and any(b.quantity_increment != 1 for b in bound.bindings):
            raise ValueError("Opening participation requires unit increments")
        if policy.opening_auction is not specs.ExecutionBehavior.CLIENT:
            raise ValueError("Bound targets require client opening execution")
        if any((policy.slippage_bps, policy.spread_bps, policy.impact_bps, policy.latency_ms)):
            raise ValueError("Bound stock targets support fee_bps only")

    @staticmethod
    def opening_fills(
        children: list[specs.CanonicalChildOrderIntent],
        data: Mapping[str, Mapping[str, Any]],
        policy: specs.ExecutionPolicy,
    ) -> dict[str, float]:
        """Limit shadow fills using the size available at the opening event."""
        if policy.liquidity_fraction == 1:
            return {}
        limit = VolumeParticipationLimit(max_participation=policy.liquidity_fraction)
        fills = {}
        for child in children:
            bar = data[child.asset]
            side = "ask_size" if child.side is specs.OrderSide.BUY else "bid_size"
            size = bar.get(side)
            if (
                isinstance(size, bool)
                or not isinstance(size, int | float)
                or not math.isfinite(size)
                or size < 0
            ):
                raise ValueError(f"Missing or invalid opening size for {child.asset}")
            available = limit.calculate(child.quantity, size, bar["open"]).fillable_quantity
            filled = float(math.floor(available))
            if filled < child.quantity and not policy.allow_partial_fills:
                raise ValueError(f"Policy prohibits a partial opening fill of {child.asset}")
            fills[child.child_intent_id] = filled
        return fills

    def validate(self, bound: specs.BoundTargetIntent, as_of: datetime) -> str:
        intent = bound.intent
        bound.validate_against(self.entries, as_of=as_of, session=intent.effective_session)
        for entry in bound.bindings:
            self.stock(entry.asset, intent.information_cutoff)
        if self.ib is None:
            return "shadow"
        return self.ib._stock_route([entry.asset for entry in bound.bindings])

    def size(
        self,
        bound: specs.BoundTargetIntent,
        route: str,
        opening: datetime,
        equity: float,
        cash: float,
        holdings: Mapping[str, float],
        prices: Mapping[str, float],
        policy: specs.ExecutionPolicy,
    ) -> dict[str, float]:
        if self.validate(bound, opening) != route:
            raise ValueError("Target route changed")
        self._check_policy(bound, policy)
        return specs.size_target_orders(
            bound,
            equity=equity,
            cash=cash,
            holdings=holdings,
            prices={a: (prices[a], opening) for a in holdings},
            as_of=opening,
            policy=policy,
            opening_session=bound.intent.effective_session,
        )

    def stock(self, asset: str, cutoff: datetime) -> specs.InstrumentBinding:
        entry = self.entries.get(asset) if self.entries is not None else None
        if (
            entry is None
            or entry.instrument_type != "equity"
            or entry.currency != "USD"
            or not entry.quantity_increment.is_integer()
            or entry.available_at > cutoff
        ):
            raise ValueError(f"Expected a known whole-share USD stock: {asset}")
        return entry

    @staticmethod
    def _validate_opening_fills(state: dict[str, Any], records: dict[str, Any]) -> None:
        try:
            plans = {key: record["opening_fills"] for key, record in records.items()}
            if any(not isinstance(plan, dict) for plan in plans.values()):
                raise ValueError("Invalid fill plan")
            expected = 0
            for child in state.get("children", ()):
                key = child["target_intent_id"]
                if records[key]["policy"]["liquidity_fraction"] == 1:
                    continue
                expected += 1
                fill = plans[key][child["child_intent_id"]]
                if (
                    isinstance(fill, bool)
                    or not isinstance(fill, int | float)
                    or not 0 <= fill <= child["quantity"]
                    or fill % 1
                ):
                    raise ValueError("Invalid opening quantity")
            if sum(map(len, plans.values())) != expected:
                raise ValueError("Unexpected opening quantity")
            for row in state.get("reconciliations", ()):
                plan = plans[row["target_intent_id"]]
                if plan and plan[row["child_intent_id"]] != row["filled_quantity"]:
                    raise ValueError("Recorded fill differs from plan")
        except (KeyError, TypeError, ValueError) as error:
            raise CorruptStateError("Persisted opening fills changed") from error

    def restore(self, state: dict[str, Any]) -> dict[str, specs.BoundTargetIntent]:
        records = state.get("bound_targets", {})
        targets = state.get("targets", [])
        if not records and self.entries is None:
            return {}
        if self.entries is None or set(records) != {t["intent_id"] for t in targets}:
            raise CorruptStateError("Target bindings and catalog must be restored together")
        self._validate_opening_fills(state, records)
        restored = {}
        for raw in targets:
            key = raw["intent_id"]
            try:
                record = records[key]
                bound = specs.BoundTargetIntent.from_mapping(record["target"])
                route = self.prepare(bound, specs.ExecutionPolicy.from_mapping(record["policy"]))
                if record["route"] != route or bound.intent.to_dict() != raw:
                    raise ValueError("Target or route has changed")
            except (KeyError, TypeError, ValueError) as error:
                raise CorruptStateError("Persisted target binding or route changed") from error
            restored[key] = bound
        return restored
