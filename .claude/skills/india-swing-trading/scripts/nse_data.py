"""Free, key-less NSE data: Yahoo for split-adjusted history, NSE archives for everything official.

The newest NSE bhavcopy (published each evening) defines the "session". Yahoo bars after it are
dropped (half-finished intraday candles) and sessions Yahoo is missing are filled from it.
"""

import csv
import io
import json
import time
import urllib.error
import urllib.parse
import urllib.request
from bisect import bisect_right
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path

IST = timezone(timedelta(hours=5, minutes=30))
CACHE = Path.home() / ".cache" / "india-swing-trading"
NSE = "https://nsearchives.nseindia.com/"
YAHOO = "https://query1.finance.yahoo.com/v8/finance/chart/{}?range=2y&interval=1d"
WORKERS = 6  # be polite to free endpoints
BHAV_SESSIONS = 10
MAX_FILL_MOVE = 0.25  # a bigger one-day jump in a filled bar is a split/bonus, not a price move

UNIVERSES = {
    "nifty50": "ind_nifty50list.csv",
    "nifty200": "ind_nifty200list.csv",
    "nifty500": "ind_nifty500list.csv",
    "midcap150": "ind_niftymidcap150list.csv",
    "smallcap250": "ind_niftysmallcap250list.csv",
}

# REG1_IND columns. "100" means NOT flagged; any other value (including 0) means flagged.
EXCLUDE_FLAGS = {
    "GSM": "GSM",
    "Long_Term_Additional_Surveillance_Measure (Long Term ASM)": "ASM-LT",
    "Short_Term_Additional_Surveillance_Measure (Short Term ASM)": "ASM-ST",
    "ESM": "ESM",
    "Insolvency_Resolution_Process(IRP)": "INSOLVENCY",
    "Default": "DEFAULT",
    "Under BZ/SZ Series": "NON-COMPLIANT",
}
WARN_FLAGS = {
    "Pledge": "PLEDGE",
    "Total Pledge": "PLEDGE",
    "The Overall encumbered share in the scrip is more than 50 Percent.": "ENCUMBERED>50%",
    "Derivative contracts in the scrip to be moved out of F and O": "LEAVING-F&O",
}


def get(url: str) -> str:
    """GET as text. Retries transient failures once; a 404 raises immediately."""
    req = urllib.request.Request(url, headers={"User-Agent": "india-swing-trading/1.0"})
    for attempt in (0, 1):
        try:
            with urllib.request.urlopen(req, timeout=20) as r:
                return r.read().decode("utf-8", "replace")
        except (urllib.error.URLError, TimeoutError, ConnectionError) as e:
            code = getattr(e, "code", None)
            if attempt or (code and code != 429 and code < 500):
                raise
            time.sleep(3)
    raise AssertionError("unreachable")


def cached(key: str, url: str) -> str:
    path = CACHE / key
    if path.exists():
        return path.read_text()
    text = get(url)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)
    return text


def rows(text: str) -> list:
    reader = csv.DictReader(io.StringIO(text), skipinitialspace=True)
    return [{(k or "").strip(): (v or "").strip() for k, v in r.items() if k} for r in reader]


def _dated(days_back: int):
    today = datetime.now(IST).date()
    return [today - timedelta(days=i) for i in range(days_back)]


def parse_bhavcopy(text: str) -> tuple:
    """(iso session date, {symbol: bar}). The date comes from inside the file, never the URL:
    NSE serves a copy of the previous session under weekend and holiday dates."""
    session, out = None, {}
    for r in rows(text):
        session = session or datetime.strptime(r["DATE1"], "%d-%b-%Y").date().isoformat()
        if r["SERIES"] not in ("EQ", "BE", "BZ", "RR", "IV"):  # skip bonds, SME, warrants
            continue
        out[r["SYMBOL"]] = {
            "date": session,
            "open": float(r["OPEN_PRICE"]),
            "high": float(r["HIGH_PRICE"]),
            "low": float(r["LOW_PRICE"]),
            "close": float(r["CLOSE_PRICE"]),
            "volume": int(r["TTL_TRD_QNTY"]),
            "delivery_pct": float(r["DELIV_PER"]) if r["DELIV_PER"] not in ("-", "") else None,
        }
    return session, out


def load_bhavcopies() -> dict:
    """{iso_date: {symbol: bar}} for the newest BHAV_SESSIONS sessions, newest first."""
    today = datetime.now(IST).date()

    def one(d):
        url = f"{NSE}products/content/sec_bhavdata_full_{d:%d%m%Y}.csv"
        try:
            # today's file can still be yesterday's copy, so never cache it
            text = get(url) if d == today else cached(f"bhav/{d}.csv", url)
        except urllib.error.HTTPError as e:
            if e.code == 404:  # weekend, holiday, or not published yet
                return None
            raise
        return parse_bhavcopy(text)

    with ThreadPoolExecutor(WORKERS) as pool:
        found = dict(x for x in pool.map(one, _dated(20)) if x and x[0])
    if not found:
        raise SystemExit("NSE bhavcopy unavailable for the last 20 days: cannot establish a session.")
    return {d: found[d] for d in sorted(found, reverse=True)[:BHAV_SESSIONS]}


def load_universe(name: str, session: str) -> dict:
    """{symbol: {name, industry}} from NSE's own index constituent list."""
    text = cached(f"{session}/{name}.csv", f"{NSE}content/indices/{UNIVERSES[name]}")
    return {
        r["Symbol"]: {"name": r["Company Name"], "industry": r["Industry"]} for r in rows(text)
    }


def parse_surveillance(reg_rows: list, band_rows: list) -> dict:
    """{symbol: {series, band, fno, exclude: [...], warn: [...]}}. Pure, so it can be tested."""
    out = {}
    for r in band_rows:
        band = r["Band"]
        out[r["Symbol"]] = {
            "series": r["Series"],
            "band": None if band == "No Band" else float(band),
            "fno": band == "No Band" and r["Series"] == "EQ",
            "exclude": [],
            "warn": [],
            "checked": False,
        }
    for r in reg_rows:
        s = out.get(r["Symbol"])
        if s is None:
            continue
        s["checked"] = True
        for flags, bucket in ((EXCLUDE_FLAGS, "exclude"), (WARN_FLAGS, "warn")):
            for col, label in flags.items():
                if r[col] != "100" and label not in s[bucket]:  # KeyError = NSE changed the file
                    s[bucket].append(label)
    for s in out.values():
        if s["series"] != "EQ":
            s["exclude"].append(f"SERIES-{s['series']}")
        if s["band"] is not None and s["band"] <= 5:
            s["exclude"].append(f"BAND-{s['band']:g}%")
        elif s["band"] == 10:
            s["warn"].append("BAND-10%")
    return out


def load_surveillance(session: str) -> tuple:
    """(flags by symbol, date of the surveillance file or None if NSE did not serve one)."""
    bands = rows(cached(f"{session}/sec_list.csv", f"{NSE}content/equities/sec_list.csv"))
    days = _dated(7)
    for d in days:
        url = f"{NSE}content/cm/REG1_IND{d:%d%m%y}.csv"
        try:
            text = get(url) if d == days[0] else cached(f"reg/{d}.csv", url)
        except urllib.error.HTTPError as e:
            if e.code == 404:
                continue
            raise
        return parse_surveillance(rows(text), bands), d.isoformat()
    return parse_surveillance([], bands), None


def parse_yahoo(text: str) -> list:
    """Oldest-first bars. Null rows and zero-volume rows (holiday placeholders) are dropped."""
    result = json.loads(text)["chart"]["result"][0]
    q = result["indicators"]["quote"][0]
    bars = []
    for i, ts in enumerate(result.get("timestamp") or []):
        bar = {k: q[k][i] for k in ("open", "high", "low", "close", "volume")}
        if any(not v for v in bar.values()):
            continue
        bar = {k: v if k == "volume" else round(v, 2) for k, v in bar.items()}
        bar["date"] = datetime.fromtimestamp(ts, IST).date().isoformat()
        bars.append(bar)
    return bars


def merge_session(bars: list, bhav: dict, symbol: str, session: str) -> tuple:
    """Cut Yahoo at the session, fill missing recent sessions. Returns (newest-first bars, error)."""
    have = {b["date"]: b for b in bars if b["date"] <= session}
    if not have:
        return [], "no history"
    first = min(have)
    for d in sorted(bhav):
        official = bhav[d].get(symbol)
        if d in have or not official or d < first:
            continue
        prev = have[max(x for x in have if x < d)]["close"]
        if abs(official["close"] / prev - 1) > MAX_FILL_MOVE:
            return [], f"possible split/bonus on {d}: history not adjusted yet"
        have[d] = {k: v for k, v in official.items() if k != "delivery_pct"}
    out = [have[d] for d in sorted(have, reverse=True)]
    if out[0]["date"] != session:
        return [], f"stale: last traded {out[0]['date']}"
    return out, None


def load_history(symbols: list, bhav: dict, session: str) -> tuple:
    """({symbol: newest-first bars}, {symbol: reason it could not be evaluated})."""

    def one(sym):
        try:
            url = YAHOO.format(urllib.parse.quote(sym + ".NS"))
            return sym, *merge_session(
                parse_yahoo(cached(f"{session}/yahoo/{sym}.json", url)), bhav, sym, session
            )
        except urllib.error.HTTPError as e:
            return sym, [], f"Yahoo HTTP {e.code}"
        except (urllib.error.URLError, TimeoutError, ConnectionError) as e:
            return sym, [], f"network: {e}"
        except (KeyError, TypeError, ValueError, IndexError) as e:
            return sym, [], f"unreadable Yahoo data: {type(e).__name__}"

    good, bad = {}, {}
    with ThreadPoolExecutor(WORKERS) as pool:
        for sym, bars, err in pool.map(one, symbols):
            if err:
                bad[sym] = err
            else:
                good[sym] = bars
    return good, bad


def load_index(yahoo_symbol: str, session: str) -> list:
    """Newest-first index bars up to the session (indices have no bhavcopy fallback)."""
    text = cached(f"{session}/yahoo/{yahoo_symbol}.json", YAHOO.format(urllib.parse.quote(yahoo_symbol)))
    result = json.loads(text)["chart"]["result"][0]
    q = result["indicators"]["quote"][0]
    out = []
    for i, ts in enumerate(result["timestamp"]):
        d = datetime.fromtimestamp(ts, IST).date().isoformat()
        if q["close"][i] and d <= session:
            out.append({"date": d, "close": q["close"][i], "volume": q["volume"][i] or 0})
    return out[::-1]


def align(index_bars: list, stock_bars: list) -> list:
    """Index bars re-dated onto the stock's own sessions, so RS compares like with like."""
    old_first = index_bars[::-1]
    dates = [b["date"] for b in old_first]
    return [old_first[max(0, bisect_right(dates, b["date"]) - 1)] for b in stock_bars]
