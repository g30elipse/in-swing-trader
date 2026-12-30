#!/usr/bin/env python3
"""Indian (NSE) swing-trade scanner and position sizer. Standard library only. Places no orders.

  python3 swing.py regime
  python3 swing.py scan [--universe nifty500] [--symbols TCS INFY] [--capital 500000 --risk-pct 1]
  python3 swing.py size --capital 500000 --risk-pct 1 --entry 1250 --stop 1190
"""

import argparse
import json
import math
import shutil
import sys
from collections import Counter
from pathlib import Path
from statistics import median

sys.path.insert(0, str(Path(__file__).resolve().parent / "vcp_core"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import nse_data as nse  # noqa: E402
from calculators.breakout_today_calculator import (  # noqa: E402
    calculate_breakout_today,
    calculate_early_entry,
)
from calculators.execution_state import compute_execution_state  # noqa: E402
from calculators.pivot_proximity_calculator import calculate_pivot_proximity  # noqa: E402
from calculators.relative_strength_calculator import (  # noqa: E402
    calculate_relative_strength,
    rank_relative_strength_universe,
)
from calculators.setup_candidate_calculator import calculate_setup_candidate  # noqa: E402
from calculators.trend_template_calculator import calculate_trend_template  # noqa: E402
from calculators.vcp_pattern_calculator import calculate_vcp_pattern  # noqa: E402
from calculators.volume_pattern_calculator import calculate_volume_pattern  # noqa: E402
from scorer import calculate_composite_score  # noqa: E402

# Statutory + NSE charges on equity delivery, as fractions of traded value.
# Source: zerodha.com/charges, read 2026-12-30. Re-check after each Union Budget.
STT = 0.001  # buy and sell
STAMP = 0.00015  # buy only
EXCHANGE_TXN = 0.0000307  # NSE
SEBI_FEE = 0.000001
GST = 0.18  # on brokerage + exchange + SEBI
DP_CHARGE = 15.34  # Rs per scrip per sell day, any quantity

MIN_PRICE = 50.0  # Rs
MIN_TURNOVER_CR = 10.0  # Rs crore, 50-session median
MIN_BARS = 200
MAX_STOP_PCT = 8.0
TURNOVER_SHARE = 0.01  # own at most 1% of a normal day's turnover, so the exit is possible
CRORE = 1e7
MIN_RANK_POOL = 100  # below this an RS percentile or breadth reading is meaningless
RISK_FACTOR = {"GREEN": 1.0, "AMBER": 0.5, "RED": 0.0}  # position size by market regime
ENTRY_SLIP_PCT = 1.0  # a buy-stop is a trigger plus a limit this far above it


# ------------------------------------------------------------------ money


def tick(price: float) -> float:
    """NSE cash-market tick size (slabs effective 15 April 2025)."""
    for limit, size in ((250, 0.01), (1000, 0.05), (5000, 0.10), (10000, 0.50), (20000, 1.0)):
        if price < limit or (limit > 250 and price == limit):
            return size
    return 5.0


def to_tick(price: float, up: bool) -> float:
    t = tick(price)
    n = price / t
    return round((math.ceil(n - 1e-6) if up else math.floor(n + 1e-6)) * t, 2)


def buy_rate() -> float:
    return STT + STAMP + (EXCHANGE_TXN + SEBI_FEE) * (1 + GST)


def sell_rate() -> float:
    return STT + (EXCHANGE_TXN + SEBI_FEE) * (1 + GST)


def size_position(
    capital, entry, stop, risk_pct, max_position_pct=20.0, turnover_cr=None, gap_pct=20.0, brokerage=0.0
) -> dict:
    """Whole shares such that a stop-out, charges included, costs at most risk_pct of capital."""
    vals = [capital, entry, stop, risk_pct, max_position_pct, gap_pct]
    if not all(math.isfinite(v) and v > 0 for v in vals) or brokerage < 0:
        raise ValueError("capital, entry, stop, risk-pct, max-position-pct and gap-pct must be positive")
    if stop >= entry:
        raise ValueError("stop must be below entry (long delivery trades only)")
    if risk_pct > 2:
        raise ValueError("risk-pct above 2% of capital per trade is refused; use 0.5-1")
    fixed = DP_CHARGE + 2 * brokerage * (1 + GST)
    per_share = (entry - stop) + entry * buy_rate() + stop * sell_rate()
    caps = {
        "risk": (capital * risk_pct / 100 - fixed) / per_share,
        "max position": capital * max_position_pct / 100 / entry,
    }
    if turnover_cr is not None:
        caps["liquidity"] = turnover_cr * CRORE * TURNOVER_SHARE / entry
    binding = min(caps, key=caps.get)
    qty = max(0, math.floor(caps[binding] + 1e-9))
    if qty == 0:
        return {"qty": 0, "binding": binding, "note": f"0 shares: {binding} limit is too small"}
    loss = qty * per_share + fixed
    r = loss / qty  # all-in risk per share

    def net_exit(profit_per_share):  # sell price that nets this profit after every charge
        cost = entry * (1 + buy_rate()) + fixed / qty + profit_per_share
        return to_tick(cost / (1 - sell_rate()), up=True)

    return {
        "qty": qty,
        "binding": binding,
        "position_value": round(qty * entry, 2),
        "position_pct": round(qty * entry / capital * 100, 1),
        "loss_at_stop": round(loss, 2),
        "loss_pct": round(loss / capital * 100, 2),
        "charges_at_stop": round(qty * (per_share - (entry - stop)) + fixed, 2),
        "breakeven": net_exit(0),
        "target_2r": net_exit(2 * r),
        "target_3r": net_exit(3 * r),
        "gap_pct": gap_pct,
        "gap_loss": round(qty * entry * gap_pct / 100, 2),
        "gap_loss_pct": round(qty * entry * gap_pct / capital, 2),
    }


def entry_limit(entry: float, close: float) -> float:
    """Worst price we accept. Sizing uses it, so a slipped fill still fits the maximum loss."""
    return to_tick(entry * (1 + ENTRY_SLIP_PCT / 100), up=False) if entry > close else entry


# ------------------------------------------------------------------ market regime


def distribution_days(index_bars: list) -> int:
    """Closes down >=0.2% on higher volume in 25 sessions, dropped once the index gains 5%."""
    count = 0
    for i in range(min(25, len(index_bars) - 1)):
        b, prev = index_bars[i], index_bars[i + 1]
        fell = b["close"] / prev["close"] - 1 <= -0.002 and b["volume"] > prev["volume"] > 0
        if fell and max(x["close"] for x in index_bars[: i + 1]) < b["close"] * 1.05:
            count += 1
    return count


def market_regime(index_bars: list, vix, histories: dict) -> dict:
    closes = [b["close"] for b in index_bars]
    dma50, dma200 = sum(closes[:50]) / 50, sum(closes[:200]) / 200
    pool = [[b["close"] for b in h] for h in histories.values() if len(h) >= 200]
    breadth = None
    if len(pool) >= MIN_RANK_POOL:
        breadth = {
            n: round(100 * sum(c[0] > sum(c[:n]) / n for c in pool) / len(pool), 1) for n in (50, 200)
        }
    above50, above200 = closes[0] > dma50, closes[0] > dma200
    # Without breadth (small watchlist) the index trend decides alone, and never says GREEN.
    b50 = breadth[50] if breadth else None
    if (not above200 and (b50 is None or b50 < 40)) or (b50 is not None and b50 < 25):
        posture = "RED"
    elif above50 and b50 is not None and b50 >= 50 and (vix is None or vix < 20):
        posture = "GREEN"
    else:
        posture = "AMBER"
    return {
        "posture": posture,
        "index_date": index_bars[0]["date"],
        "nifty500": round(closes[0], 1),
        "vs_50dma_pct": round((closes[0] / dma50 - 1) * 100, 1),
        "vs_200dma_pct": round((closes[0] / dma200 - 1) * 100, 1),
        "breadth_above_50dma_pct": b50,
        "breadth_above_200dma_pct": breadth[200] if breadth else None,
        "distribution_days_25": distribution_days(index_bars),
        "india_vix": round(vix, 1) if vix else None,
    }


# ------------------------------------------------------------------ one stock


def turnover_cr(bars: list) -> float:
    """Median, not mean, so one block deal cannot make an illiquid stock look liquid."""
    return median(b["close"] * b["volume"] for b in bars[:50]) / CRORE


def trend(bars: list, rs_rank: int) -> dict:
    year = bars[:252]
    quote = {
        "price": bars[0]["close"],
        "yearHigh": max(b["high"] for b in year),
        "yearLow": min(b["low"] for b in year),
    }
    return calculate_trend_template(bars, quote, rs_rank=rs_rank)


def base_low(setup: dict) -> float:
    """Low of the final contraction / handle / short base, from the depth the detector reports."""
    kind = setup["setup_type"]
    depth = {
        "vcp": lambda: setup["vcp_traits"]["depths_pct"][-1],
        "cup_with_handle": lambda: setup["cup"]["pause_depth_pct"],
        "short_base": lambda: setup["short_base"]["depth_pct"],
    }[kind]()
    return setup["pivot_price"] * (1 - depth / 100)


def find_setup(bars: list, vcp: dict):
    """(status, setup name, pivot, stop reference low) or None when nothing is at a buy point."""
    close = bars[0]["close"]
    today = calculate_breakout_today(bars)
    if today["triggered_today"]:
        before = calculate_setup_candidate(bars[1:261])  # the base as it stood yesterday
        return "BREAKOUT", before["setup_type"], today["pivot_price"], base_low(before)
    early = calculate_early_entry(bars)
    if early["triggered_today"]:
        low = min(b["low"] for b in bars[1 : 1 + early["pause_days"]])
        return "EARLY BREAKOUT", "tight_pause", early["pause_high"], low
    setup = calculate_setup_candidate(bars)
    if setup["candidate"]:
        name, pivot, low = setup["setup_type"], setup["pivot_price"], base_low(setup)
    elif vcp["valid_vcp"] and -8 <= (close / vcp["pivot_price"] - 1) * 100 <= 3:
        name, pivot, low = "vcp", vcp["pivot_price"], vcp["contractions"][-1]["low_price"]
    else:
        return None
    return ("LOW-VOLUME BREAK" if close > pivot else "AT PIVOT"), name, pivot, low


def score_stock(bars: list, tt: dict, rs: dict, vcp: dict) -> float:
    """Upstream's 0-100 VCP composite. Describes base quality only; not a buy signal."""
    vol = calculate_volume_pattern(bars[:120], vcp["pivot_price"], vcp["contractions"])
    low = vcp["contractions"][-1]["low_price"] if vcp["contractions"] else None
    broke = vol.get("breakout_volume_detected", False)
    prox = calculate_pivot_proximity(bars[0]["close"], vcp["pivot_price"], low, broke)
    state = compute_execution_state(
        prox["distance_from_pivot_pct"], bars[0]["close"], tt["sma50"], tt["sma200"],
        tt["sma200_distance_pct"], low, broke,
    )["state"]
    return calculate_composite_score(
        tt["score"], vcp["score"], vol["score"], prox["score"], rs["score"],
        vcp["valid_vcp"], state, wide_and_loose=vcp["wide_and_loose"],
    )["composite_score"]


def analyze(sym, bars, rs, rs_rank, bhav, session):
    """Candidate dict, or a string saying which filter rejected the stock."""
    if len(bars) < MIN_BARS:
        return "short history"
    close = bars[0]["close"]
    liquidity = turnover_cr(bars)
    if close < MIN_PRICE or liquidity < MIN_TURNOVER_CR:
        return "price/liquidity"
    tt = trend(bars, rs_rank)
    if not tt["passed"]:
        return "not in Stage 2 uptrend"
    vcp = calculate_vcp_pattern(bars, t1_depth_min=10.0, contraction_ratio=0.70)
    found = find_setup(bars, vcp)
    if not found:
        return "no base at pivot"
    status, setup, pivot, low = found
    entry = to_tick(close if close > pivot else pivot + tick(pivot), up=True)
    stop = to_tick(low * 0.99, up=False)
    risk = (entry - stop) / entry * 100
    if risk > MAX_STOP_PCT:
        return f"stop wider than {MAX_STOP_PCT:g}%"
    # Rupees taken for delivery (not squared off intraday). Value, not shares, so splits cancel out.
    delivered = [
        b["close"] * b["volume"] * b["delivery_pct"]
        for b in (bhav[d][sym] for d in bhav if sym in bhav[d])
        if b["delivery_pct"] is not None
    ]
    past = delivered[1:]
    return {
        "symbol": sym,
        "status": status,
        "setup": setup,
        "close": close,
        "pivot": round(pivot, 2),
        "entry": entry,
        "stop": stop,
        "stop_pct": round(risk, 1),
        "rs_rank": rs_rank,
        "score": score_stock(bars, tt, rs, vcp),
        "strict_vcp": vcp["valid_vcp"],
        "above_50dma_pct": tt["sma50_distance_pct"],
        "volume_ratio": round(bars[0]["volume"] / (sum(b["volume"] for b in bars[1:51]) / 50), 2),
        "delivery_pct": bhav[session][sym]["delivery_pct"],
        "delivered_x": round(delivered[0] / (sum(past) / len(past)), 2) if past else None,
        "base_depth_pct": round((1 - low / pivot) * 100, 1),
        "turnover_cr": round(liquidity, 1),
    }


# ------------------------------------------------------------------ scan


def open_session() -> tuple:
    """(bhavcopies, newest published session). Clears the price cache of earlier sessions."""
    bhav = nse.load_bhavcopies()
    session = next(iter(bhav))
    for old in nse.CACHE.glob("20??-??-??"):  # only our own dated folders, ~30 MB per session
        if old.name < session:
            shutil.rmtree(old)
    return bhav, session


def load_regime(bhav: dict, session: str, histories=None) -> dict:
    """Nifty 500 regime, computed once per session. About a minute if nothing is cached yet."""
    path = nse.CACHE / session / "regime.json"
    if path.exists():
        return json.loads(path.read_text())
    if histories is None:
        symbols = list(nse.load_universe("nifty500", session))
        histories, _ = nse.load_history(symbols, bhav, session)
    vix = nse.load_index("^INDIAVIX", session)
    regime = market_regime(
        nse.load_index("^CRSLDX", session), vix[0]["close"] if vix else None, histories
    )
    if len(histories) >= 450:  # do not keep a reading made from a half-failed download
        path.write_text(json.dumps(regime))
    return regime


def scan(args) -> dict:
    bhav, session = open_session()
    if args.symbols:
        universe = {
            s.upper().replace(".NS", ""): {"name": "", "industry": "?"} for s in args.symbols
        }
    else:
        universe = nse.load_universe(args.universe, session)
    flags, flags_date = nse.load_surveillance(session)
    index = nse.load_index("^CRSLDX", session)
    histories, unevaluated = nse.load_history(list(universe), bhav, session)

    rs = {
        s: calculate_relative_strength(h, nse.align(index, h)) for s, h in histories.items()
    }
    rs = rank_relative_strength_universe(rs)
    ranked = len(rs) >= MIN_RANK_POOL
    full = not args.symbols and args.universe == "nifty500"
    regime = load_regime(bhav, session, histories if full else None)
    factor = RISK_FACTOR[regime["posture"]]

    funnel, excluded, picks = Counter(), {}, []
    for sym, bars in histories.items():
        f = flags.get(sym)
        if f is None:
            unevaluated[sym] = "not in NSE's security list"
            continue
        if f["exclude"]:
            excluded[sym] = f["exclude"]
            continue
        rank = rs[sym]["rs_percentile" if ranked else "rs_rank_estimate"]
        res = analyze(sym, bars, rs[sym], rank, bhav, session)
        if isinstance(res, str):
            funnel[res] += 1
            continue
        res.update(universe[sym], fno=f["fno"], band=f["band"], warn=list(f["warn"]))
        if not f["checked"]:
            res["warn"].insert(0, "SURVEILLANCE-UNCHECKED")
        if args.capital and factor:
            res["sizing"] = size_position(
                args.capital, entry_limit(res["entry"], res["close"]), res["stop"],
                args.risk_pct * factor, args.max_position_pct * factor,
                res["turnover_cr"], f["band"] or 10.0, args.brokerage,
            )
        picks.append(res)
    order = {"BREAKOUT": 0, "EARLY BREAKOUT": 1, "AT PIVOT": 2, "LOW-VOLUME BREAK": 3}
    picks.sort(key=lambda p: (order[p["status"]], -p["rs_rank"], p["stop_pct"]))
    mark_focus(picks)
    return {
        "session": session,
        "universe": "custom" if args.symbols else args.universe,
        "surveillance_date": flags_date,
        "coverage": {"requested": len(universe), "evaluated": len(universe) - len(unevaluated)},
        "regime": regime,
        "candidates": picks,
        "rejected": dict(funnel.most_common()),
        "surveillance_excluded": excluded,
        "unevaluated": unevaluated,
        "sizing_inputs": {"capital": args.capital, "risk_pct": args.risk_pct * factor}
        if args.capital and factor else None,
    }


def mark_focus(picks: list) -> None:
    """Upstream's focus rule: RS in the top half, close within -5%/+3% of pivot, base <= 8% deep."""
    if not picks:
        return
    mid = median(p["rs_rank"] for p in picks)
    for p in picks:
        gap = (p["close"] / p["pivot"] - 1) * 100
        p["focus"] = p["rs_rank"] >= mid and -5 <= gap <= 3 and p["base_depth_pct"] <= 8


def regime_line(g: dict) -> str:
    rule = {"GREEN": "entries allowed", "AMBER": "half size", "RED": "no new entries"}[g["posture"]]
    breadth = (f"{g['breadth_above_50dma_pct']}% of stocks above 50-DMA, "
               f"{g['breadth_above_200dma_pct']}% above 200-DMA"
               if g["breadth_above_50dma_pct"] is not None else "breadth unavailable")
    return (f"**Market regime: {g['posture']} ({rule})**. Nifty 500 {g['nifty500']} "
            f"({g['vs_50dma_pct']:+}% vs 50-DMA, {g['vs_200dma_pct']:+}% vs 200-DMA, as of {g['index_date']}); "
            f"{breadth}; India VIX {g['india_vix']}; "
            f"{g['distribution_days_25']} distribution days in 25 sessions.")


def to_markdown(r: dict) -> str:
    g, cov = r["regime"], r["coverage"]
    out = [f"# NSE swing scan: session {r['session']} ({r['universe']})", ""]
    if cov["evaluated"] < 0.95 * cov["requested"]:
        out += [f"> **INCOMPLETE: only {cov['evaluated']} of {cov['requested']} stocks evaluated. "
                "Few or no candidates does not mean no setups.**", ""]
    if r["surveillance_date"] is None:
        out += ["> **NSE surveillance file unavailable: ASM/GSM/ESM status NOT checked.**", ""]
    out += [regime_line(g), "",
        f"Evaluated {cov['evaluated']}/{cov['requested']}. Surveillance file: {r['surveillance_date']}.",
        "",
    ]
    show = [p for p in r["candidates"] if p["focus"] or "BREAKOUT" in p["status"]]
    rest = [p for p in r["candidates"] if p not in show]
    if r["candidates"]:
        out += [f"## Focus: {len(show)} of {len(r['candidates'])} candidates", ""]
        head = ["Symbol", "Status", "Setup", "Close", "Pivot", "Entry", "Stop", "Risk", "RS", "Score",
                "Vol x", "Delivered x", "Rs cr/day", "Flags"]
        sized = r["sizing_inputs"] is not None
        if sized:
            head += ["Qty", "Value", "Loss at stop", "Gap loss"]
        out += ["| " + " | ".join(head) + " |", "|" + "---|" * len(head)]
        for p in show:
            tags = (["F&O"] if p["fno"] else []) + (["strict VCP"] if p["strict_vcp"] else []) + p["warn"]
            row = [p["symbol"], p["status"], p["setup"], p["close"], p["pivot"], p["entry"], p["stop"],
                   f"{p['stop_pct']}%", p["rs_rank"], p["score"], p["volume_ratio"],
                   p["delivered_x"], p["turnover_cr"], ", ".join(tags)]
            if sized:
                z = p["sizing"]
                row += ([z["qty"], f"{z['position_value']:,.0f} ({z['position_pct']}%)",
                         f"{z['loss_at_stop']:,.0f} ({z['loss_pct']}%)",
                         f"{z['gap_loss']:,.0f} ({z['gap_loss_pct']}%)"] if z["qty"] else [0, "-", "-", "-"])
            out.append("| " + " | ".join(str(x) for x in row) + " |")
        if rest:
            out += ["", "Other candidates (entry / stop): " + "; ".join(
                f"{p['symbol']} {p['entry']} / {p['stop']}" for p in rest) + "."]
    else:
        out.append("No candidates.")
    out += ["", "Rejected: " + ("; ".join(f"{v} {k}" for k, v in r["rejected"].items()) or "none") + "."]
    if r["surveillance_excluded"]:
        out.append("Excluded by NSE surveillance/band/series: " + ", ".join(
            f"{s} ({'/'.join(v)})" for s, v in sorted(r["surveillance_excluded"].items())) + ".")
    if r["unevaluated"]:
        out.append("Not evaluated: " + ", ".join(
            f"{s} ({v})" for s, v in sorted(r["unevaluated"].items())) + ".")
    return "\n".join(out) + "\n"


def main() -> None:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = p.add_subparsers(dest="cmd", required=True)
    s, z = sub.add_parser("scan"), sub.add_parser("size")
    sub.add_parser("regime")
    s.add_argument("--universe", choices=nse.UNIVERSES, default="nifty500")
    s.add_argument("--symbols", nargs="+", help="NSE symbols, e.g. RELIANCE M&M; overrides --universe")
    s.add_argument("--output-dir", default="reports")
    for q in (s, z):
        q.add_argument("--capital", type=float, required=q is z, help="trading capital in rupees")
        q.add_argument("--risk-pct", type=float, required=q is z, help="%% of capital lost if stopped out")
        q.add_argument("--max-position-pct", type=float, default=20.0)
        q.add_argument("--brokerage", type=float, default=0.0, help="Rs per order (0 at Zerodha)")
    z.add_argument("--entry", type=float, required=True)
    z.add_argument("--stop", type=float, required=True)
    z.add_argument("--turnover-cr", type=float, help="median daily turnover, Rs crore")
    z.add_argument("--gap-pct", type=float, default=20.0, help="stress gap: the stock's circuit band")
    a = p.parse_args()
    try:
        if a.cmd == "size":
            print(json.dumps(size_position(a.capital, a.entry, a.stop, a.risk_pct, a.max_position_pct,
                                           a.turnover_cr, a.gap_pct, a.brokerage), indent=2))
            return
        if a.cmd == "regime":
            print(regime_line(load_regime(*open_session())))
            return
        if (a.capital is None) != (a.risk_pct is None):
            p.error("--capital and --risk-pct go together")
        if a.capital:  # fail before a one-minute download, not after it
            size_position(a.capital, 100, 95, a.risk_pct, a.max_position_pct, None, 20, a.brokerage)
        result = scan(a)
    except ValueError as e:
        raise SystemExit(f"error: {e}")
    text = to_markdown(result)
    out = Path(a.output_dir)
    out.mkdir(parents=True, exist_ok=True)
    stem = out / f"swing_scan_{result['universe']}_{result['session']}"
    stem.with_suffix(".md").write_text(text, encoding="utf-8")
    stem.with_suffix(".json").write_text(json.dumps(result, indent=2))
    print(text)
    print(f"Saved {stem}.md and .json")


if __name__ == "__main__":
    main()
