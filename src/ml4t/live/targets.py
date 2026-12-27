"""Eligibility of portable targets at the Live account boundary."""

from __future__ import annotations

from collections.abc import Mapping
from datetime import datetime
from typing import Any

import ml4t.specs as specs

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
        self._check_policy(policy)
        return self.validate(bound, bound.intent.decision_time)

    @staticmethod
    def _check_policy(policy: specs.ExecutionPolicy) -> None:
        if any((policy.slippage_bps, policy.spread_bps, policy.impact_bps)):
            raise ValueError("Bound stock targets support fee_bps only")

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
        self._check_policy(policy)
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

    def restore(self, state: dict[str, Any]) -> dict[str, specs.BoundTargetIntent]:
        records = state.get("bound_targets", {})
        targets = state.get("targets", [])
        if not records and self.entries is None:
            return {}
        if self.entries is None or set(records) != {t["intent_id"] for t in targets}:
            raise CorruptStateError("Target bindings and catalog must be restored together")
        restored = {}
        for raw in targets:
            key = raw["intent_id"]
            try:
                record = records[key]
                bound = specs.BoundTargetIntent.from_mapping(record["target"])
                route = self.validate(bound, bound.intent.decision_time)
                if record["route"] != route or bound.intent.to_dict() != raw:
                    raise ValueError("Target or route has changed")
            except (KeyError, TypeError, ValueError) as error:
                raise CorruptStateError("Persisted target binding or route changed") from error
            restored[key] = bound
        return restored
