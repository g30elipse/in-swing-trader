# in-swing-trader

A discipline coach and record-keeper for swing trades on the NSE. Paper money first, real prices, real
charges, a written plan before every entry and a postmortem after every exit.

It is a [Claude Code](https://claude.com/claude-code) skill, and the scripts also work on their own from a
terminal. Free data, no API key, no broker connection, nothing to install beyond Python 3.9.

> **It does not place orders and it does not give advice.** Scan results are a shortlist to research, not
> recommendations. The author is not a SEBI-registered adviser or research analyst.

## Does the scan find winners?

Not on the evidence so far. A one-year check on the Nifty 500 (27 Nov 2025 to 20 Nov 2026, 49 weekly dates,
20-session hold, charges included):

| Group | Average per date | |
|---|---|---|
| 696 stocks the scan picked | -0.23% | ± 0.66 |
| Other uptrending stocks, no setup | +0.35% | ± 0.56 |

The gap is within noise, the year was choppy, and only one exit rule was tried. The universe is today's
Nifty 500, so stocks that dropped out are missing. That is neither proof for nor against the patterns, and it
is the reason this project is built around the gate and the journal instead of the scanner.

## What it does

| Module | What you get |
|---|---|
| **Market regime** | Nifty 500 trend, India VIX and breadth give GREEN (entries allowed), AMBER (half size) or RED (no new entries) |
| **Position sizer** | Share count with STT, stamp duty, exchange, SEBI, GST, DP and brokerage inside your maximum loss |
| **Pre-trade gate** | No written thesis, stop-loss or correct size means NO_GO, and the refusal is logged |
| **Journal** | Plan frozen at entry, fills taken from NSE prices, lesson recorded at exit, weekly metrics |

There is also a scanner for volatility contraction, cup-with-handle, short-base and breakout setups. It leaves
out stocks under ASM, GSM or ESM, trade-to-trade series, 2% and 5% circuit bands, and thinly traded names.

## Quick start

```bash
git clone https://github.com/g30elipse/in-swing-trader.git
cd in-swing-trader
```

**With Claude Code:** run `claude` in the folder. The skill loads by itself. Then ask, for example:

- "Start my paper journal with 5 lakh and 1% risk"
- "Check my paper trades and run tonight's scan"
- "Can I take this trade?"
- "Do my weekly review"

To use it in every project, copy `.claude/skills/india-swing-trading` to `~/.claude/skills/`.

**From a terminal:**

```bash
S=.claude/skills/india-swing-trading/scripts

python3 $S/swing.py regime
python3 $S/swing.py scan --capital 500000 --risk-pct 1
python3 $S/swing.py size --capital 500000 --risk-pct 1 --entry 1250 --stop 1190 --gap-pct 10
```

The first scan of a session downloads about 500 price histories and takes about a minute. Later runs use a
cache in `~/.cache/india-swing-trading`.

## The routine

Run it in the evening, after NSE publishes the day's prices (about 7 pm IST).

```bash
python3 $S/journal.py init --capital 500000 --risk-pct 1    # once
python3 $S/journal.py status                                # fills, stop-outs, what needs attention
python3 $S/journal.py plan --symbol SYMBOL --setup vcp --entry 1250 --stop 1190 \
  --thesis "Why this stock, why now" --invalidation "What would prove the idea wrong" \
  --results-date 2027-02-10
python3 $S/journal.py raise-stop --id T001 --stop 1240
python3 $S/journal.py exit --id T001 --reason "No progress in 20 sessions"
python3 $S/journal.py postmortem --id T001 --followed-plan yes --lesson "What to do differently"
python3 $S/journal.py review                                # weekly
```

A plan that is not ready looks like this:

```text
NO_GO: SYMBOL
- No written thesis (at least 40 characters: why this stock, why now)
- No invalidation (at least 20 characters: what proves the idea wrong)
- No stop-loss
```

The gate also refuses a trade when:

- the regime is RED
- the stop is more than 8% away
- the size is larger than your risk allows
- NSE has the stock under surveillance or restriction
- results are due within 28 days
- you already hold the stock, lack the paper cash, or would pass 6% total open risk
- your last closed trade has no postmortem

## How paper fills work

You cannot type in a fill price. Fills come from NSE daily prices after the plan was written.

- **Breakout entry** (above the last close): a buy-stop with a limit 1% higher. If it opens above the limit,
  there is no trade.
- **Pullback entry** (at or below the last close): a limit buy.
- **Not reached in 5 sessions**, or opens below the stop: the plan lapses.
- **Stop:** filled at the stop, or at the open if the price gaps below it. A stock locked at its lower circuit
  cannot be sold that day.
- **Entry and stop on the same day**, order unknown: counted as a loss.
- **Stops only move up.** Splits are handled. Dividends are ignored.

Fills assume the exact trigger price and full quantity, so real trading will do slightly worse.

## Where the data comes from

| Data | Source |
|---|---|
| Price history, adjusted for splits | Yahoo Finance (unofficial) |
| Latest sessions, delivery volume | NSE daily bhavcopy |
| Index members, circuit bands, surveillance flags | NSE archive files |

Everything is fetched when you run it, and no market data is stored in this repo. These are free public
endpoints that can change or stop without notice; check their terms for your use.

Not covered: company news, results dates and FII/DII flows. Look those up yourself, or let Claude search.

Charges, tax, circuit bands and session timings, with sources and the date they were checked, are in
[india_market_rules.md](.claude/skills/india-swing-trading/references/india_market_rules.md). Charges are the
constants at the top of `swing.py`; re-check them after each Union Budget.

## Tests

No network needed:

```bash
python3 $S/test_swing.py
python3 $S/test_journal.py
```

## Layout

```text
.claude/skills/india-swing-trading/
  SKILL.md                 instructions Claude follows
  references/              Indian market rules and sources
  scripts/swing.py         regime, scan, size
  scripts/journal.py       gate, paper fills, review
  scripts/nse_data.py      NSE and Yahoo data
  scripts/vcp_core/        pattern detection from upstream, unmodified
```

Your trades go to `journal/` and reports to `reports/`. Both are in `.gitignore`, so they stay on your machine.
Back up `journal/paper.jsonl` yourself.

## Licence and credits

[MIT](LICENSE).

Pattern detection in `scripts/vcp_core/` comes from
[tradermonty/claude-trading-skills](https://github.com/tradermonty/claude-trading-skills), © 2026 TraderMonty,
under the [MIT licence](.claude/skills/india-swing-trading/scripts/vcp_core/LICENSE).
