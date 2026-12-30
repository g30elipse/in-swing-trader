# Indian market rules for swing trades

Checked 30 December 2026. Re-check charges and tax after each Union Budget.

## Charges, equity delivery on NSE

| Charge | Rate | Side |
|---|---|---|
| STT | 0.1% | both |
| Stamp duty | 0.015% | buy |
| NSE transaction | 0.00307% | both |
| SEBI fee | Rs 10 per crore | both |
| GST | 18% of brokerage + transaction + SEBI | both |
| DP charge | Rs 15.34 per stock per sell day, any quantity | sell |
| Brokerage | Rs 0 at Zerodha; many brokers charge up to about Rs 20 per order | both |

A round trip costs about 0.22% plus the DP charge, which is 0.15% on a Rs 10,000 position but trivial on
Rs 1 lakh. Source: https://zerodha.com/charges. The constants are at the top of `swing.py`.

## Tax (FY 2026-27)

- Held 12 months or less: 20% on gains (s.196, Income-tax Act 2025), plus cess and surcharge.
- Held longer: 12.5% above Rs 1.25 lakh a year.
- Source is a secondary guide (https://calcguru.in/capital-gains-tax-guide-india/); the official page
  could not be read. Confirm with a CA before filing. Very frequent trading may be treated as business income.

## Circuit bands

- Bands are 2%, 5%, 10% or 20% of the previous close. A stock locked at the lower band has no buyers, so
  **a stop-loss does not fill**. That is why the scan reports gap loss.
- F&O stocks ("No Band" in NSE's list) have no fixed band. Theirs starts at 10% and can widen.
- NSE band list: https://nsearchives.nseindia.com/content/equities/sec_list.csv

## Surveillance

- **ASM** (long and short term), **GSM**, **ESM**: higher margins, tighter bands and, at later stages,
  trade-to-trade or periodic auctions. Stocks enter with little notice, often right after a sharp run-up,
  which is just when momentum screens pick them.
- **BE / BZ series**: trade-to-trade, delivery compulsory, no same-day exit. BZ also means non-compliant.
- Daily file: `https://nsearchives.nseindia.com/content/cm/REG1_IND<ddmmyy>.csv`. In it `100` means **not**
  flagged; any other value, including `0`, means flagged.

## Session timings (since 3 August 2026)

| | F&O stocks | Other stocks |
|---|---|---|
| Continuous trading | 9:15 to 15:15 | 9:15 to 15:30 |
| Closing auction | 15:15 to 15:35, within 3% of reference | none |
| Close is | auction price | volume-weighted average of the last 30 minutes |

**Stop-loss orders are not accepted in the closing auction.** For F&O stocks, act on "exit on close"
decisions before 15:15. Source: https://adityatrading.in/closing-auction-session-cas/, citing NSE circular
CMTR/73362.

## Orders and settlement

- Settlement is T+1. Selling before shares reach your demat (BTST) risks an auction penalty if the seller
  defaults on delivery to you.
- Tick size: Rs 0.01 under 250; 0.05 to 1,000; 0.10 to 5,000; 0.50 to 10,000; 1 to 20,000; 5 above. NSE
  resets a stock's tick periodically, so one that just crossed a slab may still use the old tick.
- GTT orders rest at the broker, not the exchange, and a limit leg can be jumped by a gap. Selling from
  demat needs DDPI or a TPIN approval; set that up before relying on a GTT stop. Confirm with your broker.

## NSE weekday holidays 2027

26 Jan, 10 Mar, 22 Mar, 26 Mar, 14 Apr, 15 Apr, 19 Apr, 17 May, 16 Jun, 29 Oct (Muhurat session that evening
to be announced). Source: NSE circular CMTR/78111. The scan does not need this list; it follows NSE's published files.

## Data traps the scripts handle

- NSE serves a copy of the previous session's bhavcopy under weekend and holiday dates. Trust `DATE1`.
- Yahoo returned nulls for the latest session on about a third of stocks; NSE's bhavcopy fills them.
- Yahoo adds zero-volume candles on some holidays and a half-finished one during market hours.

## Origin

Adapted from https://github.com/tradermonty/claude-trading-skills (MIT) at commit bb99b25. Pattern detection
in `scripts/vcp_core/` is copied unmodified from its `vcp-screener`; the data layer, filters, regime, costs,
sizing, gate and journal are new. Its `drawdown-circuit-breaker` and `pre-trade-discipline-gate` assume the NYSE calendar,
so do not use them for NSE. `exit-manager` works on percentages and is market-neutral.
