# Installation

## Requirements

- Linux, macOS, or Windows
- Python 3.12, 3.13, or 3.14
- A supported broker or data source for live use
- `ml4t-backtest` is installed automatically as a package dependency

The Live 0.2 candidate requires Python `>=3.12,<3.15`. Its calendar dependencies currently require
NumPy `<2.5` and Pandas `<3.1` under the strict warning contract; NumPy 2.4.6 does not declare
Python 3.15 support. Monthly three-OS diagnostic probes resolve the complete dependency set and
exercise the public Hong Kong calendar. Those probes do not qualify normal Python 3.15 installation
or replace the supported-version, artifact or provider gates. The [scoped compatibility decision](https://github.com/ml4t/ecosystem/blob/56d42098ff91c80c3318d4677c6dc2f178706cf7/decisions/0018-live-020-python315-calendar-wait.md)
records the Live 0.2 boundary, expiry and upstream review triggers. Published Live 0.1.3 is unchanged.

## Install From PyPI

```bash
uv add ml4t-live
```

## Upgrade an existing installation securely

The Live candidate with CCXT 4.5.98 removes `orjson` from its required dependencies. CCXT uses
`orjson` whenever it is installed, including when an older installation has left it behind.
Affected versions have known vulnerabilities in JSON encoding and decoding. Use a fresh dedicated
environment when moving from an older release.

Stop the existing Live process and keep its strategy configuration, risk state and execution
journal for the new environment. Create the new environment at an unused path:

```bash
uv venv --python 3.12 .venv-live-next
uv pip install --python .venv-live-next ml4t-live 'ccxt>=4.5.98'
uv pip check --python .venv-live-next
uv pip list --python .venv-live-next
```

The CCXT minimum ensures the install fails if the updated Live release is unavailable. Check that
`orjson` is absent from the installed package list. Audit the complete new environment with your
deployment's dependency security checks before switching to it. Keep the old environment until the
new installation is verified; follow the [operator guide](../user-guide/operator-guide.md) for
reconciliation and startup in shadow mode.

If an in-place upgrade is necessary, use these commands only in a dedicated Live environment where
no other application requires `orjson`. Replace `.venv` with the existing environment path.

```bash
uv pip install --python .venv --upgrade-package ml4t-live ml4t-live 'ccxt>=4.5.98'
uv pip uninstall --python .venv orjson
uv pip check --python .venv
uv pip list --python .venv
```

An ordinary upgrade alone can retain `orjson`. Verify its removal, dependency consistency and a
clean audit of all installed packages before restarting. If another requirement needs `orjson`,
use the new dedicated environment instead. Both upgrade paths are exercised against installed
candidate wheels in Live's dependency qualification.

## Optional Add-Ons

`ml4t-live` installs the stable-supported broker/feed stack used by the package. The DataBento SDK is
available only through the bounded optional extra for deliberate experimental evaluation:

```bash
uv add 'ml4t-live[experimental]'
```

## Install From Source

```bash
git clone https://github.com/ml4t/live.git
cd live
uv sync --all-extras --dev
```

## Broker Setup

### Interactive Brokers

1. Install and launch TWS or IB Gateway
2. Enable API access in the IB settings
3. Use port `7497` for paper trading or `7496` for live trading

```python
from ml4t.live import IBBroker

broker = IBBroker(
    host="127.0.0.1",
    port=7497,
    client_id=1,
)
```

### Alpaca

1. Create an Alpaca account
2. Generate API credentials
3. Start with `paper=True`

```python
from ml4t.live import AlpacaBroker

broker = AlpacaBroker(
    api_key="YOUR_API_KEY",
    secret_key="YOUR_SECRET_KEY",
    paper=True,
)
```

## Verify Installation

```python
from ml4t.live import (
    AlpacaBroker,
    AlpacaDataFeed,
    BarAggregator,
    IBBroker,
    LiveEngine,
    LiveRiskConfig,
    SafeBroker,
)

print("ml4t-live imports succeeded")
```

## What To Do Next

After installation, the recommended first run is:

1. Follow the [Quickstart](quickstart.md) with `execution_mode="shadow"`.
2. Read [Backtest to Live](../user-guide/backtest-to-live.md) if you are porting an existing strategy.
3. Configure the [broker](../user-guide/brokers.md) and [feed](../user-guide/feeds.md) pages that match your deployment path.
4. Use the [Book Guide](../book-guide/index.md) to map chapter examples back to the library APIs.
