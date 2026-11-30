#!/usr/bin/env python3
"""
Leverage Scout data builder.

Finds every leveraged and inverse ETF/ETN listed in the US, works out what
each one tracks, and writes data/etfs.json and data/etfs.js for the web page.

Sources
  Massive (formerly Polygon)  - full list of active ETFs, ETNs and stocks
  Nasdaq Trader               - the exchange's symbol directory (free, no key),
                                merged with Massive's list by ticker to catch
                                funds Massive misses or lists late
  Financial Modeling Prep     - company name, sector and industry for each
                                underlying stock, plus ETF expense ratio,
                                AUM and inception date when available

Keys are read from environment variables FMP_API_KEY and MASSIVE_API_KEY,
or from a .env file in the project root (never commit that file).

Only the Python standard library is used, so there is nothing to pip install.
"""

import csv
import io
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DATA = ROOT / "data"
CACHE_FILE = DATA / "cache.json"
OVERRIDES_FILE = DATA / "overrides.json"
OUT_JSON = DATA / "etfs.json"
OUT_JS = DATA / "etfs.js"

MASSIVE_BASE = "https://api.massive.com"
FMP_BASE = "https://financialmodelingprep.com/stable"

MASSIVE_DELAY = 13          # free plan allows 5 calls per minute
FMP_DELAY = 0.4
FMP_BUDGET = int(os.environ.get("FMP_BUDGET", "200"))   # free plan is 250/day
CACHE_DAYS = 30             # refetch profiles/ETF info after this many days
FUND_CACHE_DAYS = 14        # refetch each fund's size (for AUM) after this many days
NEW_DAYS = 90               # a fund counts as "new" for this many days after launch
CLOSED_DAYS = 180           # closed / renamed funds stay listed this long
CLOSE_GUARD = 25            # more disappearances than this in one night = bad download, not closures
OPT_CHECKS = int(os.environ.get("OPT_CHECKS", "40"))   # Massive option lookups per night
OPT_RECHECK_DAYS = 14       # re-ask about a "no options" fund after this many days
CBOE_STALE_DAYS = 7         # keep using the last good Cboe list this long if a download fails
CBOE_URL = "https://www.cboe.com/us/options/symboldir/equity_index_options/?download=csv"


# --------------------------------------------------------------------------
# Helpers
# --------------------------------------------------------------------------

def log(msg):
    print(msg, flush=True)


def load_env():
    env_file = ROOT / ".env"
    if not env_file.exists():
        return
    for line in env_file.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        os.environ.setdefault(k.strip(), v.strip().strip('"').strip("'"))


class HttpError(Exception):
    def __init__(self, code, body=""):
        super().__init__(f"HTTP {code}: {body[:200]}")
        self.code = code


def http_json(url, retries=3):
    for attempt in range(retries):
        req = urllib.request.Request(url, headers={"User-Agent": "LeverageScout/1.0"})
        try:
            with urllib.request.urlopen(req, timeout=40) as r:
                return json.loads(r.read().decode("utf-8"))
        except urllib.error.HTTPError as e:
            body = e.read().decode("utf-8", "ignore") if e.fp else ""
            if e.code == 429 and attempt < retries - 1:
                log("  rate limited, waiting 65s...")
                time.sleep(65)
                continue
            raise HttpError(e.code, body)
        except urllib.error.URLError as e:
            if attempt < retries - 1:
                time.sleep(5)
                continue
            raise HttpError(0, str(e))
    raise HttpError(0, "retries exhausted")


def load_json(path, default):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (FileNotFoundError, json.JSONDecodeError):
        return default


def is_fresh(entry, days=CACHE_DAYS):
    try:
        ts = datetime.fromisoformat(entry["_fetched"])
        return datetime.now(timezone.utc) - ts < timedelta(days=days)
    except (KeyError, TypeError, ValueError):
        return False


def now_iso():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


# --------------------------------------------------------------------------
# Massive: ticker lists
# --------------------------------------------------------------------------

def massive_list(ticker_type, key):
    params = {"market": "stocks", "type": ticker_type, "active": "true",
              "limit": "1000", "apiKey": key}
    url = f"{MASSIVE_BASE}/v3/reference/tickers?" + urllib.parse.urlencode(params)
    out = []
    while url:
        data = http_json(url)
        out.extend(data.get("results", []) or [])
        nxt = data.get("next_url")
        if nxt:
            sep = "&" if "?" in nxt else "?"
            url = f"{nxt}{sep}apiKey={key}"
            time.sleep(MASSIVE_DELAY)
        else:
            url = None
    log(f"  {ticker_type}: {len(out)} tickers")
    time.sleep(MASSIVE_DELAY)
    return out


def massive_list_safe(ticker_type, key):
    """Like massive_list, but a type Massive doesn't recognise just returns nothing."""
    try:
        return massive_list(ticker_type, key)
    except HttpError as e:
        log(f"  {ticker_type}: skipped ({e})")
        return []


NASDAQ_DIR = "https://www.nasdaqtrader.com/dynamic/SymDir/"
# otherlisted.txt exchange letters -> the same MIC codes Massive uses
NASDAQ_EXCHANGE = {"A": "XASE", "N": "XNYS", "P": "ARCX", "Z": "BATS", "V": "IEXG"}


def http_text(url, retries=3):
    for attempt in range(retries):
        req = urllib.request.Request(url, headers={"User-Agent": "LeverageScout/1.0"})
        try:
            with urllib.request.urlopen(req, timeout=60) as r:
                return r.read().decode("utf-8", "ignore")
        except (urllib.error.HTTPError, urllib.error.URLError) as e:
            if attempt < retries - 1:
                time.sleep(5)
                continue
            raise HttpError(getattr(e, "code", 0), str(e))


def norm_ticker(sym):
    """One spelling for class shares: BRK.B, BRK-B, BRK/B and 'BRK B' all become BRK.B."""
    return re.sub(r"[-/ ]", ".", (sym or "").strip().upper())


def nasdaq_symbols():
    """Read Nasdaq Trader's symbol directory (every US-listed security, no key needed).
    Returns (funds, stocks) as lists of Massive-style dicts, or None if it can't be read."""
    funds, stocks = [], []
    try:
        for fname, sym_col, ex_col in (("nasdaqlisted.txt", "Symbol", None),
                                       ("otherlisted.txt", "ACT Symbol", "Exchange")):
            lines = http_text(NASDAQ_DIR + fname).splitlines()
            header = lines[0].split("|")
            count = 0
            for line in lines[1:]:
                if line.startswith("File Creation Time") or "|" not in line:
                    continue
                r = dict(zip(header, line.split("|")))
                sym = norm_ticker(r.get(sym_col))
                if not sym or r.get("Test Issue") == "Y" or "$" in sym:
                    continue
                name = (r.get("Security Name") or "").strip()
                mic = NASDAQ_EXCHANGE.get(r.get(ex_col, ""), "") if ex_col else "XNAS"
                if r.get("ETF") == "Y":
                    etn = re.search(r"\bETNs?\b|exchange traded notes?", name, re.I)
                    funds.append({"ticker": sym, "name": name, "primary_exchange": mic,
                                  "type": "ETN" if etn else "ETF"})
                    count += 1
                elif re.search(r"common stock|ordinary shares|american depositary|class [a-c] ",
                               name, re.I):
                    # "SK hynix Inc. - American Depositary Shares" -> "SK hynix Inc."
                    stocks.append({"ticker": sym, "name": name.split(" - ")[0].strip()})
            log(f"  {fname}: {count} funds")
    except HttpError as e:
        log(f"  WARNING: couldn't read Nasdaq Trader ({e}); continuing with Massive only")
        return None
    return funds, stocks


def write_summary(text):
    """Add a section to the GitHub Actions run page (does nothing when run locally)."""
    path = os.environ.get("GITHUB_STEP_SUMMARY")
    if path:
        with open(path, "a", encoding="utf-8") as fh:
            fh.write(text + "\n")


def massive_ticker(symbol, key):
    """Look up one ticker, for funds in overrides 'include' that the lists missed."""
    url = f"{MASSIVE_BASE}/v3/reference/tickers/{urllib.parse.quote(symbol)}?" + \
        urllib.parse.urlencode({"apiKey": key})
    try:
        data = http_json(url)
    except HttpError as e:
        log(f"  {symbol}: lookup failed ({e})")
        return None
    finally:
        time.sleep(MASSIVE_DELAY)
    return data.get("results") or None


# --------------------------------------------------------------------------
# Options available
# --------------------------------------------------------------------------

def cboe_optionable():
    """Cboe's symbol directory: every stock and ETF with listed options (no key needed).
    Returns a set of tickers, or None if it can't be read or looks wrong."""
    req = urllib.request.Request(CBOE_URL, headers={
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) LeverageScout/1.0",
        "Accept": "text/csv,*/*"})
    try:
        with urllib.request.urlopen(req, timeout=60) as r:
            raw = r.read()
    except (urllib.error.HTTPError, urllib.error.URLError) as e:
        log(f"  WARNING: couldn't download the Cboe options list ({e})")
        return None
    if raw[:2] in (b"\xff\xfe", b"\xfe\xff"):
        text = raw.decode("utf-16", "ignore")
    else:
        text = raw.decode("utf-8-sig", "ignore")
    rows = list(csv.reader(io.StringIO(text)))
    col = start = None
    for i, row in enumerate(rows[:10]):
        for j, cell in enumerate(row):
            if "symbol" in cell.strip().lower():
                col, start = j, i + 1
                break
        if col is not None:
            break
    if col is None:
        log(f"  WARNING: Cboe options list has no symbol column; first line: {text[:150]!r}")
        return None
    syms = {norm_ticker(r[col]) for r in rows[start:] if len(r) > col and r[col].strip()}
    if len(syms) < 1000 or not {"SPY", "QQQ"} <= syms:
        log(f"  WARNING: Cboe options list looks wrong ({len(syms)} symbols); not using it")
        return None
    log(f"  Cboe options list: {len(syms)} optionable symbols")
    return syms


def massive_has_options(symbol, key):
    """True/False from Massive's options contracts list, or None if the lookup failed."""
    url = f"{MASSIVE_BASE}/v3/reference/options/contracts?" + urllib.parse.urlencode(
        {"underlying_ticker": symbol, "expired": "false", "limit": "1", "apiKey": key})
    try:
        data = http_json(url)
    except HttpError as e:
        log(f"  options lookup {symbol}: {e}")
        return None
    finally:
        time.sleep(MASSIVE_DELAY)
    return bool(data.get("results"))


def options_status(rows, cache, key):
    """Yes = Cboe lists options on it (or Massive found contracts).
    No = Massive confirmed there are none. Anything we couldn't confirm = Unknown."""
    cb = cboe_optionable()
    if cb is not None:
        cache["cboe_options"] = {"syms": sorted(cb), "_fetched": now_iso()}
    else:
        saved = cache.get("cboe_options") or {}
        if saved.get("syms") and is_fresh(saved, CBOE_STALE_DAYS):
            cb = set(saved["syms"])
            log(f"  using the Cboe list saved {saved['_fetched'][:10]}")
    checks = cache.setdefault("options", {})
    need = [r for r in rows if not (cb and norm_ticker(r["t"]) in cb)
            and not (r["t"] in checks and is_fresh(checks[r["t"]], OPT_RECHECK_DAYS))]
    need.sort(key=lambda r: (r["t"] in checks, -(r.get("adv") or 0)))
    done = 0
    for r in need[:OPT_CHECKS]:
        has = massive_has_options(r["t"], key)
        if has is None:
            if done == 0:
                log("  Massive options lookups aren't working; leaving these as Unknown")
                break
            continue
        checks[r["t"]] = {"has": has, "_fetched": now_iso()}
        done += 1
    for r in rows:
        c = checks.get(r["t"]) or {}
        if cb and norm_ticker(r["t"]) in cb:
            r["opt"] = "Yes"
        elif c and is_fresh(c, OPT_RECHECK_DAYS * 2):
            r["opt"] = "Yes" if c["has"] else "No"
        else:
            r["opt"] = "Unknown"
    tally = {k: sum(1 for r in rows if r["opt"] == k) for k in ("Yes", "No", "Unknown")}
    log(f"  options: {done} checked with Massive this run; "
        f"Yes {tally['Yes']}, No {tally['No']}, Unknown {tally['Unknown']}")


# --------------------------------------------------------------------------
# New and closed funds
# --------------------------------------------------------------------------

def massive_recent_delisted(kind, key):
    """Most recently delisted tickers of one type (one page, newest first)."""
    params = {"market": "stocks", "type": kind, "active": "false", "sort": "delisted_utc",
              "order": "desc", "limit": "1000", "apiKey": key}
    url = f"{MASSIVE_BASE}/v3/reference/tickers?" + urllib.parse.urlencode(params)
    try:
        data = http_json(url)
    except HttpError as e:
        log(f"  delisted {kind}: skipped ({e})")
        return []
    finally:
        time.sleep(MASSIVE_DELAY)
    return data.get("results", []) or []


def name_key(name):
    return re.sub(r"[^a-z0-9]", "", (name or "").lower())


def track_history(rows, funds, listed, key, cache, stock_syms, etf_syms, aliases):
    """Remember when each fund first showed up and when funds go away.
    `listed` = every fund ticker either source says is trading tonight (None if unsure)."""
    hist = cache.setdefault("history", {})
    known = hist.setdefault("known", {})
    closed = hist.setdefault("closed", {})
    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    seeding = not known
    cur = {r["t"]: r for r in rows}
    figi_now = {f.get("composite_figi"): f["ticker"] for f in funds if f.get("composite_figi")}
    name_now = {name_key(r["n"]): r["t"] for r in rows}

    def renamed_to(old_t, figi, name):
        new_t = figi_now.get(figi) if figi else None
        if not new_t or new_t == old_t:
            new_t = name_now.get(name_key(name))
        return new_t if new_t and new_t != old_t and new_t in cur else None

    def record(t, info, date):
        to = renamed_to(t, info.get("figi"), info.get("n"))
        closed[t] = {"t": t, "n": info.get("n", ""), "dir": info.get("dir", ""),
                     "lev": info.get("lev"), "u": info.get("u", ""), "iss": info.get("iss", ""),
                     "date": date, "to": to or ""}
        if to:
            known.setdefault(to, {})["from"] = t

    # 1. Massive's own delisting dates (exact dates, and covers closures before tracking began)
    cutoff = (datetime.now(timezone.utc) - timedelta(days=CLOSED_DAYS)).strftime("%Y-%m-%d")
    found = 0
    for kind in ("ETF", "ETN"):
        for f in massive_recent_delisted(kind, key):
            t, name = f.get("ticker", ""), f.get("name", "") or ""
            date = (f.get("delisted_utc") or "")[:10]
            if not t or not date or date < cutoff or t in cur:
                continue
            lev = parse_leverage(name)
            if lev is None or is_excluded(name):
                continue
            u = find_underlying(name, t, stock_syms, etf_syms, aliases).get("u", "")
            record(t, {"n": name, "dir": lev[1], "lev": fmt_lev(lev[0]), "u": u,
                       "iss": issuer_of(name), "figi": f.get("composite_figi")}, date)
            found += 1
    log(f"  {found} leveraged/inverse funds delisted in the last {CLOSED_DAYS} days (Massive)")

    # 2. Our own night-to-night comparison, for anything Massive hasn't caught up on
    gone = [t for t in known if t not in cur]
    if listed is None:
        log("  skipping closure check: a ticker source failed tonight")
    else:
        really_gone = [t for t in gone if norm_ticker(t) not in listed]
        if len(really_gone) > CLOSE_GUARD:
            log(f"  WARNING: {len(really_gone)} funds vanished at once; treating it as a bad "
                f"download and not marking any as closed")
        else:
            for t in really_gone:
                if t not in closed:
                    record(t, known[t], today)
                    log(f"  closed or renamed: {t} {known[t].get('n', '')}")
                known.pop(t, None)
        for t in gone:   # still trading, just no longer counted as leveraged: forget quietly
            if t in known and norm_ticker(t) in listed:
                known.pop(t)
    for t in list(closed):
        if t in cur or closed[t]["date"] < (datetime.now(timezone.utc) - timedelta(days=365)).strftime("%Y-%m-%d"):
            closed.pop(t)

    figi_of = {f["ticker"]: f.get("composite_figi") for f in funds}
    for t, r in cur.items():
        k = known.setdefault(t, {"first": "" if seeding else today})
        k.setdefault("first", "" if seeding else today)
        k.update({"n": r["n"], "dir": r["dir"], "lev": r["lev"], "u": r.get("u", ""),
                  "iss": r["iss"], "figi": figi_of.get(t) or k.get("figi")})
    if seeding:
        log(f"  started tracking {len(cur)} funds (new launches are dated from tonight on)")
    return [v for v in sorted(closed.values(), key=lambda c: c["date"], reverse=True)
            if v["date"] >= cutoff]


def mark_new(rows, cache):
    """r['new'] = launch date when the fund launched in the last NEW_DAYS days."""
    known = cache.get("history", {}).get("known", {})
    cutoff = (datetime.now(timezone.utc) - timedelta(days=NEW_DAYS)).strftime("%Y-%m-%d")
    for r in rows:
        k = known.get(r["t"], {})
        if k.get("from"):
            continue   # a renamed fund isn't a new one
        d = r.get("inc") or k.get("first") or ""
        if d >= cutoff:
            r["new"] = d


# --------------------------------------------------------------------------
# Classification
# --------------------------------------------------------------------------

# Phrases that look like "short" or "ultra" but are bond duration or income
# products, not leverage.
EXCLUDE_PHRASES = [
    "short-term", "short term", "short duration", "short maturity",
    "ultra-short", "ultra short", "ultrashort income", "ultrashort bond",
    "short treasury", "short-dated", "option income", "covered call",
    "buffer", "premium income", "yieldmax", "income strategy",
    "short high yield", "short-duration",
    "ultrashort fixed", "ultrashort tax", "ultrashort muni",
]

ISSUERS = [
    ("direxion", "Direxion"), ("proshares", "ProShares"),
    ("graniteshares", "GraniteShares"), ("tradr", "Tradr"),
    ("defiance", "Defiance"), ("t-rex", "REX / Tuttle"),
    ("rex ", "REX Shares"), ("leverage shares", "Leverage Shares"),
    ("roundhill", "Roundhill"), ("volatility shares", "Volatility Shares"),
    ("microsectors", "MicroSectors (BMO)"), ("axs", "AXS"),
    ("kurv", "Kurv"), ("ishares", "iShares"), ("tuttle", "Tuttle Capital"),
    ("valkyrie", "Valkyrie"), ("cyber hornet", "Cyber Hornet"),
    ("21shares", "21Shares"), ("2x", "Other"),
]

# Words in fund names that look like tickers but are not.
STOPWORDS = {
    "ETF", "ETN", "ETFS", "ETNS", "DAILY", "LONG", "SHORT", "BULL", "BEAR",
    "TARGET", "US", "USA", "X", "II", "III", "INC", "LLC", "LP", "TRUST",
    "FUND", "SHARES", "INDEX", "THE", "AND", "OF", "S", "P", "NYSE", "FANG",
    "CSI", "MSCI", "FTSE", "BMO", "REX", "AXS", "GX", "UBS", "NA", "BTC",
    "ETH", "SOL", "XRP", "VIX", "AI", "A", "I", "IN", "ON", "UP", "DOWN",
    "PLUS", "PRO", "MAX", "NEW", "ONE", "TWO", "DJ", "GDX", "GDXJ", "WTI",
    "ADR", "ADRS", "CL", "CLASS", "SER", "SERIES", "ULTRA", "SP", "NDX",
}

# (pattern, underlying label, kind, sector, industry); first match wins
THEMES = [
    (r"fang", "NYSE FANG+ Index", "Index", "Technology", "Mega-Cap Tech"),
    (r"magnificent|mag 7|mag7", "Magnificent 7", "Index", "Technology", "Mega-Cap Tech"),
    (r"semiconductor|\bsox\b", "Semiconductor Index (SOXX)", "Sector", "Technology", "Semiconductors"),
    (r"nasdaq[- ]?100|\bqqq\b|innovation 100|us tech 100", "Nasdaq-100 (QQQ)", "Index", "Broad Market", "Large-Cap Growth"),
    (r"s&p ?500|\bspy\b|s&p500", "S&P 500 (SPY)", "Index", "Broad Market", "Large-Cap Blend"),
    (r"dow ?30|dow jones|\bdow\b", "Dow Jones Industrial Average (DIA)", "Index", "Broad Market", "Large-Cap Blend"),
    (r"russell ?2000|small ?cap", "Russell 2000 (IWM)", "Index", "Broad Market", "Small-Cap"),
    (r"mid ?cap", "S&P MidCap 400 (MDY)", "Index", "Broad Market", "Mid-Cap"),
    (r"\bvix\b", "VIX Futures (VIX)", "Volatility", "Volatility", "VIX Futures"),
    (r"bitcoin", "Bitcoin", "Crypto", "Crypto", "Bitcoin"),
    (r"\bether\b|ethereum", "Ether", "Crypto", "Crypto", "Ether"),
    (r"solana", "Solana", "Crypto", "Crypto", "Solana"),
    (r"\bxrp\b", "XRP", "Crypto", "Crypto", "XRP"),
    (r"crypto|blockchain", "Crypto basket", "Crypto", "Crypto", "Crypto Basket"),
    (r"biotech", "Biotech Index (XBI)", "Sector", "Healthcare", "Biotechnology"),
    (r"pharma", "Pharmaceutical Index", "Sector", "Healthcare", "Drug Manufacturers"),
    (r"health ?care", "Health Care Sector (XLV)", "Sector", "Healthcare", "Healthcare Sector"),
    (r"regional bank", "Regional Banks (KRE)", "Sector", "Financial Services", "Banks - Regional"),
    (r"\bbank", "Banks", "Sector", "Financial Services", "Banks"),
    (r"financial", "Financial Sector (XLF)", "Sector", "Financial Services", "Financial Sector"),
    (r"junior gold", "Junior Gold Miners (GDXJ)", "Sector", "Basic Materials", "Gold Miners"),
    (r"gold miner", "Gold Miners (GDX)", "Sector", "Basic Materials", "Gold Miners"),
    (r"silver miner", "Silver Miners", "Sector", "Basic Materials", "Silver Miners"),
    (r"\bgold\b", "Gold (GLD)", "Commodity", "Commodities", "Gold"),
    (r"\bsilver\b", "Silver (SLV)", "Commodity", "Commodities", "Silver"),
    (r"natural gas", "Natural Gas (UNG)", "Commodity", "Commodities", "Natural Gas"),
    (r"oil ?& ?gas|oil and gas|exploration", "Oil & Gas E&P (XOP)", "Sector", "Energy", "Oil & Gas E&P"),
    (r"crude|\boil\b", "Crude Oil (USO)", "Commodity", "Commodities", "Crude Oil"),
    (r"energy", "Energy Sector (XLE)", "Sector", "Energy", "Energy Sector"),
    (r"uranium|nuclear", "Uranium / Nuclear", "Sector", "Energy", "Uranium"),
    (r"20\+ ?y|long[- ]term treasur", "20+ Year Treasuries (TLT)", "Bonds", "Fixed Income", "Long-Term Treasuries"),
    (r"7-10 ?y", "7-10 Year Treasuries", "Bonds", "Fixed Income", "Intermediate Treasuries"),
    (r"treasur|bond", "Treasuries", "Bonds", "Fixed Income", "Treasuries"),
    (r"china|csi 300", "China", "International", "International", "China"),
    (r"emerging", "Emerging Markets", "International", "International", "Emerging Markets"),
    (r"india", "India", "International", "International", "India"),
    (r"brazil", "Brazil", "International", "International", "Brazil"),
    (r"mexico", "Mexico", "International", "International", "Mexico"),
    (r"korea", "South Korea", "International", "International", "South Korea"),
    (r"japan", "Japan", "International", "International", "Japan"),
    (r"europe|eurozone", "Europe", "International", "International", "Europe"),
    (r"developed markets|eafe", "Developed Markets", "International", "International", "Developed Markets"),
    (r"real estate|reit", "Real Estate Sector (XLRE)", "Sector", "Real Estate", "Real Estate Sector"),
    (r"homebuilder", "Homebuilders (XHB)", "Sector", "Consumer Cyclical", "Residential Construction"),
    (r"retail", "Retail", "Sector", "Consumer Cyclical", "Retail"),
    (r"consumer discretionary", "Consumer Discretionary", "Sector", "Consumer Cyclical", "Consumer Discretionary"),
    (r"consumer staples", "Consumer Staples", "Sector", "Consumer Defensive", "Consumer Staples"),
    (r"utilit", "Utilities Sector (XLU)", "Sector", "Utilities", "Utilities Sector"),
    (r"aerospace|defense", "Aerospace & Defense", "Sector", "Industrials", "Aerospace & Defense"),
    (r"transport", "Transportation", "Sector", "Industrials", "Transportation"),
    (r"industrial", "Industrials Sector (XLI)", "Sector", "Industrials", "Industrials Sector"),
    (r"materials", "Materials Sector", "Sector", "Basic Materials", "Materials Sector"),
    (r"communication", "Communication Services", "Sector", "Communication Services", "Communication Services"),
    (r"cloud", "Cloud Computing", "Sector", "Technology", "Cloud Computing"),
    (r"cyber", "Cybersecurity", "Sector", "Technology", "Cybersecurity"),
    (r"quantum", "Quantum Computing", "Sector", "Technology", "Quantum Computing"),
    (r"artificial intelligence|\bai\b|robotics", "AI & Robotics", "Sector", "Technology", "AI & Robotics"),
    (r"internet", "Internet", "Sector", "Technology", "Internet"),
    (r"innovation", "Innovation", "Sector", "Technology", "Innovation"),
    (r"technology|\btech\b", "Technology Sector (XLK)", "Sector", "Technology", "Technology Sector"),
    (r"cannabis", "Cannabis", "Sector", "Healthcare", "Cannabis"),
]


def parse_leverage(name):
    """Return (leverage, direction) or None if the fund is not leveraged/inverse."""
    low = name.lower()
    inverse_word = re.search(r"\b(short|inverse|bear|ultrashort)\b", low) is not None

    m = re.search(r"(-?\d+(?:\.\d+)?)\s*x\b", low)
    if m:
        val = float(m.group(1))
        if val < 0:
            return abs(val), "Inverse"
        if 1 <= val <= 5:
            direction = "Inverse" if inverse_word else "Long"
            if direction == "Long" and val == 1:
                return None
            return val, direction

    if "ultrapro short" in low:
        return 3.0, "Inverse"
    if "ultrapro" in low:
        return 3.0, "Long"
    if "ultrashort" in low:
        return 2.0, "Inverse"
    if re.search(r"\bultra\b", low) and "proshares" in low:
        return 2.0, "Long"
    if low.startswith("proshares short"):
        return 1.0, "Inverse"
    if re.search(r"\b(bear|inverse)\b", low):
        return 1.0, "Inverse"
    if re.search(r"\bshort\b", low) and "daily" in low:
        return 1.0, "Inverse"
    return None


# Actively managed short funds: no fixed multiple, so no leverage reset at all
ACTIVE_FUNDS = {"HDGE", "QBER"}


def reset_of(name, ticker):
    """How often the fund resets its leverage. Almost all reset daily; a few say
    otherwise in their name. ETRACS 'Monthly Pay' / 'Quarterly Pay' describes the
    coupon, not the reset: their 1.5x notes reset quarterly and 2x notes monthly."""
    if ticker in ACTIVE_FUNDS:
        return "Active"
    low = name.lower()
    if "etracs" in low:
        return "Quarterly" if re.search(r"\b1\.5\s*x", low) else "Monthly"
    for word, label in (("weekly", "Weekly"), ("monthly", "Monthly"), ("quarterly", "Quarterly")):
        if word in low:
            return label
    return "Daily"


def is_excluded(name):
    low = name.lower()
    if re.search(r"\bvix\b", low):
        return False
    return any(p in low for p in EXCLUDE_PHRASES)


def issuer_of(name):
    low = name.lower()
    for key, label in ISSUERS:
        if key in low:
            return label
    return "Other"


# Massive exchange codes -> TradingView prefixes
TV_EXCHANGE = {"XNAS": "NASDAQ", "XNYS": "NYSE", "ARCX": "AMEX", "XASE": "AMEX",
               "BATS": "CBOE", "EDGX": "CBOE", "EDGA": "CBOE"}


def fmt_lev(v):
    return int(v) if float(v).is_integer() else v


def find_underlying(name, own_ticker, stock_syms, etf_syms, aliases):
    """Return dict with underlying info based on the fund name."""
    # 1. explicit ticker in the name, e.g. "GraniteShares 2x Long NVDA Daily ETF"
    for tok in re.findall(r"\b[A-Z][A-Z.]{0,5}\b", name):
        tok = tok.rstrip(".")
        if len(tok) < 2 or tok in STOPWORDS or tok == own_ticker:
            continue
        if tok in stock_syms:
            return {"u": tok, "kind": "Single Stock"}

    # 2. company name in the fund name, e.g. "T-Rex 2X Long Tesla Daily Target ETF"
    low = name.lower()
    for alias in sorted(aliases, key=len, reverse=True):
        if re.search(r"\b" + re.escape(alias) + r"\b", low):
            return {"u": aliases[alias], "kind": "Single Stock"}

    # 3. index, sector, commodity or crypto theme; the ETF in brackets
    #    (QQQ, SPY, SOXX...) becomes the underlying so it groups and searches like a stock
    for pat, label, kind, sector, industry in THEMES:
        if re.search(pat, low):
            m = re.search(r"\(([A-Z]{2,5})\)$", label)
            return {"u": m.group(1) if m else "", "un": label, "kind": kind, "sec": sector, "ind": industry}

    # 4. another ETF named in the fund name
    for tok in re.findall(r"\b[A-Z]{2,5}\b", name):
        if tok not in STOPWORDS and tok != own_ticker and tok in etf_syms:
            return {"u": tok, "un": etf_syms[tok], "kind": "ETF", "sec": "Other", "ind": ""}

    return {"u": "", "un": "", "kind": "Other", "sec": "Other", "ind": ""}


# --------------------------------------------------------------------------
# FMP enrichment
# --------------------------------------------------------------------------

class FMP:
    def __init__(self, key, cache):
        self.key = key
        self.cache = cache
        self.calls = 0
        self.fund_profile_ok = True
        self.etf_info_ok = not cache.get("etf_info_blocked_until") or \
            cache["etf_info_blocked_until"] < now_iso()

    def _get(self, path, symbol):
        if self.calls >= FMP_BUDGET:
            return None
        url = f"{FMP_BASE}/{path}?" + urllib.parse.urlencode({"symbol": symbol, "apikey": self.key})
        self.calls += 1
        time.sleep(FMP_DELAY)
        data = http_json(url)
        if isinstance(data, list):
            return data[0] if data else {}
        if isinstance(data, dict) and ("Error Message" in data or "error" in data):
            raise HttpError(402, json.dumps(data))
        return data

    def profile(self, symbol):
        store = self.cache.setdefault("profiles", {})
        if symbol in store and is_fresh(store[symbol]):
            return store[symbol]
        try:
            # FMP writes class shares with a dash (BRK-B); Massive uses a dot (BRK.B)
            p = self._get("profile", symbol.replace(".", "-"))
        except HttpError as e:
            log(f"  FMP profile {symbol}: {e}")
            return store.get(symbol)
        if p is None:
            return store.get(symbol)
        store[symbol] = {"name": p.get("companyName", ""), "sec": p.get("sector", ""),
                         "ind": p.get("industry", ""), "_fetched": now_iso()}
        return store[symbol]

    def fund_profile(self, symbol):
        """The free profile endpoint works for US funds too. Its market cap for a fund
        is shares outstanding x price, which is the fund's size (AUM). We keep the
        share count implied by it so AUM can follow each night's closing price."""
        store = self.cache.setdefault("fund_profiles", {})
        if symbol in store and is_fresh(store[symbol], FUND_CACHE_DAYS):
            return store[symbol]
        if not self.fund_profile_ok:
            return store.get(symbol)
        try:
            p = self._get("profile", symbol)
        except HttpError as e:
            log(f"  FMP fund profile {symbol}: {e}")
            if e.code in (401, 402, 403):
                self.fund_profile_ok = False
            return store.get(symbol)
        if p is None:
            return store.get(symbol)
        mcap = p.get("marketCap") or p.get("mktCap")
        price = p.get("price")
        store[symbol] = {
            "shares": (mcap / price) if mcap and price else None,
            "mcap": mcap,
            "ipo": (p.get("ipoDate") or "")[:10],
            "_fetched": now_iso(),
        }
        return store[symbol]

    def etf_info(self, symbol):
        store = self.cache.setdefault("etf_info", {})
        if symbol in store and is_fresh(store[symbol]):
            return store[symbol]
        if not self.etf_info_ok:
            return store.get(symbol)
        try:
            d = self._get("etf/info", symbol)
        except HttpError as e:
            if e.code in (401, 402, 403):
                log("  FMP etf/info is not available on this plan; skipping ETF details for 30 days.")
                self.etf_info_ok = False
                self.cache["etf_info_blocked_until"] = (
                    datetime.now(timezone.utc) + timedelta(days=30)).isoformat(timespec="seconds")
            else:
                log(f"  FMP etf/info {symbol}: {e}")
            return store.get(symbol)
        if d is None:
            return store.get(symbol)
        store[symbol] = {
            "er": d.get("expenseRatio"),
            "aum": d.get("assetsUnderManagement") or d.get("aum"),
            "inc": (d.get("inceptionDate") or "")[:10],
            "_fetched": now_iso(),
        }
        return store[symbol]


# --------------------------------------------------------------------------
# Massive: daily volume (grouped daily bars, one call = every ticker for a day)
# --------------------------------------------------------------------------

VOLUME_DAYS = 20        # trading days used for averages


def fetch_daily_bars(key, cache, wanted):
    """Keep the last VOLUME_DAYS trading days of bars for the wanted tickers in
    the cache. Only days not already cached are downloaded."""
    daily = cache.setdefault("daily", {})
    # drop tickers we no longer care about to keep the cache small
    for d in list(daily):
        daily[d] = {t: v for t, v in daily[d].items() if t in wanted}

    day = datetime.now(timezone.utc).date()
    calls = 0
    for _ in range(VOLUME_DAYS * 2 + 10):
        ds = day.isoformat()
        day -= timedelta(days=1)
        # stop once we hold VOLUME_DAYS trading days at or after this date
        if len([d for d in daily if daily[d] and d >= ds]) >= VOLUME_DAYS:
            break
        if datetime.fromisoformat(ds).weekday() >= 5 or ds in daily:
            continue
        url = (f"{MASSIVE_BASE}/v2/aggs/grouped/locale/us/market/stocks/{ds}?"
               + urllib.parse.urlencode({"adjusted": "true", "apiKey": key}))
        calls += 1
        try:
            data = http_json(url)
        except HttpError as e:
            log(f"  {ds}: not available yet ({e.code})")
            time.sleep(MASSIVE_DELAY)
            continue
        res = data.get("results") or []
        if res:                             # empty = holiday or not published yet
            daily[ds] = {b["T"]: [b.get("v", 0), b.get("h", 0), b.get("l", 0), b.get("c", 0)]
                         for b in res if b.get("T") in wanted}
            log(f"  {ds}: {len(daily[ds])} tickers")
        time.sleep(MASSIVE_DELAY)

    # keep only the most recent VOLUME_DAYS trading days
    for d in sorted([d for d in daily if daily[d]], reverse=True)[VOLUME_DAYS:]:
        del daily[d]
    for d in [d for d in daily if not daily[d]]:
        del daily[d]
    return calls


def volume_stats(cache, ticker):
    daily = cache.get("daily", {})
    bars = [daily[d][ticker] for d in sorted(daily, reverse=True) if ticker in daily[d]]
    bars = [b for b in bars if b[3] and b[2]]
    if not bars:
        return {}
    vols = [b[0] for b in bars]
    dollar = [b[0] * b[3] for b in bars]
    ranges = [(b[1] / b[2] - 1) * 100 for b in bars if b[2] > 0]
    return {
        "px": round(bars[0][3], 2),
        "lv": int(bars[0][0]),
        "av": int(sum(vols) / len(vols)),
        "adv": int(sum(dollar) / len(dollar)),
        "adr": round(sum(ranges) / len(ranges), 2) if ranges else None,
        "nd": len(bars),
    }


# --------------------------------------------------------------------------
# Main
# --------------------------------------------------------------------------

def main():
    load_env()
    massive_key = os.environ.get("MASSIVE_API_KEY", "").strip()
    fmp_key = os.environ.get("FMP_API_KEY", "").strip()
    if not massive_key:
        sys.exit("MASSIVE_API_KEY is missing. Add it to .env or your environment.")
    if not fmp_key:
        log("FMP_API_KEY is missing; sector/industry details will be limited.")

    DATA.mkdir(exist_ok=True)
    cache = load_json(CACHE_FILE, {})
    overrides = load_json(OVERRIDES_FILE, {})
    aliases = {k.lower(): v for k, v in overrides.get("aliases", {}).items()}
    force_include = set(overrides.get("include", []))
    force_exclude = set(overrides.get("exclude", []))
    fixes = overrides.get("etfs", {})

    log("Downloading ticker lists from Massive (about 4 minutes on the free plan)...")
    # ETS = single-security ETFs and ETV = exchange-traded vehicles; some newer
    # single-stock funds (ProShares Ultra SK hynix, Ultra SpaceX...) are filed there
    funds, seen = [], set()
    for kind in ("ETF", "ETN", "ETS", "ETV"):
        lst = massive_list(kind, massive_key) if kind in ("ETF", "ETN") \
            else massive_list_safe(kind, massive_key)
        for f in lst:
            if f.get("ticker") and f["ticker"] not in seen:
                seen.add(f["ticker"])
                funds.append(f)
    massive_seen = set(seen)

    # Second source: the exchange's own symbol directory. Same ticker = same fund,
    # so anything Massive already has is skipped and Massive's name is kept.
    log("Downloading the Nasdaq Trader symbol directory (no key needed)...")
    nasdaq = nasdaq_symbols()
    nasdaq_seen, nasdaq_stocks = set(), []
    if nasdaq:
        nasdaq_funds, nasdaq_stocks = nasdaq
        massive_norm = {norm_ticker(t) for t in massive_seen}
        for f in nasdaq_funds:
            nasdaq_seen.add(f["ticker"])
            if f["ticker"] not in massive_norm and f["ticker"] not in seen:
                seen.add(f["ticker"])
                funds.append(f)
    for sym in sorted(force_include - seen):
        f = massive_ticker(sym, massive_key)
        if f:
            log(f"  added {sym} from overrides 'include': {f.get('name', '')}")
            seen.add(sym)
            funds.append(f)
    stocks = massive_list("CS", massive_key) + massive_list("ADRC", massive_key)
    stock_syms = {s["ticker"]: s.get("name", "") for s in stocks}
    # brand-new listings Massive hasn't picked up yet
    massive_stock_norm = {norm_ticker(t) for t in stock_syms}
    for s in nasdaq_stocks:
        if s["ticker"] not in massive_stock_norm:
            stock_syms[s["ticker"]] = s["name"]
    etf_syms = {f["ticker"]: f.get("name", "") for f in funds}

    log("Classifying funds...")
    rows = []
    for f in funds:
        t, name = f["ticker"], f.get("name", "") or ""
        if t in force_exclude:
            continue
        lev = parse_leverage(name)
        if t not in force_include:
            if lev is None or is_excluded(name):
                continue
        if lev is None:
            lev = (2.0, "Long")
        row = {
            "t": t, "n": name, "iss": issuer_of(name),
            "dir": lev[1], "lev": fmt_lev(lev[0]),
            "type": "ETN" if f.get("type") == "ETN" else "ETF",
            "ex": TV_EXCHANGE.get(f.get("primary_exchange", ""), ""),
            "rst": reset_of(name, t),
        }
        fix = fixes.get(t, {})
        if fix.get("u") and fix.get("kind", "Single Stock") == "Single Stock":
            # hand-set stock underlying: skip name parsing so sector/industry come from FMP
            row.update({"u": fix["u"], "kind": "Single Stock"})
        else:
            row.update(find_underlying(name, t, stock_syms, etf_syms, aliases))
        if row["kind"] == "Single Stock" and not row.get("un"):
            row["un"] = stock_syms.get(row["u"], "")
        row.update(fixes.get(t, {}))
        rows.append(row)
    log(f"  {len(rows)} leveraged/inverse funds found")

    # Which source found what, so new launches and gaps stand out in the Actions log
    if nasdaq:
        massive_norm = {norm_ticker(t) for t in massive_seen}
        only_nasdaq = sorted(r["t"] for r in rows if norm_ticker(r["t"]) not in massive_norm)
        only_massive = sorted(r["t"] for r in rows if norm_ticker(r["t"]) not in nasdaq_seen)
        log(f"  only in Nasdaq Trader ({len(only_nasdaq)}): {', '.join(only_nasdaq) or 'none'}")
        log(f"  only in Massive ({len(only_massive)}): {', '.join(only_massive) or 'none'}")
        write_summary(
            f"### Leverage Scout sources\n\n{len(rows)} leveraged/inverse funds.\n\n"
            f"**Only in Nasdaq Trader ({len(only_nasdaq)}):** {', '.join(only_nasdaq) or 'none'}\n\n"
            f"**Only in Massive ({len(only_massive)}):** {', '.join(only_massive) or 'none'}\n")
    else:
        write_summary("### Leverage Scout sources\n\n"
                      "Nasdaq Trader couldn't be read this run, so only Massive was used.\n")

    log("Downloading daily volume from Massive (first run about 5 minutes, then 1 call a day)...")
    wanted = {r["t"] for r in rows} | {r["u"] for r in rows if r.get("u")}
    fetch_daily_bars(massive_key, cache, wanted)

    if fmp_key:
        fmp = FMP(fmp_key, cache)
        log(f"Enriching from FMP (budget {FMP_BUDGET} calls)...")
        # single-stock profiles first, most valuable
        for sym in sorted({r["u"] for r in rows if r["kind"] == "Single Stock" and r["u"]}):
            fmp.profile(sym)
        for r in rows:
            fmp.etf_info(r["t"])
        # Fund size for AUM: funds never looked up come first, busiest first, then the
        # oldest lookups. The daily budget fills the rest over a few nights.
        fp = cache.get("fund_profiles", {})
        order = sorted(rows, key=lambda r: (r["t"] in fp, fp.get(r["t"], {}).get("_fetched", ""),
                                            -(volume_stats(cache, r["t"]).get("adv") or 0)))
        before = fmp.calls
        for r in order:
            if fmp.calls >= FMP_BUDGET:
                break
            fmp.fund_profile(r["t"])
        have = sum(1 for r in rows if (cache.get("fund_profiles", {}).get(r["t"]) or {}).get("shares"))
        log(f"  fund sizes: {fmp.calls - before} looked up this run, {have}/{len(rows)} funds have AUM")
        log(f"  used {fmp.calls} FMP calls")

    profiles = cache.get("profiles", {})
    infos = cache.get("etf_info", {})
    for r in rows:
        if r["kind"] == "Single Stock":
            p = profiles.get(r["u"]) or {}
            r["un"] = p.get("name") or r.get("un", "")
            r.setdefault("sec", p.get("sec") or "Unknown")
            r.setdefault("ind", p.get("ind") or "")
            if not r["sec"]:
                r["sec"] = "Unknown"
        i = infos.get(r["t"]) or {}
        r["er"] = i.get("er")
        r["aum"] = i.get("aum")
        r["inc"] = i.get("inc") or ""
        r.update(volume_stats(cache, r["t"]))
        fp = cache.get("fund_profiles", {}).get(r["t"]) or {}
        if r["aum"] is None and fp.get("shares"):
            # share count from the last lookup x tonight's close
            r["aum"] = int(fp["shares"] * r["px"]) if r.get("px") else (int(fp["mcap"]) if fp.get("mcap") else None)
            if r["aum"] is not None and r["aum"] < 250_000:
                r["aum"] = None   # brand-new funds often show a placeholder share count; no real fund is this small
        if not r["inc"] and fp.get("ipo"):
            r["inc"] = fp["ipo"]
        if r.get("u"):
            us = volume_stats(cache, r["u"])
            r["uadr"] = us.get("adr")
            r["uadv"] = us.get("adv")
        r.update(fixes.get(r["t"], {}))   # manual fixes always win

    log("Checking which funds have options...")
    options_status(rows, cache, massive_key)

    log("Tracking new and closed funds...")
    listed = None
    if nasdaq:   # only trust a disappearance when both sources were read tonight
        listed = {norm_ticker(t) for t in massive_seen} | nasdaq_seen
    closed = track_history(rows, funds, listed, massive_key, cache, stock_syms, etf_syms, aliases)
    mark_new(rows, cache)
    log(f"  {sum(1 for r in rows if r.get('new'))} funds launched in the last {NEW_DAYS} days, "
        f"{len(closed)} closed or renamed in the last {CLOSED_DAYS}")

    rows.sort(key=lambda r: -(r.get("adv") or 0))
    payload = {"updated": now_iso(), "source": "Massive + Financial Modeling Prep",
               "count": len(rows), "etfs": rows, "closed": closed,
               "newDays": NEW_DAYS, "closedDays": CLOSED_DAYS}

    OUT_JSON.write_text(json.dumps(payload, indent=1), encoding="utf-8")
    OUT_JS.write_text("window.LEVERAGE_SCOUT = " + json.dumps(payload) + ";\n", encoding="utf-8")
    CACHE_FILE.write_text(json.dumps(cache, indent=1), encoding="utf-8")
    log(f"Done. Wrote {len(rows)} funds to {OUT_JSON.relative_to(ROOT)} and {OUT_JS.relative_to(ROOT)}")


if __name__ == "__main__":
    main()
