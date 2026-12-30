"""Run: python3 test_swing.py   (no network)"""

import json

import nse_data as nse
import swing


def bar(d, c, v=1000):
    return {"date": d, "open": c, "high": c, "low": c, "close": c, "volume": v}


# --- a file served under a holiday URL must keep its real session date
HEAD = ("SYMBOL, SERIES, DATE1, PREV_CLOSE, OPEN_PRICE, HIGH_PRICE, LOW_PRICE, LAST_PRICE, CLOSE_PRICE, "
        "AVG_PRICE, TTL_TRD_QNTY, TURNOVER_LACS, NO_OF_TRADES, DELIV_QTY, DELIV_PER\n")
d, got = nse.parse_bhavcopy(HEAD + "TCS, EQ, 18-Dec-2026, 1, 10, 12, 9, 11, 11, 11, 500, 1, 1, 250, 50.00\n"
                            "XYZ, BE, 18-Dec-2026, 1, 10, 12, 9, 11, 11, 11, 500, 1, 1, -, -\n")
assert d == "2026-12-18" and got["TCS"]["delivery_pct"] == 50 and got["XYZ"]["delivery_pct"] is None

# --- Yahoo: null rows and zero-volume holiday rows go
ts = [1798429500, 1798515900, 1798602300]
q = {k: [100.0, None, 101.0] for k in ("open", "high", "low", "close")}
q["volume"] = [5, None, 0]
y = nse.parse_yahoo(json.dumps({"chart": {"result": [{"timestamp": ts, "indicators": {"quote": [q]}}]}}))
assert [b["date"] for b in y] == ["2026-12-28"], y

# --- merge: drops the live candle, fills the missing session, refuses unadjusted splits and stale data
bars = [bar("2026-12-24", 100), bar("2026-12-28", 102), bar("2026-12-30", 999)]
bh = {"2026-12-29": {"A": bar("2026-12-29", 103)}, "2026-12-28": {"A": bar("2026-12-28", 102)}}
out, err = nse.merge_session(bars, bh, "A", "2026-12-29")
assert err is None and [b["close"] for b in out] == [103, 102, 100]
bh["2026-12-29"]["A"] = bar("2026-12-29", 20.6)
assert "split" in nse.merge_session(bars, bh, "A", "2026-12-29")[1]
assert "stale" in nse.merge_session(bars, {}, "A", "2026-12-29")[1]

# --- surveillance: "100" is clean, 0 is FLAGGED
cols = list(nse.EXCLUDE_FLAGS) + list(nse.WARN_FLAGS)
reg = [dict({c: "100" for c in cols}, Symbol="OK"), dict({c: "100" for c in cols}, Symbol="G0", GSM="0")]
bands = [{"Symbol": s, "Series": se, "Band": b} for s, se, b in
         [("OK", "EQ", "No Band"), ("G0", "EQ", "20"), ("T2T", "BE", "5"), ("TEN", "EQ", "10")]]
s = nse.parse_surveillance(reg, bands)
assert s["OK"] == {"series": "EQ", "band": None, "fno": True, "exclude": [], "warn": [], "checked": True}
assert s["G0"]["exclude"] == ["GSM"] and s["T2T"]["exclude"] == ["SERIES-BE", "BAND-5%"]
assert s["TEN"]["warn"] == ["BAND-10%"] and s["TEN"]["checked"] is False

# --- ticks at every slab edge
for price, want in ((249.99, .01), (250, .05), (1000, .05), (1000.1, .1), (5000, .1), (5000.5, .5),
                    (10000, .5), (10001, 1), (20000, 1), (20005, 5)):
    assert swing.tick(price) == want, price
assert swing.to_tick(1234.56, up=True) == 1234.6 and swing.to_tick(1234.56, up=False) == 1234.5
assert swing.to_tick(273.45, up=True) == 273.45  # already on a tick: no float drift

# --- sizing: independent recomputation of the charges
z = swing.size_position(500000, 1000, 950, 1)
n = z["qty"]
buy, sell = 1000 * n, 950 * n
charges = (.001 * (buy + sell) + .00015 * buy + 1.18 * (.0000307 + .000001) * (buy + sell) + 15.34)
assert abs(z["charges_at_stop"] - charges) < .02 and abs(z["loss_at_stop"] - (50 * n + charges)) < .02
assert z["loss_at_stop"] <= 5000 < 50 * (n + 1) + charges * (n + 1) / n  # within budget, and maximal
assert 1002 < z["breakeven"] < 1003 and z["target_2r"] > 1100
assert swing.size_position(500000, 1000, 990, 1)["binding"] == "max position"
assert swing.size_position(5e7, 1000, 950, 1, turnover_cr=10)["qty"] == 1000  # 1% of Rs 10 cr
assert swing.size_position(5000, 4000, 3900, .1)["qty"] == 0
for bad in ((500000, 100, 100, 1), (500000, 100, 90, 3), (float("nan"), 100, 90, 1), (-1, 100, 90, 1)):
    try:
        swing.size_position(*bad)
    except ValueError:
        continue
    raise AssertionError(bad)

# --- regime
idx = [{"date": f"d{i}", "close": 200 - i * .3, "volume": 10} for i in range(260)]
up = {str(i): [bar("d", 200 - j * .3) for j in range(210)] for i in range(100)}
down = {str(i): [bar("d", 100 + j * .3) for j in range(210)] for i in range(100)}
assert swing.market_regime(idx, 13, up)["posture"] == "GREEN"
assert swing.market_regime(idx, 25, up)["posture"] == "AMBER"  # VIX
assert swing.market_regime(idx, 13, down)["posture"] == "RED"
assert swing.market_regime(idx, 13, {})["posture"] == "AMBER"  # no breadth: never GREEN
drop = [{"date": "a", "close": 99, "volume": 11}, {"date": "b", "close": 100, "volume": 10}]
assert swing.distribution_days(drop) == 1

# --- index bars land on the stock's own dates
ix = [{"date": x, "close": c} for x, c in (("2026-12-29", 3), ("2026-12-28", 2), ("2026-12-24", 1))]
assert [b["close"] for b in nse.align(ix, [bar("2026-12-29", 0), bar("2026-12-24", 0)])] == [3, 1]
print("all checks passed")
