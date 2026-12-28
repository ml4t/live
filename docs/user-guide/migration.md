# Migrate A Strategy To Lifecycle Version 1

Use this guide when a prerelease strategy relies on historical initialization, internal risk
callbacks, or implicit opening execution. Complete the migration in backtest before connecting a
live broker.

## Check outstanding orders before restarting

An exception after submission can mean that the broker accepted a trade whose reply
never arrived. Retrying a stop in that case can close the same position twice.
The safety change takes effect immediately. With `halt_on_reducing_risk_failure=False`,
the runtime may keep processing events, but it cannot resend an uncertain exit.
An explicit, validated rejection still permits a fresh attempt.

Older state files remain readable. The optional `RiskState.unconfirmed_submission`
field is present in saved state only while a request is unresolved. Older versions
cannot read this field safely. Before rollback, stop the strategy and follow the
[reconciliation procedure](risk.md#migration-and-recovery). Preserve the original
files, including the journal. Never roll back to an earlier snapshot to retry.

## Adopt the current calendar cohort

The current source requires Backtest `>=0.2.0,<0.3` and Specs `>=0.2.1,<0.3`.
Published Live `0.1.3` remains restricted to their `0.1.x` versions. Lifecycle version stays `1`. The candidate runtime adds
keyword-only `feed_spec` and `calendar` inputs to `LiveEngine` and `LiveStrategyRuntime`; existing
positional arguments remain valid. The installed API inventory records these additive signatures.

A custom feed without metadata now inherits the shared NYSE default. If it represents continuous
or synthetic row data, declare temporal-version-2 `calendar=None`, or choose `24/7` for a named
continuous calendar. Do not rely on feed class names or symbol guessing to select a session.
Provide an explicit calendar for a non-NYSE venue. The [shared calendar guide](backtest-to-live.md#shared-calendar-declarations)
explains serialized declarations, clock interpretation and event interval conventions.

Holiday, early-close and break handling replaces the former weekday/fixed-clock approximation.
Feed silence excludes declared closures, and scheduled targets use exchange session labels rather
than UTC civil dates. These corrections can change health/recovery timing and opening-target
eligibility. Compare the same event tape before enabling paper routing; an already-observed
same-session target must be rejected instead of being treated as a later-day decision.

## Replace Removed Callbacks

Lifecycle version 1 supports `on_start`, causal initialization through `on_prepare`, market events
through `on_data`, and `on_end`. The engines reject these historical surfaces before broker or
strategy side effects:

| Removed surface | Failure | Supported alternative |
| --- | --- | --- |
| `on_before_risk` | `HistoricalStrategyCompatibilityError` for `pre_open` | register an explicit target and position-rule policy during a causal phase |
| `on_historical_data` | `HistoricalStrategyCompatibilityError` for causal initialization | load prior completed data before engine construction or use bounded `on_prepare` inputs |
| `on_prepare(..., timestamps)` | `HistoricalStrategyCompatibilityError` for causal initialization | use `on_prepare(broker, config=None)` without a future session calendar |

Do not catch these errors and continue. Both engines validate the strategy before creating trading
side effects, so a failed migration leaves broker, persistence, and strategy state unchanged.

## Make Initialization Causal

`on_prepare` may use configuration, restored portable state, and prior completed data. It may not
inspect the current session's open, high, low, close, or later timestamps. Precompute model
artifacts outside the engine and pass only the artifact identity and prior information into the
strategy.

## Register Opening Targets Explicitly

An opening target is a `CanonicalTargetIntent` whose effective phase is `pre_open`. Set all of these
fields explicitly:

- `decision_time` in UTC
- `information_cutoff` no later than the decision time
- the effective session and `pre_open` phase
- target measure and signed values
- rounding and residual policies
- an idempotency key and typed reason
- a position-rule policy identifier when rules apply

The decision time and information cutoff must precede the venue opening cutoff. A target registered
after the opening event is rejected. Client opening execution uses the official open supplied by the
opening event. Broker-native opening execution requires the venue's declared opening-auction
capability and submission before that event.

For a client opening target, the feed's event time must identify the scheduled open of
the effective session. The first observation at 09:35 is ineligible for a 09:30 open,
even if its bar includes an opening price. The calendar determines the instant, including
overnight sessions. A right-labelled or completed closing bar does not identify that instant.

Paper and live routing also require a configured `max_data_staleness_seconds`. Live checks
elapsed time from the open through validation and again before each child submission. A
configured provider event age limit still applies to typed feeds. A client order can fill
at a different price from the official open. For historical shadow research, a session
label can supply the date of a daily open. With `calendar=None`, shadow replay uses the
observation itself. Neither convention authorizes external opening orders.

Live records missed openings as `opening_target_expired` and saves those IDs as processed.
They will not run on restart. A later session needs its own target. Missing prices in any
due target stop the batch before submission. If a batch was already staged when the window
expired, reconcile it as an interrupted batch before restarting.

### Stock targets and instrument terms

Keep using `CanonicalTargetIntent` for existing stock portfolios with `keep_cash`
or `reject`. This path assumes unit shares. Use uppercase stock symbols or share
classes such as `BRK.B`. Live rejects dated futures codes and continuous series
such as `MESZ26` and `MES.c.0`. A plain ticker can also refer to a different
product, so use explicit terms whenever identity matters.

For explicit terms, install a version of ML4T Specs that exports
`InstrumentBinding`, `BoundTargetIntent` and `size_target_orders`. Specs 0.2.1
supports the legacy path only. A configured catalog requires bound targets for
the entire account. Supply independently verified terms keyed by symbol to
`SafeBroker` and use a separate state file when changing modes.

```python
from ml4t.live import LiveRiskConfig, SafeBroker
from ml4t.specs import BoundTargetIntent

safe = SafeBroker(
    adapter,
    LiveRiskConfig(execution_mode="shadow", state_file="bound-stocks.json"),
    instrument_catalog=verified_stocks,
)

# In the strategy's on_prepare callback
broker.register_target_intent(BoundTargetIntent(intent, tuple(decision_terms)))
```

Both shadow and IB accept whole-share USD equities only. For IB, supply an
explicit `account` and `stock_contract_ids` keyed by symbol to `IBBroker`.
Live checks each qualified stock against its expected IB contract ID. A changed
account, client, contract ID or economic binding blocks restart. Retain the
original configuration and reconcile any open orders before changing these values.

Bound targets use shared sizing for lot increments, current holdings and
`largest_remainder` on eligible long-only weight targets. A positive `fee_bps`
reserves costs and debits shadow cash on each opening fill. Other execution
cost assumptions and latency must be zero. Restart with the same execution
policy. IB fills and fees remain venue outcomes.

For a bound shadow target, set `liquidity_fraction` below one to cap each
opening fill at a fraction of the quoted size. This requires unit increments
and an event-time quote at the exchange open. Supply the observed `ask_size`
for purchases and `bid_size` for sales. A daily bar or total volume cannot
establish opening liquidity. Missing or invalid sizes block the entire batch.
Live rounds down to whole shares and cancels any remainder, including the
whole order at zero size. Only filled shares incur commission. If
`allow_partial_fills=False`, insufficient size blocks the entire batch.
For IB use `liquidity_fraction=1` and `allow_partial_fills=True` because the
venue controls how much fills.

Live requires opening prices for the whole portfolio and no outstanding orders
before it sends a child. It checks risk limits, gross stock exposure against
equity and available funds for new exposure and fees. In paper and live modes,
the gross risk limit also reserves each earlier child as a working order.
Expected proceeds from another child cannot fund a purchase. Reduce first and
reconcile those fills before reusing the capital.

Live saves the planned children before submitting an opening batch. If the
process stops before it saves completion, a restart raises `LiveIntentError`.
Preserve the state file and compare the target with the broker's working orders,
fills and positions before resuming. An absent acknowledgement does not prove
the order failed. Live cannot automatically resolve an interrupted batch.
For interruptions on older versions, reconcile before upgrading because the
old state may have no record of an attempted submission.

## Record Execution And Position Policies

Outcome comparisons require the same versioned execution policy. Record the market fill phase,
fees, spread, slippage, impact, latency, liquidity fraction, partial-fill rule, order behaviors, and
bar-path policy. The default ambiguous-bar behavior is `reject_ambiguous`; do not select an OHLC
path after observing the bar.

Attach position-rule definitions to the canonical target by policy identifier. Stop-loss,
take-profit, trailing, time-exit, scaled-exit, and composed rules retain activation, entry,
water-mark, remaining-quantity, action, and exit-reason state. Recovery restores this state before
another intent can be accepted.

## Verify The Port

Run both real engine dispatch paths on the same completed-event tape. Compare:

1. lifecycle callback names, phases, and event times
2. complete serialized `CanonicalTargetIntent` values
3. child-order intents under the same execution policy
4. position-rule state transitions
5. final fills only when execution assumptions and starting state also match

Signal equality alone does not pass this check. A missing callback, different information cutoff,
or different target policy is a migration failure even when both strategies emit `BUY`.

See [Backtest to Live](backtest-to-live.md) for the portability boundary and
[Candidate Qualification](../qualification.md) for the complete package gate.

Run the [installed-candidate comparison](backtest-to-live.md#run-the-installed-candidate-comparison)
to exercise both engine dispatch paths and record the resolved dependency versions. The same
section names the published shadow reference stack; record separate versions for a new parity run.

## Migrate From The Published Beta

The published `0.1.0b3` package remains the prerelease API migration baseline. The first stable
release, `0.1.0`, removed no root export from that release, but the following changes require
review:

- Custom broker implementations must satisfy the complete async broker protocol, including
  connection state, positions, pending orders, cancellation, replacement, and paper-identity
  checks. Strategy-facing brokers also expose canonical target and position-rule operations.
- `AlpacaDataFeed`, `IBDataFeed`, `BarAggregator`, and `OKXFundingFeed` accept an optional bounded
  `queue_capacity`. Configure the capacity when overload policy must be explicit. Alpaca and IB
  feed construction now also requires `experimental=True`; their public imports remain available.
- `BarBuffer.volume` is a float and `update()` accepts fractional volume. Code that serializes or
  validates volume as an integer must accept a finite float.
- Risk limits in `LiveRiskConfig` accept `None` only as an explicit disable value. The beta defaults
  remain numeric. The configuration also adds reducing-risk, persistence-journal, and replacement
  recovery controls.
- `LiveEngine` accepts lifecycle, execution-policy, and maximum-event-age inputs and exposes typed
  runtime state and retained operational transitions.
- Synchronous lifecycle callbacks have a five-second default deadline. An over-deadline callback
  is allowed to finish so it cannot continue mutating state during cleanup, then
  `StrategyCallbackTimeoutError` aborts the run. Set `strategy_callback_timeout_seconds` to an
  explicit positive duration when a reviewed callback legitimately needs longer.
- Remove the beta `halt_on_error` argument. Lifecycle version 1 always stops, finalizes, and
  reraises a strategy exception; the beta flag was ignored and could imply unsupported recovery.
- `LiveRiskConfig` requires an explicit `execution_mode`. The `shadow_mode=True` form remains a
  supported compatibility alias. Replace `shadow_mode=False` with either `execution_mode="paper"` or
  `execution_mode="live"`; the library cannot infer the intended account safely.
- `LiveEngine.strategy_config` is a stable backtest configuration passed to `on_prepare`. Code that
  reads the instance attribute should treat it as configuration owned by the engine.
- Crossed quote events now include `crossed` and `crossed_policy` metadata. Consumers that validate
  exact feed metadata objects must accept these documented keys.
- Alpaca, IB, generic CCXT, and DataBento feeds require an explicit experimental opt-in. Alpaca
  bars and quotes lack complete provider sequences, while IB pending-ticker snapshots can lack both
  provider event time and sequence. These adapters are not part of the stable feed contract.

### Upgrade Persisted Beta State

Keep the state file and its journal files together. Construct `SafeBroker` with the same state and
journal paths and the intended execution mode. Construction validates the complete state and the
journal chain before replacing any file or connecting to a provider.

The supported upgrade paths are:

- The unversioned `0.1.0b3` risk-state object is written as the checksummed version-1 envelope.
  Daily loss, order count, equity watermarks, positions, pending orders, and kill-switch state are
  retained. The selected execution mode is added during this one-time replacement.
- A qualified `0.1.0b4` envelope retains the audit journal and upgrades its unversioned portable
  strategy state to schema version 1. Target and reconciliation records are validated. Child
  decision and effective sessions are derived from their target. Position-rule identifiers and
  entry side are restored from the policy and persisted position, while watermarks, exit reason,
  duration, context, filled quantities, and idempotency records remain unchanged.

An invalid journal, corrupt field, ambiguous legacy position side, or unsupported future schema
raises `AuditJournalError` or `CorruptStateError`. The state and journal remain byte-for-byte
unchanged, and no broker method or strategy callback runs. Do not retry after editing the state by
hand. Restore the original files and resolve the reported incompatibility first.

## Compatibility After The First Stable Release

`compatibility-policy.toml` defines the enforceable contract. A stable symbol, callable signature,
default, protocol member, dataclass field, enum value, exception base, CLI argument, entry point, or
persisted schema cannot change without an intentional baseline update and migration record.

An incompatible removal requires a `DeprecationWarning` through at least one prior minor release,
this guide must identify the replacement, and removal requires a major release. A security or
financial-safety correction may use the policy's urgent exception only when the release notes state
the incompatibility, explain why the normal interval is unsafe, and provide the safe migration.

## Select An Execution Destination Explicitly

Stable releases reject `SafeBroker` construction unless `LiveRiskConfig.execution_mode` is
set to `"shadow"`, `"paper"`, or `"live"`. The old `shadow_mode=False` default could route an order
to whichever account a provider happened to expose, so preserving that behavior would create a
financial-safety risk.

Replace `LiveRiskConfig(shadow_mode=True)` with `LiveRiskConfig(execution_mode="shadow")`. Replace
`LiveRiskConfig(shadow_mode=False)` with `execution_mode="paper"` or `execution_mode="live"` after
choosing the intended destination. `shadow_mode=True` remains a supported compatibility alias for
shadow execution, but new code should use `execution_mode`.

Paper and live execution also require the connected broker identity to match the selected mode.
Alpaca checks the official endpoint and client sandbox setting. IB checks the standard paper or live
port, the managed-account form, and, for live execution, an explicitly configured `IB_ACCOUNT` or
`ML4T_IB_ACCOUNT`. A mismatch fails before persistence or an order API call.

Risk-state files record their execution mode. Use a separate state-file path for each destination.
Reusing a shadow or paper state file for another destination is rejected before the broker connects.
