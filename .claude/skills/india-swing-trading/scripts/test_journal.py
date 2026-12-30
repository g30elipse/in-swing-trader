"""Run: python3 test_journal.py   (no network)"""

import tempfile
from datetime import date, datetime
from pathlib import Path

import journal as j
import swing

ACC = {"type": "account", "capital": 500000, "risk_pct": 1, "max_position_pct": 20, "brokerage": 0}


def plan(**kw):
    p = {"type": "plan", "id": "T001", "effective": "2026-12-02", "symbol": "A", "setup": "vcp", "entry": 105.0,
         "limit": 106.05, "stop": 100.0, "qty": 100, "ref_date": "2026-12-01", "ref_close": 102.0,
         "regime": "GREEN"}
    p.update(kw)
    return {"plan": p, "stops": [(p["effective"], p["stop"])]}


def bars(*ohlc, start=1):
    return [{"date": f"2026-12-{start + i:02d}", "open": o, "high": h, "low": lo, "close": c}
            for i, (o, h, lo, c) in enumerate(ohlc)]


def run(t, *ohlc):
    return [(e["type"], e["date"][-2:], e.get("price", e.get("reason"))) for e in j.simulate(t, bars(*ohlc))]


REF = (102, 103, 101, 102)
# --- entries
assert run(plan(), REF, (103, 106, 102, 105)) == [("fill", "02", 105.0)]
assert run(plan(), REF, (105.5, 107, 104, 106)) == [("fill", "02", 105.5)]  # gap inside the limit pays the open
assert run(plan(), REF, (107, 109, 106, 108))[0][0] == "lapse"  # gap past the limit: no chasing
assert run(plan(), REF, (99, 106, 98, 105))[0][2] == "opened at or below the stop"
assert run(plan(), REF, *[(102, 104, 101, 103)] * 5) == []
assert run(plan(), REF, *[(102, 104, 101, 103)] * 6)[0][0] == "lapse"
assert run(plan(), REF, (106, 106, 106, 106)) == []  # locked at the upper circuit: no sellers
assert run(plan(effective="2026-12-03"), REF, (103, 106, 102, 105)) == []  # written after that open
assert run(plan(entry=101.0, limit=101.0, stop=97.0), REF, (102, 103, 100, 102)) == [("fill", "02", 101.0)]

# --- stops
IN = (103, 106, 102, 105)
assert run(plan(), REF, IN, (104, 105, 99, 101))[1] == ("exit", "03", 100.0)
assert run(plan(), REF, IN, (95, 97, 94, 96))[1] == ("exit", "03", 95)  # gap through: the open, not the stop
locked = run(plan(), REF, IN, (90, 90, 90, 90), (85, 88, 84, 86))
assert locked[1] == ("exit", "04", 85), locked  # lower circuit: cannot sell until buyers return
both = j.simulate(plan(), bars(REF, (103, 106, 99, 104)))
assert both[1]["type"] == "exit" and both[1]["ambiguous"]  # same day, order unknown: counted as a loss
assert not j.simulate(plan(), bars(REF, (105.2, 106, 99, 104)))[1]["ambiguous"]  # filled at the open: certain
t = plan()
t["stops"].append(("2026-12-04", 104.0))
assert run(t, REF, IN, (105, 107, 103, 106), (106, 107, 103.5, 105))[1] == ("exit", "04", 104.0)  # not on the 3rd

# --- manual exit at the next open; cancel while pending; finished trades are never touched again
t = plan()
t["exit_order"] = {"effective": "2026-12-03", "reason": "x"}
assert run(t, REF, IN, (107, 108, 106, 107))[1] == ("exit", "03", 107)
assert run(t, REF, (102, 104, 101, 103), (103, 106, 102, 105))[0][0] == "lapse"
# --- resuming from a recorded fill gives the same answer as one pass
t = plan()
t["fill"] = {"date": "2026-12-02", "price": 105.0}
assert run(t, REF, IN, (104, 105, 99, 101)) == [("exit", "03", 100.0)]
t["exit"] = {"date": "2026-12-03", "price": 100.0, "why": "stop"}
assert run(t, REF, IN, (104, 105, 99, 101)) == []

# --- a 1:5 split after the plan must not look like a crash
raw = [{"date": d, "open": c, "high": c, "low": c, "close": c} for d, c in (("2026-12-02", 21.0), ("2026-12-01", 20.4))]
assert [b["close"] for b in j.rebase(raw, "2026-12-01", 102.0)] == [102.0, 105.0]

# --- no look-ahead: before the open an order works today, after it tomorrow
assert j.effective_from(datetime(2026, 12, 30, 9, 14)) == "2026-12-30"
assert j.effective_from(datetime(2026, 12, 30, 9, 15)) == "2026-12-31"

# --- a clean stop-out is exactly -1R, charges included
p = plan()["plan"]
assert abs(j.r_multiple(p, 105, 100, 0) + 1) < 1e-9 and j.r_multiple(p, 105, 105, 0) < 0

# --- gate
OK = {"checked": True, "exclude": [], "warn": [], "band": 20.0}
REG = {"posture": "GREEN", "breadth_above_50dma_pct": 60}
REQ = {"symbol": "A", "entry": 105.0, "stop": 100.0, "qty": None, "results_date": date(2027, 2, 20),
       "thesis": "Tight four-week base near highs while the sector leads the index",
       "invalidation": "Close back inside the base on volume"}
EMPTY = {"account": ACC, "trades": {}, "no_go": []}
NOW = date(2026, 12, 1)


def why(req=None, state=EMPTY, reg=REG, flags=OK, close=102.0):
    return " | ".join(j.gate({**REQ, **(req or {})}, state, reg, flags, close, 50.0, NOW)["reasons"])


good = j.gate(REQ, EMPTY, REG, OK, 102.0, 50.0, NOW)
assert good["go"] and good["qty"] > 0, good
assert -j.pnl({"qty": good["qty"]}, good["limit"], 100.0, 0) <= 5000  # worst fill still inside 1%
half = j.gate(REQ, EMPTY, {**REG, "posture": "AMBER"}, OK, 102.0, 50.0, NOW)
assert half["go"] and good["qty"] / 2 - 2 <= half["qty"] <= good["qty"] / 2, (good["qty"], half["qty"])
assert "RED" in why(reg={**REG, "posture": "RED"})
assert "thesis" in why({"thesis": None}) and "thesis" in why({"thesis": "looks good   "})
assert "invalidation" in why({"invalidation": ""})
assert why({"stop": None}) == "No stop-loss"
assert "below" in why({"stop": 106.0}) and "away" in why({"stop": 90.0})
assert "Wrong size" in why({"qty": good["qty"] + 1}) and "Wrong size" in why({"qty": 0}) and why({"qty": 1}) == ""
assert "ASM-LT" in why(flags={**OK, "exclude": ["ASM-LT"]}) and "unknown" in why(flags=None)
assert "Results" in why({"results_date": date(2026, 12, 20)})
assert "last close" in why(close=80.0)
done = plan()
done["fill"], done["exit"] = {"date": "2026-12-02", "price": 105.0}, {"date": "2026-12-03", "price": 100.0, "why": "stop"}
assert "Postmortem" in why(state={**EMPTY, "trades": {"T001": done}})
done["postmortem"] = {"followed_plan": True, "lesson": "x"}
assert why(state={**EMPTY, "trades": {"T001": done}}) == ""
assert "already" in why(state={**EMPTY, "trades": {"T001": plan()}})
heavy = {f"T{i}": plan(id=f"T{i}", symbol=f"S{i}", qty=950) for i in range(5)}
assert "cash" in why(state={**EMPTY, "trades": heavy}) and "open risk" in why(state={**EMPTY, "trades": heavy})
assert why({"thesis": "", "stop": None}).count("|") == 1  # every failure is reported, not only the first

# --- log round trip, and metrics on it
with tempfile.TemporaryDirectory() as d:
    f = Path(d) / "x" / "p.jsonl"
    j.append(f, [ACC, plan()["plan"], {"type": "fill", "id": "T001", "date": "2026-12-02", "price": 105.0},
                 {"type": "exit", "id": "T001", "date": "2026-12-03", "price": 115.0, "why": "manual"},
                 {"type": "postmortem", "id": "T001", "followed_plan": False, "lesson": "sold early"}])
    s = j.load(f)
    m = j.metrics(s)
    assert m["closed"] == 1 and m["win_rate"] == 100 and m["followed_pct"] == 0
    assert abs(m["net"] + m["charges"] - 1000) < 1e-6 and m["charges"] > swing.DP_CHARGE
    text = j.review_text(s, {}, [{"date": "2026-12-04", "close": 110}, {"date": "2026-12-01", "close": 100}], "2026-12-04", 7)
    assert "too few to judge" in text and "+10.0%" in text and "sold early" in text
    f.write_text(f.read_text() + "{broken\n")
    try:
        j.load(f)
    except SystemExit as e:
        assert "line 6" in str(e)
    else:
        raise AssertionError("damaged journal must stop the program")
print("all checks passed")
