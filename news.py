"""Headlines and market prices for the new-tab page.

Tech: Hacker News (front page, by points), Lobsters, Ars Technica, The Register, TechCrunch.
Markets: MarketWatch (bulletins, real-time), Investing.com (stocks, forex, economy).
Prices: Yahoo Finance chart data (stocks, indices, gold, currencies; no key) and CoinGecko (crypto; no key).
Everything is fetched by your own portal, a few times an hour at most, and cached.
"""
import concurrent.futures as cf
import csv
import email.utils
import html
import io
import json
import re
import threading
import time
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET

UA = "Mozilla/5.0 (KHA-Infotech-Portal news reader)"
TECH = [
    ("Hacker News", "hn", "https://hn.algolia.com/api/v1/search?tags=front_page&hitsPerPage=30"),
    ("Lobsters", "lobsters", "https://lobste.rs/hottest.json"),
    ("Ars Technica", "rss", "https://feeds.arstechnica.com/arstechnica/index"),
    ("The Register", "rss", "https://www.theregister.com/headlines.atom"),
    ("TechCrunch", "rss", "https://techcrunch.com/feed/"),
]
MARKETS = [
    ("MarketWatch", "rss", "https://feeds.content.dowjones.io/public/rss/mw_bulletins"),
    ("MarketWatch", "rss", "https://feeds.content.dowjones.io/public/rss/mw_realtimeheadlines"),
    ("Investing.com", "rss", "https://www.investing.com/rss/news_25.rss"),
    ("Investing.com", "rss", "https://www.investing.com/rss/news_1.rss"),
    ("Investing.com", "rss", "https://www.investing.com/rss/news_95.rss"),
]
DEFAULT_TICKERS = ["^GSPC", "^IXIC", "^DJI", "^AXJO", "NVDA", "AAPL", "TSLA", "MSFT", "GC=F", "CL=F", "AUDUSD=X", "BTC", "ETH", "SOL"]
NAMES = {"^GSPC": "S&P 500", "^IXIC": "Nasdaq", "^DJI": "Dow", "^AXJO": "ASX 200", "^FTSE": "FTSE", "^N225": "Nikkei", "GC=F": "Gold",
         "SI=F": "Silver", "CL=F": "Oil", "AUDUSD=X": "AUD/USD", "EURUSD=X": "EUR/USD", "BTC": "Bitcoin", "ETH": "Ether", "SOL": "Solana"}
COINS = {"BTC": "bitcoin", "ETH": "ethereum", "SOL": "solana", "XRP": "ripple", "DOGE": "dogecoin", "ADA": "cardano", "BNB": "binancecoin"}
_cache = {}
_lock = threading.Lock()


def _get(url, timeout=12):
    req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept": "*/*"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read(3_000_000)


def _cached(key, ttl, fn):
    with _lock:
        hit = _cache.get(key)
        if hit and time.time() - hit[0] < ttl:
            return hit[1]
    val = fn()
    with _lock:
        _cache[key] = (time.time(), val)
    return val


def _clean(t):
    return re.sub(r"\s+", " ", html.unescape(re.sub(r"<[^>]+>", "", t or ""))).strip()


def _ts(s):
    if not s:
        return 0
    try:
        return int(email.utils.parsedate_to_datetime(s).timestamp())
    except Exception:
        pass
    try:
        from datetime import datetime
        from datetime import timezone
        d = datetime.fromisoformat(s.strip().replace("Z", "+00:00"))
        return int((d if d.tzinfo else d.replace(tzinfo=timezone.utc)).timestamp())
    except Exception:
        return 0


def _rss(name, url):
    root = ET.fromstring(_get(url))
    out = []
    for it in root.iter():
        tag = it.tag.split("}")[-1]
        if tag not in ("item", "entry"):
            continue
        get = lambda n: next((c for c in it if c.tag.split("}")[-1] == n), None)
        t, l = get("title"), get("link")
        link = (l.get("href") if l is not None and l.get("href") else (l.text if l is not None else "")) or ""
        d = get("pubDate") or get("published") or get("updated") or get("date")
        title = _clean(t.text if t is not None else "")
        if title and link.startswith("http"):
            out.append({"title": title, "url": link.strip(), "source": name, "ts": _ts(d.text if d is not None else "")})
    return out[:25]


def _hn(name, url):
    d = json.loads(_get(url))
    return [{"title": h.get("title", ""), "url": h.get("url") or f"https://news.ycombinator.com/item?id={h['objectID']}", "source": name,
             "ts": int(h.get("created_at_i") or 0), "points": h.get("points"), "comments": h.get("num_comments"),
             "discuss": f"https://news.ycombinator.com/item?id={h['objectID']}"} for h in d.get("hits", []) if h.get("title")]


def _lobsters(name, url):
    return [{"title": s.get("title", ""), "url": s.get("url") or s.get("comments_url"), "source": name, "ts": _ts(s.get("created_at")),
             "points": s.get("score"), "comments": s.get("comment_count"), "discuss": s.get("comments_url")} for s in json.loads(_get(url))[:25]]


def _feed(src):
    name, kind, url = src
    try:
        return {"hn": _hn, "lobsters": _lobsters, "rss": _rss}[kind](name, url), None
    except Exception as e:
        return [], f"{name}: {e.__class__.__name__}"


def headlines():
    def build():
        out, errs = {}, []
        with cf.ThreadPoolExecutor(8) as ex:
            for group, srcs in (("tech", TECH), ("markets", MARKETS)):
                items = []
                for res, err in ex.map(_feed, srcs):
                    items += res[:15]
                    if err:
                        errs.append(err)
                seen, uniq = set(), []
                for i in sorted(items, key=lambda x: -x["ts"]):
                    k = re.sub(r"\W+", "", i["title"].lower())[:60]
                    if k not in seen:
                        seen.add(k)
                        uniq.append(i)
                out[group] = uniq[:60]
        day = time.time() - 2 * 86400
        for g in ("tech", "markets"):
            out[g] = [i for i in out[g] if not i["ts"] or i["ts"] > day] or out[g]
        out["errors"] = errs
        out["at"] = int(time.time())
        return out
    return _cached("headlines", 600, build)


def _yahoo(sym):
    d = json.loads(_get("https://query1.finance.yahoo.com/v8/finance/chart/" + urllib.parse.quote(sym, safe="") + "?range=1d&interval=1d"))
    m = d["chart"]["result"][0]["meta"]
    p, prev = m.get("regularMarketPrice"), m.get("chartPreviousClose") or m.get("previousClose")
    if p is None:
        return None
    return {"sym": sym, "name": NAMES.get(sym, m.get("symbol", sym)), "price": p,
            "change": round((p - prev) / prev * 100, 2) if prev else 0, "basis": "day"}


def quotes(symbols=None):
    syms = [s.strip().upper() for s in (symbols or DEFAULT_TICKERS) if re.fullmatch(r"[\^A-Z0-9.\-=]{1,16}", s.strip().upper())][:24]

    def build():
        coins = [s for s in syms if s in COINS]
        res = {}
        if coins:
            try:
                q = urllib.parse.urlencode({"ids": ",".join(COINS[c] for c in coins), "vs_currencies": "usd", "include_24hr_change": "true"})
                d = json.loads(_get("https://api.coingecko.com/api/v3/simple/price?" + q))
                for c in coins:
                    v = d.get(COINS[c]) or {}
                    if "usd" in v:
                        res[c] = {"sym": c, "name": NAMES.get(c, c.upper()), "price": v["usd"], "change": round(v.get("usd_24h_change") or 0, 2), "basis": "24h"}
            except Exception:
                pass
        for c in coins:  # CoinGecko rate-limits now and then: fall back to Yahoo's -USD pair
            if c not in res:
                q = _safe(_yahoo, c + "-USD")
                if q:
                    res[c] = {**q, "sym": c, "name": NAMES.get(c, c)}
        with cf.ThreadPoolExecutor(8) as ex:
            for s, q in zip([s for s in syms if s not in COINS], ex.map(lambda s: _safe(_yahoo, s), [s for s in syms if s not in COINS])):
                if q:
                    res[s] = q
        return {"quotes": [res[s] for s in syms if s in res], "at": int(time.time())}
    return _cached("q:" + ",".join(syms), 120, build)


def _safe(fn, *a):
    try:
        return fn(*a)
    except Exception:
        return None
