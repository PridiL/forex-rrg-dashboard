"""Build the Forex Rotation dashboard: a myfxbook-style heat map plus Relative
Rotation Graphs, on 1H, 4H and Daily (1H added 2026-12-23).

Universe: the eight majors of the myfxbook heat map -- USD EUR GBP JPY CHF CAD AUD
NZD -- and all C(8,2) = 28 crosses between them, read from OANDA on TradingView.
myfxbook itself cannot be the source: every page and feed there has sat behind a
Cloudflare bot challenge since 2026-09-08 (still 403 on 2026-09-25, including the
heat map), and its only price feed was weekly anyway. See the dashboard notes.

No benchmark index. With the full matrix in hand, each currency's strength is the
geometric mean of its rate against the other seven, and the benchmark is the
equal-weighted basket of those eight -- which is identically 1, because each pair
enters one index as +log rate and another as -log rate. So:

  Currencies RRG   RS = currency index (the basket is the unit)
  Pairs RRG        RS = the pair price itself, against that same unit

Dropping DXY also removed both grid bugs of the earlier build: every symbol is an
OANDA pair on one grid, so 1H and 4H bars are both pulled natively -- no
resampling, no DST phase offset to derive, no session-stamp mismatch.

COMPLETED BARS ONLY. The scheduled run fires a few minutes after each hour, when
the newest 1H bar is minutes old; plotting it would add a near-empty point to every
tail. So the forming bar is dropped on every timeframe. The 1H view moves every run,
the 4H view every fourth, and the Daily view once a day, when the FX day closes at
17:00 New York.

TradingView stamps a daily FX bar at the session OPEN (21:00 UTC), a day behind
the trading day it covers -- session_date() corrects the label.

    python build.py            # rebuild from the bar cache
    python build.py --refresh  # re-pull bars (TradingView on TV_CDP_PORT, default 9222)
"""
import json, os, subprocess, sys, time, warnings
import numpy as np
import pandas as pd

warnings.filterwarnings("ignore")

ROOT = os.path.dirname(os.path.abspath(__file__))
CACHE = os.path.join(ROOT, "bars_cache.json")
# The GitHub Actions run sets FX_FETCHER=fetch_bars_ws.mjs (TradingView's websocket,
# no Desktop needed) and NODE_EXE=node; both return the same bars.
FETCHER = os.path.join(ROOT, os.environ.get("FX_FETCHER", "fetch_bars.mjs"))
OUT_HTML = os.path.join(ROOT, "forex_rrg.html")
TEMPLATE = os.path.join(ROOT, "template.html")
# Newest completed 1H candle: the publish gate in pages.yml (the file kept its 4H-era name).
OUT_STAMP = os.path.join(ROOT, "built_4h_bar.txt")
NODE = os.environ.get("NODE_EXE", r"C:\Program Files\nodejs\node.exe")

CCY = ["USD", "EUR", "GBP", "JPY", "CHF", "CAD", "AUD", "NZD"]
CCY_NAME = {"USD": "US dollar", "EUR": "Euro", "GBP": "Pound sterling",
            "JPY": "Japanese yen", "CHF": "Swiss franc", "CAD": "Canadian dollar",
            "AUD": "Australian dollar", "NZD": "New Zealand dollar"}
# The 28 crosses in market-standard naming (priority EUR GBP AUD NZD USD CAD CHF JPY).
PAIRS = ["EURUSD", "EURGBP", "EURJPY", "EURCHF", "EURCAD", "EURAUD", "EURNZD",
         "GBPUSD", "GBPJPY", "GBPCHF", "GBPCAD", "GBPAUD", "GBPNZD",
         "AUDUSD", "AUDJPY", "AUDCHF", "AUDCAD", "AUDNZD",
         "NZDUSD", "NZDJPY", "NZDCHF", "NZDCAD",
         "USDJPY", "USDCHF", "USDCAD",
         "CADJPY", "CADCHF",
         "CHFJPY"]
FEED = "OANDA"
FETCH = "1D:400,240:400,60:400"

WARMUP = 129     # bars the slower formula needs: 60 (ratio) + 10 (change) + 60 (its z-score) - 1
MIN_BARS = WARMUP + 60

# periods: (bars back, short label, description) -- heat map tabs and table columns
# lengths: (bars, label) for the strength-over-time panels
# The first one is the fastest: its newest candle is the page's stamp.
TIMEFRAMES = [
    {"key": "60", "label": "1H", "secs": 3600, "stale_days": 4,
     "periods": [(1, "1H", "last 1H candle"), (4, "4H", "last four 1H candles"),
                 (24, "24H", "last 24 1H candles")],
     "lengths": [(24, "1D"), (72, "3D"), (120, "1W")]},
    {"key": "240", "label": "4H", "secs": 4 * 3600, "stale_days": 4,
     "periods": [(1, "4H", "last 4H candle"), (6, "24H", "last six 4H candles"),
                 (30, "1W", "last 30 4H candles (five sessions)")],
     "lengths": [(30, "1W"), (60, "2W"), (120, "4W")]},
    {"key": "1D", "label": "Daily", "secs": 24 * 3600, "stale_days": 5,
     "periods": [(1, "1D", "last daily candle"), (5, "1W", "last five sessions"),
                 (21, "1M", "last 21 sessions")],
     "lengths": [(30, "6W"), (60, "3M"), (120, "6M")]},
]


def log(m):
    print(m, flush=True)


def session_date(epoch):
    """Trading day of a daily FX bar stamped at the session open (21/22:00 UTC)."""
    return (pd.Timestamp(epoch, unit="s") + pd.Timedelta(hours=4)).date()


def now_utc():
    return pd.Timestamp.now("UTC").tz_localize(None)


# ---------------------------------------------------------------- prices

def fetch(refresh):
    if refresh or not os.path.exists(CACHE):
        syms = [f"{FEED}:{p}" for p in PAIRS]
        log(f"pulling {len(syms)} pairs x {FETCH} from TradingView "
            f"(CDP port {os.environ.get('TV_CDP_PORT', '9222')})")
        p = subprocess.run([NODE, FETCHER, CACHE, FETCH] + syms,
                           capture_output=True, text=True, timeout=1800)
        for line in (p.stdout or "").splitlines():
            log("  " + line)
        if p.returncode != 0:
            raise SystemExit("bar fetch failed: " + (p.stderr or "")[:500])
    return json.load(open(CACHE, encoding="utf-8"))


def frame(raw, tf):
    """Completed closes for one timeframe as a DataFrame, one column per pair."""
    src = raw.get(tf["key"]) or {}
    missing = [p for p in PAIRS if not src.get(f"{FEED}:{p}")]
    if missing:
        # Every currency index needs all seven of its legs, so a hole is fatal
        # rather than something to plot around.
        raise SystemExit(f"{tf['label']}: no bars for {', '.join(missing)}; rerun with --refresh")

    cutoff = now_utc()
    cols = {}
    for p in PAIRS:
        bars = [b for b in src[f"{FEED}:{p}"]
                if pd.Timestamp(b[0], unit="s") + pd.Timedelta(seconds=tf["secs"]) <= cutoff]
        key = session_date if tf["key"] == "1D" else (lambda t: pd.Timestamp(t, unit="s"))
        s = pd.Series([c for _, c in bars], index=[key(t) for t, _ in bars], dtype=float)
        cols[p] = s[~s.index.duplicated(keep="last")]
    df = pd.DataFrame(cols).sort_index().dropna()

    last = df.index[-1]
    last_day = last.date() if isinstance(last, pd.Timestamp) else last
    stale = (cutoff.date() - last_day).days
    if stale > tf["stale_days"]:
        raise SystemExit(f"{tf['label']}: newest completed bar is {stale} days old ({last}); "
                         f"rerun with --refresh")
    return df


def rate(df, a, b):
    """Price of one unit of a in b, from the pair itself or its reciprocal."""
    return df[a + b] if a + b in df else 1.0 / df[b + a]


def stamp(tf, v):
    if tf["key"] == "1D":
        return str(v)
    end = v + pd.Timedelta(seconds=tf["secs"])
    return f"{v:%Y-%m-%d %H:%M}-{end:%H:%M} UTC"


# ----------------------------------------------------------------- maths

def currency_indices(df):
    """Geometric currency indices and their basket (which should be exactly 1)."""
    logs = {c: sum(np.log(rate(df, c, x)) for x in CCY if x != c) / (len(CCY) - 1)
            for c in CCY}
    basket = sum(logs.values()) / len(CCY)
    resid = float(np.abs(basket).max())
    if resid > 1e-9:
        # Non-zero means an inverted leg or a missing cross: every mark would be
        # wrong but plausible, so refuse rather than publish it.
        raise SystemExit(f"basket is not the numeraire (max |log| {resid:.2e})")
    return {c: np.exp(v) for c, v in logs.items()}, resid


def build_tf(raw, tf):
    """Closes and labels for one timeframe. template.html does the rest of the maths
    (changes, strength, both RRG formulas), because it has to redo it for every
    candle on the timeline anyway."""
    df = frame(raw, tf)
    if len(df) < MIN_BARS:
        raise SystemExit(f"{tf['label']}: only {len(df)} completed bars, need {MIN_BARS}")
    idx, resid = currency_indices(df)
    strength = {c: (float(idx[c].iloc[-1] / idx[c].iloc[-2]) - 1) * 100 for c in CCY}
    log(f"{tf['label']:<6} {len(df)} completed bars, last {stamp(tf, df.index[-1])}"
        f"  basket residual {resid:.1e}")
    log("       strength " + "  ".join(f"{c} {strength[c]:+.2f}%" for c in
                                       sorted(CCY, key=lambda c: -strength[c])))
    # 1H and 4H candles are labelled by their CLOSE (epoch seconds), Daily by trading day.
    times = ([str(d) for d in df.index] if tf["key"] == "1D"
             else [int(t.timestamp()) + tf["secs"] for t in df.index])
    return {"label": tf["label"], "t": times, "first": WARMUP,
            "close": {p: [float(v) for v in df[p]] for p in PAIRS},
            "periods": [{"key": k, "desc": d, "n": n} for n, k, d in tf["periods"]],
            "lengths": tf["lengths"], "last": stamp(tf, df.index[-1])}


def main():
    raw = fetch("--refresh" in sys.argv)
    views = [build_tf(raw, tf) for tf in TIMEFRAMES]
    newest = [v.pop("last") for v in views][0]
    data = {"built": time.strftime("%Y-%m-%d %H:%M"), "stamp": newest, "ccy": CCY,
            "names": CCY_NAME, "pairs": PAIRS, "views": views}
    html = open(TEMPLATE, encoding="utf-8").read()
    if html.count("/*DATA*/null") != 1:
        raise SystemExit("template.html has lost its /*DATA*/null slot")
    html = html.replace("/*DATA*/null", json.dumps(data, separators=(",", ":")))
    open(OUT_HTML, "w", encoding="utf-8").write(html)
    open(OUT_STAMP, "w", encoding="utf-8").write(newest)
    log(f"wrote {os.path.basename(OUT_HTML)} ({len(html):,} bytes); stamp {newest}")
    return 0


if __name__ == "__main__":
    # The scheduled runner keeps STDOUT only (stderr noise once ballooned a log to
    # 7 GB), so a fatal message must go to stdout or the log shows a bare exit=1.
    try:
        sys.exit(main())
    except SystemExit as e:
        if e.code not in (None, 0):
            print(f"FATAL: {e.code}", flush=True)
            sys.exit(1)
        raise
