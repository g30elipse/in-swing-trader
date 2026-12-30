#!/usr/bin/env python3
"""Paper-trading coach for NSE swing trades: gate, frozen plans, rule-based fills, postmortems.

  journal.py init --capital 500000 --risk-pct 1
  journal.py plan --symbol TITAN --setup vcp --entry 4930 --stop 4582.8 --thesis "..." --invalidation "..."
  journal.py status
  journal.py raise-stop --id T001 --stop 4800
  journal.py exit --id T001 --reason "..."          (also cancels a plan that has not filled)
  journal.py postmortem --id T001 --followed-plan yes --lesson "..."
  journal.py review

Fills are never typed in. They are worked out from NSE daily prices after the order was written.
"""

import argparse
import json
import math
import sys
from datetime import date, datetime, time, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import nse_data as nse  # noqa: E402
import swing  # noqa: E402

PLAN_VALID_SESSIONS = 5
MAX_OPEN_RISK_PCT = 6.0  # of equity, all open and pending trades together
MAX_ENTRY_GAP_PCT = 10.0  # an entry further than this from the last close is a typo or a stale plan
RESULTS_WINDOW_DAYS = 28  # about 20 sessions
MIN_THESIS, MIN_INVALIDATION, MIN_LESSON = 40, 20, 20  # characters
ENOUGH_TRADES = 30


# ------------------------------------------------------------------ log and state


def append(path: Path, events: list) -> None:
    # ponytail: append-only by convention; add hash chaining if someone else must trust the file
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a") as f:
        for e in events:
            f.write(json.dumps(e) + "\n")


def load(path: Path) -> dict:
    """Rebuild everything from the event log. The log is the only source of truth."""
    if not path.exists():
        raise SystemExit(f"No journal at {path}. Start one: journal.py init --capital <Rs> --risk-pct <pct>")
    state = {"account": None, "trades": {}, "no_go": []}
    for n, line in enumerate(path.read_text().splitlines(), 1):
        if not line.strip():
            continue
        try:
            e = json.loads(line)
        except ValueError:
            raise SystemExit(f"{path} line {n} is damaged. Fix or restore it; nothing was changed.")
        kind = e["type"]
        if kind == "account":
            state["account"] = e
        elif kind == "no_go":
            state["no_go"].append(e)
        elif kind == "plan":
            state["trades"][e["id"]] = {"plan": e, "stops": [(e["effective"], e["stop"])]}
        elif kind == "raise_stop":
            state["trades"][e["id"]]["stops"].append((e["effective"], e["stop"]))
        else:  # fill, lapse, exit_order, exit, postmortem
            state["trades"][e["id"]][kind] = e
    return state


def phase(t: dict) -> str:
    if "lapse" in t:
        return "LAPSED"
    if "exit" in t:
        return "CLOSED"
    return "OPEN" if "fill" in t else "PENDING"


def effective_from(now: datetime) -> str:
    """First day an order written now may act on. Once the market has opened, that is tomorrow:
    otherwise a plan could be filled at a price that was already on the screen."""
    day = now.date() if now.time() < time(9, 15) else now.date() + timedelta(days=1)
    return day.isoformat()


# ------------------------------------------------------------------ paper broker


def rebase(bars: list, ref_date: str, ref_close: float) -> list:
    """Oldest-first bars in the plan's own price terms, so a later split does not fake a stop-out."""
    ref = next((b for b in bars if b["date"] == ref_date), None)
    if ref is None:
        raise ValueError(f"no price for the plan date {ref_date}")
    k = ref_close / ref["close"]
    return [
        {"date": b["date"], **{f: round(b[f] * k, 2) for f in ("open", "high", "low", "close")}}
        for b in reversed(bars)
        if b["date"] >= ref_date
    ]


def simulate(t: dict, bars: list) -> list:
    """New fill / lapse / exit events for one trade. `bars` oldest first, starting at the plan date."""
    p, new = t["plan"], []
    if phase(t) in ("LAPSED", "CLOSED"):
        return new
    fill, order = t.get("fill"), t.get("exit_order")
    breakout = p["entry"] > p["ref_close"]  # buy-stop above the market, else a limit buy
    waited = 0

    def stop_on(day):
        return max(s for eff, s in t["stops"] if eff <= day)

    def done(kind, b, **kw):
        new.append({"type": kind, "id": p["id"], "date": b["date"], **kw})

    for prev, b in zip(bars, bars[1:]):
        locked = b["high"] == b["low"]
        ordered = order is not None and order["effective"] <= b["date"]
        if fill is None:
            if b["date"] < p["effective"]:
                continue
            waited += 1
            if ordered:
                done("lapse", b, reason=f"cancelled: {order['reason']}")
                return new
            if waited > PLAN_VALID_SESSIONS:
                done("lapse", b, reason=f"entry not reached in {PLAN_VALID_SESSIONS} sessions")
                return new
            if b["open"] <= p["stop"]:
                done("lapse", b, reason="opened at or below the stop")
                return new
            if breakout:
                if b["open"] > p["limit"]:
                    done("lapse", b, reason=f"opened at {b['open']}, above the limit {p['limit']}")
                    return new
                hit = b["high"] >= p["entry"] and not (locked and b["close"] > prev["close"])
                price = max(b["open"], p["entry"])
            else:
                hit, price = b["low"] <= p["entry"], min(b["open"], p["entry"])
            if not hit:
                continue
            done("fill", b, price=price)
            fill = new[-1]
            if b["low"] <= p["stop"]:
                # Daily bars do not show which came first. Assume the worse unless it is certain.
                certain = price == b["open"] or b["close"] <= p["stop"]
                done("exit", b, price=p["stop"], why="stop", ambiguous=not certain)
                return new
            continue
        if b["date"] <= fill["date"]:
            continue
        if locked and b["close"] < prev["close"]:
            continue  # locked at the lower circuit: no buyers, nothing can be sold
        if ordered:
            done("exit", b, price=b["open"], why="manual", ambiguous=False)
            return new
        stop = stop_on(b["date"])
        if b["low"] <= stop:
            done("exit", b, price=min(b["open"], stop), why="stop", ambiguous=False)
            return new
    return new


def pnl(plan: dict, buy: float, sell: float, brokerage: float) -> float:
    """Net rupees after every charge."""
    q = plan["qty"]
    fixed = swing.DP_CHARGE + 2 * brokerage * (1 + swing.GST)
    return q * (sell - buy - buy * swing.buy_rate() - sell * swing.sell_rate()) - fixed


def r_multiple(plan: dict, buy: float, sell: float, brokerage: float) -> float:
    """Result in units of the loss a clean stop-out would have cost, charges included."""
    return pnl(plan, buy, sell, brokerage) / -pnl(plan, buy, plan["stop"], brokerage)


def books(state: dict) -> dict:
    """Realised equity, free cash and open risk. Pending plans reserve their cash and risk."""
    acc = state["account"]
    fee = acc["brokerage"]
    realised = committed = risk = 0.0
    for t in state["trades"].values():
        p, ph = t["plan"], phase(t)
        if ph == "CLOSED":
            realised += pnl(p, t["fill"]["price"], t["exit"]["price"], fee)
        elif ph in ("OPEN", "PENDING"):
            buy = t["fill"]["price"] if ph == "OPEN" else p["limit"]
            committed += p["qty"] * buy
            risk += max(0.0, -pnl(p, buy, max(s for _, s in t["stops"]), fee))
    equity = acc["capital"] + realised
    return {"equity": equity, "cash": equity - committed, "open_risk": risk}


# ------------------------------------------------------------------ gate


def gate(req: dict, state: dict, regime: dict, flags, close: float, turnover: float, today: date) -> dict:
    """GO only if every rule passes. Reports every failure at once, not just the first."""
    acc, b, why, warn = state["account"], books(state), [], []
    factor = swing.RISK_FACTOR[regime["posture"]]
    if not factor:
        why.append("Market regime is RED: no new entries")
    if regime["breadth_above_50dma_pct"] is None:
        why.append("Market regime could not be measured: breadth unavailable")
    if len((req["thesis"] or "").strip()) < MIN_THESIS:
        why.append(f"No written thesis (at least {MIN_THESIS} characters: why this stock, why now)")
    if len((req["invalidation"] or "").strip()) < MIN_INVALIDATION:
        why.append(f"No invalidation (at least {MIN_INVALIDATION} characters: what proves the idea wrong)")
    unreviewed = [i for i, t in state["trades"].items() if phase(t) == "CLOSED" and "postmortem" not in t]
    if unreviewed:
        why.append(f"Postmortem missing for {', '.join(unreviewed)}")
    if any(t["plan"]["symbol"] == req["symbol"] and phase(t) in ("OPEN", "PENDING")
           for t in state["trades"].values()):
        why.append(f"{req['symbol']} already has an open or pending trade")
    if flags is None or not flags["checked"]:
        why.append("Not in today's NSE surveillance file: ASM/GSM status unknown")
    elif flags["exclude"]:
        why.append(f"NSE restriction: {', '.join(flags['exclude'])}")
    if flags and flags["warn"]:
        warn.append(f"NSE warning: {', '.join(flags['warn'])}")
    results = req["results_date"]
    if results is None:
        warn.append("No results date recorded. Check it: holding through results is a different bet")
    elif today <= results <= today + timedelta(days=RESULTS_WINDOW_DAYS):
        why.append(f"Results on {results} fall inside the holding period")

    entry, stop, qty, sized, limit = req["entry"], req["stop"], 0, None, None
    if abs(entry / close - 1) * 100 > MAX_ENTRY_GAP_PCT:
        why.append(f"Entry {entry} is more than {MAX_ENTRY_GAP_PCT:g}% from the last close {close}")
    if stop is None:
        why.append("No stop-loss")
    elif not 0 < stop < entry:
        why.append("Stop-loss must be below the entry")
    elif (entry - stop) / entry * 100 > swing.MAX_STOP_PCT:
        why.append(f"Stop is {(entry - stop) / entry * 100:.1f}% away; the limit is {swing.MAX_STOP_PCT:g}%")
    elif factor and b["equity"] > 0:
        limit = swing.entry_limit(entry, close)
        sized = swing.size_position(
            b["equity"], limit, stop, acc["risk_pct"] * factor, acc["max_position_pct"] * factor,
            turnover, (flags or {}).get("band") or 10.0, acc["brokerage"],
        )
        qty = sized["qty"] if req["qty"] is None else req["qty"]
        if sized["qty"] == 0:
            why.append(f"Correct size is 0 shares ({sized['binding']} limit)")
        elif not 1 <= qty <= sized["qty"]:
            why.append(f"Wrong size: {qty} shares; the most allowed is {sized['qty']} ({sized['binding']} limit)")
        else:
            loss = -pnl({"qty": qty}, limit, stop, acc["brokerage"])
            if qty * limit > b["cash"]:
                why.append(f"Needs Rs {qty * limit:,.0f}; free paper cash is Rs {b['cash']:,.0f}")
            if b["open_risk"] + loss > b["equity"] * MAX_OPEN_RISK_PCT / 100:
                why.append(f"Total open risk would pass {MAX_OPEN_RISK_PCT:g}% of equity")
    return {"go": not why, "reasons": why, "warnings": warn, "qty": qty, "limit": limit, "sizing": sized}


# ------------------------------------------------------------------ review


def metrics(state: dict) -> dict:
    fee = state["account"]["brokerage"]
    closed = [t for t in state["trades"].values() if phase(t) == "CLOSED"]
    rs = [r_multiple(t["plan"], t["fill"]["price"], t["exit"]["price"], fee) for t in closed]
    net = [pnl(t["plan"], t["fill"]["price"], t["exit"]["price"], fee) for t in closed]
    gross = [t["plan"]["qty"] * (t["exit"]["price"] - t["fill"]["price"]) for t in closed]
    won, lost = [x for x in net if x > 0], [x for x in net if x <= 0]
    followed = [t["postmortem"]["followed_plan"] for t in closed if "postmortem" in t]
    groups = {}
    for t, r in zip(closed, rs):
        for key in (f"setup {t['plan']['setup']}", f"regime {t['plan']['regime']}"):
            groups.setdefault(key, []).append(r)
    return {
        "closed": len(closed),
        "win_rate": 100 * len(won) / len(closed) if closed else None,
        "avg_r": sum(rs) / len(rs) if rs else None,
        "best_r": max(rs, default=None),
        "worst_r": min(rs, default=None),
        "profit_factor": sum(won) / -sum(lost) if sum(lost) < 0 else None,
        "net": sum(net),
        "charges": sum(gross) - sum(net),
        "followed_pct": 100 * sum(followed) / len(followed) if followed else None,
        "groups": {k: (len(v), sum(v) / len(v)) for k, v in sorted(groups.items())},
    }


def fmt(x, spec=".2f", unit="") -> str:
    return "n/a" if x is None else format(x, spec) + unit


def review_text(state: dict, marks: dict, index: list, session: str, days: int) -> str:
    acc, m, b = state["account"], metrics(state), books(state)
    trades = state["trades"].values()
    since = (date.fromisoformat(session) - timedelta(days=days - 1)).isoformat()
    unrealised = sum(
        pnl(t["plan"], t["fill"]["price"], marks[t["plan"]["id"]], acc["brokerage"])
        for t in trades if phase(t) == "OPEN" and t["plan"]["id"] in marks
    )
    count = {ph: sum(phase(t) == ph for t in trades) for ph in ("PENDING", "OPEN", "CLOSED", "LAPSED")}
    out = [f"# Paper trading review: {since} to {session}", "", "## Closed in this period", ""]
    week = [t for t in trades if phase(t) == "CLOSED" and since <= t["exit"]["date"] <= session]
    for t in week:
        p, pm = t["plan"], t.get("postmortem")
        r = r_multiple(p, t["fill"]["price"], t["exit"]["price"], acc["brokerage"])
        lesson = f"plan followed: {'yes' if pm['followed_plan'] else 'NO'}. {pm['lesson']}" if pm \
            else "**postmortem missing**"
        out.append(f"- {p['id']} {p['symbol']} ({p['setup']}): {r:+.2f}R, {t['exit']['why']} exit. {lesson}")
    if not week:
        out.append("- No trades closed.")
    blocked = [n for n in state["no_go"] if n["at"][:10] >= since]
    out.append(f"- {len(blocked)} plans blocked by the gate"
               + (": " + "; ".join(f"{n['symbol']} ({n['reasons'][0]})" for n in blocked) if blocked else "") + ".")
    out += [
        "", "## Whole record", "", "| Metric | Value |", "|---|---|",
        f"| Trades | {count['CLOSED']} closed, {count['OPEN']} open, {count['PENDING']} pending, {count['LAPSED']} never filled |",
        f"| Win rate | {fmt(m['win_rate'], '.0f', '%')} |",
        f"| Average result | {fmt(m['avg_r'], '+.2f', 'R')} (best {fmt(m['best_r'], '+.2f', 'R')}, worst {fmt(m['worst_r'], '+.2f', 'R')}) |",
        f"| Profit factor | {fmt(m['profit_factor'])} |",
        f"| Net profit, closed | Rs {m['net']:,.0f} after Rs {m['charges']:,.0f} charges |",
        f"| Open profit | Rs {unrealised:,.0f} |",
        f"| Open risk | Rs {b['open_risk']:,.0f} ({b['open_risk'] / b['equity'] * 100:.1f}% of equity) |",
        f"| Plan followed | {fmt(m['followed_pct'], '.0f', '%')} of reviewed trades |",
    ]
    start = min((t["plan"]["ref_date"] for t in trades), default=None)
    base = next((x["close"] for x in index if start and x["date"] <= start), None)
    if base:
        mine = (b["equity"] + unrealised) / acc["capital"] * 100 - 100
        out.append(f"| Return since {start} | {mine:+.1f}% vs Nifty 500 {index[0]['close'] / base * 100 - 100:+.1f}% |")
    if m["groups"]:
        out += ["", "| Group | Trades | Average |", "|---|---|---|"]
        out += [f"| {k} | {n} | {r:+.2f}R |" for k, (n, r) in m["groups"].items()]
    if m["closed"] < ENOUGH_TRADES:
        out += ["", f"**{m['closed']} of {ENOUGH_TRADES} closed trades: too few to judge the method.** "
                "Judge only whether the plan was followed."]
    return "\n".join(out) + "\n"


# ------------------------------------------------------------------ commands


def sync(path: Path, bhav: dict, session: str) -> tuple:
    """Bring every live trade up to the latest NSE session. (state, last prices, problems)."""
    state = load(path)
    live = {i: t for i, t in state["trades"].items() if phase(t) in ("OPEN", "PENDING")}
    symbols = sorted({t["plan"]["symbol"] for t in live.values()})
    bars, bad = nse.load_history(symbols, bhav, session)
    marks, problems, new = {}, [], []
    for i, t in live.items():
        sym = t["plan"]["symbol"]
        try:
            if sym in bad:
                raise ValueError(bad[sym])
            series = rebase(bars[sym], t["plan"]["ref_date"], t["plan"]["ref_close"])
        except ValueError as e:
            problems.append(f"{i} {sym} NOT updated: {e}")
            continue
        new += simulate(t, series)
        marks[i] = series[-1]["close"]
    if new:
        append(path, new)
        state = load(path)
        for e in new:
            detail = e.get("reason") or f"at {e['price']}" + (f" ({e['why']})" if "why" in e else "")
            print(f"{e['date']}: {e['id']} {state['trades'][e['id']]['plan']['symbol']} {e['type'].upper()} {detail}"
                  + (" [entry and stop on the same day, order unknown: counted as a loss]" if e.get("ambiguous") else ""))
    return state, marks, problems


def print_status(state: dict, marks: dict, problems: list, session: str) -> None:
    b, fee = books(state), state["account"]["brokerage"]
    print(f"\nPrices to {session}. Equity Rs {b['equity']:,.0f}, free cash Rs {b['cash']:,.0f}, "
          f"open risk Rs {b['open_risk']:,.0f} ({b['open_risk'] / b['equity'] * 100:.1f}%).\n")
    for i, t in state["trades"].items():
        p, ph = t["plan"], phase(t)
        stop = max(s for _, s in t["stops"])
        if ph == "PENDING":
            print(f"{i} {p['symbol']} PENDING: buy {p['qty']} at {p['entry']} (limit {p['limit']}), stop {stop}"
                  + (", cancel ordered" if "exit_order" in t else ""))
        elif ph == "OPEN":
            buy = t["fill"]["price"]
            now = f"last {marks[i]}, {r_multiple(p, buy, marks[i], fee):+.2f}R" if i in marks else "price unavailable"
            print(f"{i} {p['symbol']} OPEN: {p['qty']} at {buy} since {t['fill']['date']}, stop {stop}, {now}"
                  + (", exit ordered" if "exit_order" in t else ""))
        elif ph == "CLOSED" and "postmortem" not in t:
            r = r_multiple(p, t["fill"]["price"], t["exit"]["price"], fee)
            print(f"{i} {p['symbol']} CLOSED {r:+.2f}R: POSTMORTEM DUE (new plans are blocked until it is written)")
    for x in problems:
        print(f"WARNING: {x}")


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--journal", type=Path, default=Path("journal/paper.jsonl"))
    sub = ap.add_subparsers(dest="cmd", required=True)
    c = sub.add_parser("init")
    c.add_argument("--capital", type=float, required=True)
    c.add_argument("--risk-pct", type=float, required=True)
    c.add_argument("--max-position-pct", type=float, default=20.0)
    c.add_argument("--brokerage", type=float, default=0.0, help="Rs per order")
    c = sub.add_parser("plan")
    c.add_argument("--symbol", required=True)
    c.add_argument("--setup", required=True, help="vcp, cup_with_handle, short_base, tight_pause, other")
    c.add_argument("--entry", type=float, required=True)
    # Not required by the parser: leaving them out is a NO_GO worth recording, not a typo.
    c.add_argument("--stop", type=float)
    c.add_argument("--thesis")
    c.add_argument("--invalidation")
    c.add_argument("--qty", type=int, help="default: the correct size")
    c.add_argument("--results-date", type=date.fromisoformat, help="YYYY-MM-DD")
    sub.add_parser("status")
    c = sub.add_parser("raise-stop")
    c.add_argument("--id", required=True)
    c.add_argument("--stop", type=float, required=True)
    c = sub.add_parser("exit")
    c.add_argument("--id", required=True)
    c.add_argument("--reason", required=True)
    c = sub.add_parser("postmortem")
    c.add_argument("--id", required=True)
    c.add_argument("--followed-plan", choices=("yes", "no"), required=True)
    c.add_argument("--lesson", required=True)
    c = sub.add_parser("review")
    c.add_argument("--days", type=int, default=7)
    c.add_argument("--output-dir", type=Path, default=Path("reports"))
    a = ap.parse_args()
    now = datetime.now(nse.IST)
    stamp = {"at": now.isoformat(timespec="seconds")}

    if a.cmd == "init":
        if a.journal.exists():
            raise SystemExit(f"{a.journal} already exists. Capital is fixed for the life of a journal; "
                             "use --journal for a second one.")
        try:
            swing.size_position(a.capital, 100, 95, a.risk_pct, a.max_position_pct, None, 20, a.brokerage)
        except ValueError as e:
            raise SystemExit(f"error: {e}")
        append(a.journal, [{"type": "account", **stamp, "mode": "paper", "capital": a.capital,
                            "risk_pct": a.risk_pct, "max_position_pct": a.max_position_pct,
                            "brokerage": a.brokerage}])
        print(f"Paper journal started: {a.journal}")
        return

    load(a.journal)  # fail before any download if there is no journal
    bhav, session = swing.open_session()
    state, marks, problems = sync(a.journal, bhav, session)

    def trade(*phases):
        t = state["trades"].get(a.id)
        if t is None:
            raise SystemExit(f"No trade {a.id}")
        if phase(t) not in phases:
            raise SystemExit(f"{a.id} is {phase(t)}; this needs {' or '.join(phases)}")
        return t

    if a.cmd == "plan":
        sym = a.symbol.upper().replace(".NS", "")
        if not (math.isfinite(a.entry) and a.entry > 0) or (a.stop is not None and not math.isfinite(a.stop)):
            raise SystemExit("error: entry and stop must be positive numbers")
        bars, bad = nse.load_history([sym], bhav, session)
        if sym in bad:
            raise SystemExit(f"error: no usable price for {sym}: {bad[sym]}")
        flags = nse.load_surveillance(session)[0].get(sym)
        regime = swing.load_regime(bhav, session)
        close = bars[sym][0]["close"]
        req = {"symbol": sym, "entry": a.entry, "stop": a.stop, "thesis": a.thesis, "qty": a.qty,
               "invalidation": a.invalidation, "results_date": a.results_date}
        g = gate(req, state, regime, flags, close, swing.turnover_cr(bars[sym]), now.date())
        print(swing.regime_line(regime) + "\n")
        for w in g["warnings"]:
            print(f"Note: {w}")
        if not g["go"]:
            append(a.journal, [{"type": "no_go", **stamp, "symbol": sym, "reasons": g["reasons"]}])
            print(f"NO_GO: {sym}\n" + "\n".join(f"- {x}" for x in g["reasons"]))
            sys.exit(1)
        plan = {"type": "plan", "id": f"T{len(state['trades']) + 1:03d}", **stamp,
                "effective": effective_from(now), "symbol": sym, "setup": a.setup, "entry": a.entry,
                "limit": g["limit"], "stop": a.stop, "qty": g["qty"], "thesis": a.thesis.strip(),
                "invalidation": a.invalidation.strip(),
                "results_date": a.results_date.isoformat() if a.results_date else None,
                "regime": regime["posture"], "ref_date": session, "ref_close": close,
                "max_loss": round(-pnl({"qty": g["qty"]}, g["limit"], a.stop, state["account"]["brokerage"]), 2)}
        append(a.journal, [plan])
        print(f"GO: {plan['id']} {sym}. Buy {plan['qty']} at {a.entry} (limit {plan['limit']}), stop {a.stop}. "
              f"Maximum loss Rs {plan['max_loss']:,.0f} with charges; Rs {plan['qty'] * plan['limit'] * g['sizing']['gap_pct'] / 100:,.0f} "
              f"if it drops {g['sizing']['gap_pct']:g}% in one locked session and the stop cannot fill.\n"
              f"Frozen. Valid {PLAN_VALID_SESSIONS} sessions from {plan['effective']}. Paper only: no order was placed.")
    elif a.cmd == "raise-stop":
        t = trade("OPEN")
        old = max(s for _, s in t["stops"])
        if not old < a.stop < marks.get(a.id, math.inf):
            raise SystemExit(f"NO_GO: the stop only moves up, and stays below the last price "
                             f"(now {old}, last {marks.get(a.id, 'unknown')})")
        append(a.journal, [{"type": "raise_stop", "id": a.id, **stamp, "effective": effective_from(now), "stop": a.stop}])
        print(f"{a.id} stop raised from {old} to {a.stop}, from {effective_from(now)}")
    elif a.cmd == "exit":
        t = trade("OPEN", "PENDING")
        if "exit_order" in t:
            raise SystemExit(f"{a.id} already has an exit order from {t['exit_order']['effective']}")
        append(a.journal, [{"type": "exit_order", "id": a.id, **stamp, "effective": effective_from(now), "reason": a.reason}])
        what = "exits at the first open" if phase(t) == "OPEN" else "is cancelled at the first session"
        print(f"{a.id} {what} on or after {effective_from(now)}")
    elif a.cmd == "postmortem":
        t = trade("CLOSED")
        if "postmortem" in t:
            raise SystemExit(f"{a.id} already has a postmortem")
        if len(a.lesson.strip()) < MIN_LESSON:
            raise SystemExit(f"NO_GO: write a real lesson (at least {MIN_LESSON} characters)")
        append(a.journal, [{"type": "postmortem", "id": a.id, **stamp,
                            "followed_plan": a.followed_plan == "yes", "lesson": a.lesson.strip()}])
        print(f"{a.id} postmortem saved")
    elif a.cmd == "review":
        text = review_text(state, marks, nse.load_index("^CRSLDX", session), session, a.days)
        a.output_dir.mkdir(parents=True, exist_ok=True)
        out = a.output_dir / f"paper_review_{session}.md"
        out.write_text(text, encoding="utf-8")
        print(text + f"\nSaved {out}")
    if a.cmd in ("status", "review"):
        print_status(state, marks, problems, session)
    elif problems:
        print("WARNING: " + "; ".join(problems))


if __name__ == "__main__":
    main()
