"""Live radio and TV for KHA INFOTECH PORTAL.

Radio comes from Radio Browser (radio-browser.info), a free, community-run directory
with an open API. TV comes from iptv-org (github.com/iptv-org), an open list of
publicly available TV streams. Neither needs a key. KHA INFOTECH PORTAL only lists and plays
what these directories already publish.
"""
import hashlib
import hmac
import http.client
import ipaddress
import json
import os
import secrets
import socket
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
from paths import data as _data
UA = "KHA-Infotech-Portal/1.0 (+local app)"
BROWSER_UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0 Safari/537.36"
RB_HOSTS = ["de1.api.radio-browser.info", "de2.api.radio-browser.info", "fi1.api.radio-browser.info", "nl1.api.radio-browser.info", "at1.api.radio-browser.info"]
IPTV = "https://iptv-org.github.io/api/"
SECRET = secrets.token_bytes(16)
_lock = threading.Lock()
_cache = {}


def _get(url, timeout=20, headers=None):
    req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept": "application/json", **(headers or {})})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read()


def _cached(key, ttl, fn):
    hit = _cache.get(key)
    if hit and time.time() - hit[0] < ttl:
        return hit[1]
    val = fn()
    _cache[key] = (time.time(), val)
    return val


# ---------------- radio ----------------
def _rb(path, params):
    qs = urllib.parse.urlencode({k: v for k, v in params.items() if v not in (None, "")})
    err = None
    for h in RB_HOSTS:
        try:
            return json.loads(_get(f"https://{h}{path}?{qs}"))
        except Exception as e:  # try the next mirror
            err = e
    raise RuntimeError(f"radio directory not reachable ({err})")


def _station(s):
    def num(v):
        try:
            return round(float(v), 3)
        except (TypeError, ValueError):
            return None
    out = {"id": s.get("stationuuid"), "name": (s.get("name") or "").strip()[:120], "url": s.get("url_resolved") or s.get("url"),
           "home": s.get("homepage") or "", "logo": s.get("favicon") or "", "tags": [t for t in (s.get("tags") or "").split(",") if t][:6],
           "cc": (s.get("countrycode") or "").upper(), "country": s.get("country") or "", "state": s.get("state") or "",
           "lang": s.get("language") or "", "codec": s.get("codec") or "", "br": s.get("bitrate") or 0, "hls": bool(s.get("hls")),
           "lat": num(s.get("geo_lat")), "lon": num(s.get("geo_long")), "votes": s.get("votes") or 0}
    return out


def _with_play(s):
    return {**s, "play": proxy_url(s["url"])} if s.get("hls") and s.get("url") else s


def radio_search(q="", cc="", tag="", limit=120):
    limit = max(1, min(int(limit or 120), 500))
    key = ("rs", q.lower(), cc.upper(), tag.lower(), limit)

    def run():
        base = {"hidebroken": "true", "order": "clickcount", "reverse": "true", "limit": limit, "countrycode": cc.upper(), "tag": tag}
        got = _rb("/json/stations/search", {**base, "name": q}) if q else _rb("/json/stations/search", base)
        if q and len(got) < limit // 2:  # also match genres, e.g. "jazz"
            seen = {s["stationuuid"] for s in got}
            got += [s for s in _rb("/json/stations/search", {**base, "tag": q.lower()}) if s["stationuuid"] not in seen]
        return [_station(s) for s in got if s.get("url_resolved") or s.get("url")][:limit]
    return [_with_play(s) for s in _cached(key, 600, run)]


def radio_globe():
    """The most-played stations that have a place on the map, for the globe."""
    path = _data("radio-globe.json")

    def run():
        try:
            got = _rb("/json/stations/search", {"has_geo_info": "true", "hidebroken": "true", "order": "clickcount", "reverse": "true", "limit": 6000})
            st = [_station(s) for s in got]
            st = [s for s in st if s["lat"] is not None and s["lon"] is not None and s["url"]]
            with open(path, "w", encoding="utf-8") as f:
                json.dump(st, f)
            return st
        except Exception:
            if os.path.exists(path):
                with open(path, encoding="utf-8") as f:
                    return json.load(f)
            raise
    return _cached("rg", 6 * 3600, run)


def radio_globe_compact():
    """Small rows for the globe: [lat, lon, name, cc, place, genre, url, logo, id, play]."""
    return _cached("rgc", 6 * 3600, lambda: [[s["lat"], s["lon"], s["name"][:60], s["cc"], s["state"][:40], (s["tags"] or [""])[0][:24], s["url"], s["logo"],
                                              s["id"], proxy_url(s["url"]) if s.get("hls") else ""] for s in radio_globe()])


def radio_click(uuid):
    """Tell the directory a station was played (it uses this to rank stations)."""
    try:
        _rb(f"/json/url/{urllib.parse.quote(uuid)}", {})
    except Exception:
        pass


# ---------------- TV ----------------
def _tv_build():
    def j(name):
        return json.loads(_get(IPTV + name, timeout=60))
    channels, streams, logos, block, countries, cats = j("channels.json"), j("streams.json"), j("logos.json"), j("blocklist.json"), j("countries.json"), j("categories.json")
    blocked = {b.get("channel") for b in block}
    ch = {c["id"]: c for c in channels if not c.get("is_nsfw") and not c.get("closed") and c["id"] not in blocked}
    logo = {}
    for lg in logos:
        c = lg.get("channel")
        if c in ch and (c not in logo or (not lg.get("feed") and lg.get("in_use"))):
            logo[c] = lg.get("url")
    out = {}
    for s in streams:
        url = s.get("url") or ""
        if not url.startswith(("http://", "https://")) or ".mpd" in url.split("?")[0].lower():
            continue  # browsers can't play DASH (.mpd) without extra code
        cid = s.get("channel")
        if cid and cid not in ch:
            continue
        key = cid or "x:" + (s.get("title") or url)
        if key not in out:
            c = ch.get(cid) or {}
            cc = (c.get("country") or "").upper()
            out[key] = {"id": key, "name": c.get("name") or s.get("title") or "Unnamed", "cc": "GB" if cc == "UK" else cc,
                        "cats": c.get("categories") or [], "logo": logo.get(cid, ""), "web": c.get("website") or "", "streams": []}
        st = out[key]["streams"]
        if len(st) < 4:
            st.append({"u": url, "q": s.get("quality") or "", "lab": s.get("labels") or [], "ref": s.get("referrer") or "", "ua": s.get("user_agent") or ""})
    for v in out.values():  # streams that work everywhere first
        v["streams"].sort(key=lambda x: ("Geo-blocked" in x["lab"], "Not 24/7" in x["lab"]))
    cn = {("GB" if c["code"] == "UK" else c["code"]): {"name": c["name"], "flag": c.get("flag", "")} for c in countries}
    return {"at": time.time(), "channels": sorted(out.values(), key=lambda v: v["name"].lower()), "countries": cn,
            "categories": sorted({c["id"]: c["name"] for c in cats}.items())}


def tv_data():
    path = _data("tv-cache.json")

    def run():
        try:
            if os.path.exists(path) and time.time() - os.path.getmtime(path) < 24 * 3600:
                with open(path, encoding="utf-8") as f:
                    return json.load(f)
            d = _tv_build()
            with open(path, "w", encoding="utf-8") as f:
                json.dump(d, f)
            return d
        except Exception:
            if os.path.exists(path):
                with open(path, encoding="utf-8") as f:
                    return json.load(f)
            raise
    with _lock:
        return _cached("tv", 6 * 3600, run)


def _tv_out(c):
    return {**c, "streams": [{"q": s["q"], "lab": s["lab"], "play": proxy_url(s["u"], s["ref"], s["ua"]), "src": s["u"]} for s in c["streams"]]}


def tv_search(q="", cc="", cat="", limit=200):
    d = tv_data()
    q, cc, cat = (q or "").strip().lower(), (cc or "").upper(), (cat or "").lower()
    limit = max(1, min(int(limit or 200), 1000))
    hits = [c for c in d["channels"] if (not cc or c["cc"] == cc) and (not cat or cat in c["cats"]) and (not q or q in c["name"].lower())]
    if q:
        hits.sort(key=lambda c: (not c["name"].lower().startswith(q), not c["logo"], c["name"].lower()))
    else:
        hits.sort(key=lambda c: (not c["logo"], "Geo-blocked" in c["streams"][0]["lab"], c["name"].lower()))
    return {"total": len(hits), "channels": [_tv_out(c) for c in hits[:limit]]}


def tv_countries():
    d = tv_data()
    n = {}
    for c in d["channels"]:
        if c["cc"]:
            n[c["cc"]] = n.get(c["cc"], 0) + 1
    return {"counts": n, "countries": d["countries"], "categories": d["categories"], "total": len(d["channels"])}


# ---------------- stream relay ----------------
# Many TV streams don't allow other websites to play them, or need a referrer. KHA INFOTECH PORTAL
# relays them through this computer. Only addresses this server handed out (signed) are
# relayed, and never addresses on your own network.
def _sig(u, ref="", ua=""):
    return hmac.new(SECRET, f"{u}\n{ref}\n{ua}".encode(), hashlib.sha256).hexdigest()[:20]


def proxy_url(u, ref="", ua=""):
    qs = {"u": u, "s": _sig(u, ref, ua)}
    if ref:
        qs["r"] = ref
    if ua:
        qs["a"] = ua
    return "/api/relay?" + urllib.parse.urlencode(qs)


def _public_host(host):
    try:
        for fam, *_rest, addr in socket.getaddrinfo(host, None):
            ip = ipaddress.ip_address(addr[0])
            if ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_reserved or ip.is_multicast or ip.is_unspecified:
                return False
        return True
    except socket.gaierror:
        # no local DNS answer: only possible to fetch at all through a proxy, which resolves it
        return bool(urllib.request.getproxies().get("https"))
    except ValueError:
        return False


def _rewrite(text, base, ref, ua):
    def fix(uri):
        return proxy_url(urllib.parse.urljoin(base, uri.strip()), ref, ua)
    out = []
    for line in text.splitlines():
        s = line.strip()
        if not s:
            out.append(line)
        elif s.startswith("#"):
            if 'URI="' in s:
                head, _, rest = line.partition('URI="')
                uri, _, tail = rest.partition('"')
                line = f'{head}URI="{fix(uri)}"{tail}'
            out.append(line)
        else:
            out.append(fix(s))
    return "\n".join(out) + "\n"


class _IcyResponse(http.client.HTTPResponse):
    """Older internet radio servers answer "ICY 200 OK" instead of "HTTP/1.0 200 OK"; read those as HTTP/1.0."""
    def _read_status(self):
        try:
            head = self.fp.peek(4)[:4]
        except Exception:
            head = b""
        if head == b"ICY ":
            line = str(self.fp.readline(65537), "iso-8859-1").split(None, 2)
            try:
                return "HTTP/1.0", int(line[1]), (line[2].strip() if len(line) > 2 else "")
            except (IndexError, ValueError):
                raise http.client.BadStatusLine(" ".join(line))
        return super()._read_status()


http.client.HTTPConnection.response_class = _IcyResponse
http.client.HTTPSConnection.response_class = _IcyResponse


def relay(handler, qs):
    """Serve /api/relay for the HTTP handler. Returns nothing; writes the response."""
    u, s, ref, ua = qs.get("u", [""])[0], qs.get("s", [""])[0], qs.get("r", [""])[0], qs.get("a", [""])[0]
    p = urllib.parse.urlparse(u)
    if p.scheme not in ("http", "https") or not hmac.compare_digest(s, _sig(u, ref, ua)):
        handler.send_error(403, "Not a link KHA INFOTECH PORTAL handed out")
        return
    if not _public_host(p.hostname or ""):
        handler.send_error(403, "Won't relay addresses on your own network")
        return
    hdr = {"User-Agent": ua or BROWSER_UA, "Accept": "*/*"}
    if ref:
        hdr["Referer"] = ref
        hdr["Origin"] = "{0.scheme}://{0.netloc}".format(urllib.parse.urlparse(ref))
    rng = handler.headers.get("Range")
    if rng:
        hdr["Range"] = rng
    try:
        r = urllib.request.urlopen(urllib.request.Request(u, headers=hdr), timeout=20)
    except urllib.error.HTTPError as e:
        handler.send_error(e.code if 400 <= e.code < 600 else 502, f"The channel answered {e.code}")
        return
    except Exception as e:
        handler.send_error(502, f"Couldn't reach the channel: {e.__class__.__name__}")
        return
    with r:
        ctype = r.headers.get("Content-Type", "")
        final = r.geturl()
        if not _public_host(urllib.parse.urlparse(final).hostname or ""):
            handler.send_error(403, "Won't relay addresses on your own network")
            return
        looks_list = "mpegurl" in ctype.lower() or final.split("?")[0].lower().endswith(".m3u8")
        if looks_list or not ctype or ctype.startswith("text/"):
            first = r.read(2 * 1024 * 1024 + 1)
            if first.lstrip().startswith(b"#EXTM3U"):
                body = _rewrite(first.decode("utf-8", "replace"), final, ref, ua).encode()
                handler.send_response(200)
                handler.send_header("Content-Type", "application/vnd.apple.mpegurl")
                handler.send_header("Cache-Control", "no-store")
                handler.send_header("Content-Length", str(len(body)))
                handler.end_headers()
                handler.wfile.write(body)
                return
            handler.send_response(r.status)
            handler.send_header("Content-Type", ctype or "application/octet-stream")
            handler.send_header("Content-Length", str(len(first)))
            handler.end_headers()
            handler.wfile.write(first)
            return
        handler.send_response(r.status)
        for h in ("Content-Type", "Content-Length", "Content-Range", "Accept-Ranges"):
            if r.headers.get(h):
                handler.send_header(h, r.headers[h])
        handler.send_header("Cache-Control", "no-store")
        handler.end_headers()
        try:
            while True:
                chunk = r.read1(64 * 1024) if hasattr(r, "read1") else r.read(64 * 1024)   # pass live audio on as it arrives
                if not chunk:
                    break
                handler.wfile.write(chunk)
        except (BrokenPipeError, ConnectionResetError):
            pass


# ---------------- demo ----------------
def demo_radio():
    import random
    rnd = random.Random(7)
    places = [("Lagos", "NG", 6.5, 3.4), ("Tokyo", "JP", 35.7, 139.7), ("Berlin", "DE", 52.5, 13.4), ("Lima", "PE", -12.0, -77.0), ("Sydney", "AU", -33.9, 151.2),
              ("Reykjavik", "IS", 64.1, -21.9), ("Nairobi", "KE", -1.3, 36.8), ("Mexico City", "MX", 19.4, -99.1), ("Mumbai", "IN", 19.1, 72.9), ("New Orleans", "US", 30.0, -90.1)]
    genres = ["jazz", "news", "pop", "reggae", "lofi", "classical", "talk", "dance"]
    out = []
    for i in range(120):
        city, cc, lat, lon = places[i % len(places)]
        g = genres[rnd.randrange(len(genres))]
        out.append({"id": f"demo-{i}", "name": f"[DEMO] {city} {g.title()} {i}", "url": "", "home": "", "logo": "", "tags": [g], "cc": cc, "country": cc,
                    "state": city, "lang": "", "codec": "MP3", "br": 128, "hls": False, "lat": lat + rnd.uniform(-2, 2), "lon": lon + rnd.uniform(-2, 2), "votes": rnd.randrange(5000)})
    return out


# ---------------- NETWORKS: Stremio-style add-ons ----------------
# Add-ons are small web services that speak an open JSON protocol (manifest, catalog,
# meta, stream). KHA INFOTECH PORTAL fetches them through this computer so any add-on works,
# whatever its CORS settings. Torrent (P2P) streams are not played.
ADDON_MAX = 6 * 1024 * 1024


def addon_url(u):
    u = (u or "").strip()
    if u.startswith("stremio://"):
        u = "https://" + u[len("stremio://"):]
    return u


def addon_get(u):
    u = addon_url(u)
    p = urllib.parse.urlparse(u)
    if p.scheme not in ("http", "https") or not p.path.endswith(".json"):
        raise ValueError("Add-on addresses end in .json, like https://example.com/manifest.json")
    if not _public_host(p.hostname or ""):
        raise ValueError("That add-on is on your own network, which KHA INFOTECH PORTAL won't reach from here")

    def run():
        req = urllib.request.Request(u, headers={"User-Agent": BROWSER_UA, "Accept": "application/json"})
        with urllib.request.urlopen(req, timeout=25) as r:
            body = r.read(ADDON_MAX + 1)
        if len(body) > ADDON_MAX:
            raise ValueError("The add-on sent too much data")
        d = json.loads(body)
        if "/stream/" in p.path and isinstance(d, dict):
            for s in d.get("streams") or []:
                if isinstance(s, dict) and isinstance(s.get("url"), str) and s["url"].startswith(("http://", "https://")):
                    hdr = ((s.get("behaviorHints") or {}).get("proxyHeaders") or {}).get("request") or {}
                    s["play"] = proxy_url(s["url"], hdr.get("Referer") or hdr.get("referer") or "", hdr.get("User-Agent") or hdr.get("user-agent") or "")
        return d
    ttl = 120 if "/stream/" in p.path else 900
    return _cached(("addon", u), ttl, run)


# ---------------- Stremio Service (optional torrent engine) ----------------
# The browser talks to Stremio Service through KHA INFOTECH PORTAL's own server, so browser
# security rules about other local ports can't get in the way.
STREMIO = os.environ.get("STREMIO_SERVER", "http://127.0.0.1:11470").rstrip("/")
_direct = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def stremio_status():
    try:
        with _direct.open(STREMIO + "/settings", timeout=4) as r:
            return True, f"Stremio Service is running at {STREMIO}"
    except urllib.error.HTTPError as e:
        return True, f"Stremio Service answered {e.code} at {STREMIO}"
    except Exception as e:
        return False, f"Nothing answering at {STREMIO} ({e.__class__.__name__})"


def stremio_proxy(handler, method, sub, query, body=None):
    url = f"{STREMIO}/{sub}" + (f"?{query}" if query else "")
    hdr = {"User-Agent": "KHA INFOTECH PORTAL"}
    for h in ("Range", "Content-Type", "Accept"):
        if handler.headers.get(h):
            hdr[h] = handler.headers[h]
    try:
        r = _direct.open(urllib.request.Request(url, data=body, headers=hdr, method=method), timeout=120)
    except urllib.error.HTTPError as e:
        data = e.read()[:4096]
        handler.send_response(e.code)
        handler.send_header("Content-Type", e.headers.get("Content-Type", "text/plain"))
        handler.send_header("Content-Length", str(len(data)))
        handler.end_headers()
        handler.wfile.write(data)
        return
    except Exception as e:
        msg = json.dumps({"error": f"Stremio Service isn't answering at {STREMIO}. Start it (free from stremio.com), then try again.", "detail": e.__class__.__name__}).encode()
        handler.send_response(502)
        handler.send_header("Content-Type", "application/json")
        handler.send_header("Content-Length", str(len(msg)))
        handler.end_headers()
        handler.wfile.write(msg)
        return
    with r:
        handler.send_response(r.status)
        for h in ("Content-Type", "Content-Length", "Content-Range", "Accept-Ranges"):
            if r.headers.get(h):
                handler.send_header(h, r.headers[h])
        handler.send_header("Cache-Control", "no-store")
        handler.end_headers()
        try:
            while True:
                chunk = r.read(256 * 1024)
                if not chunk:
                    break
                handler.wfile.write(chunk)
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
            pass
