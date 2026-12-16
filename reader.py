"""Fetch a web page for the Hive browser and turn it into safe, plain data.

The page's own scripts never run: the browser panel only gets text, links,
images and media embeds, which it renders itself. Requests to your own
machine or local network are refused, so a page can't make KHA INFOTECH PORTAL poke
at your router or other local services.
"""
import ipaddress
import re
import socket
import time
import urllib.error
import urllib.parse
import urllib.request
from html.parser import HTMLParser

try:
    import shield
except Exception:
    shield = None

MAX_BYTES = 3 * 1024 * 1024
UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0 Safari/537.36 KHA-Infotech-Portal/1.0"
_cache = {}


class Blocked(Exception):
    pass


def check_host(url):
    u = urllib.parse.urlsplit(url)
    if u.scheme not in ("http", "https") or not u.hostname:
        raise Blocked("Only http and https links can be opened.")
    host = u.hostname.lower()
    if host == "localhost" or host.endswith(".local") or host.endswith(".internal"):
        raise Blocked("Pages on your own computer or network can't be opened here.")
    try:
        infos = socket.getaddrinfo(host, u.port or (443 if u.scheme == "https" else 80), proto=socket.IPPROTO_TCP)
    except socket.gaierror:
        raise Blocked(f"Couldn't find the site {host}.")
    for info in infos:
        ip = ipaddress.ip_address(info[4][0].split("%")[0])
        if ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_reserved or ip.is_multicast or ip.is_unspecified:
            raise Blocked("Pages on your own computer or network can't be opened here.")


class _SafeRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        check_host(newurl)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


_opener = urllib.request.build_opener(_SafeRedirect)

SKIP = {"script", "style", "noscript", "template", "svg", "head", "select", "button", "form", "iframe", "canvas"}
NOTEXT = {"nav", "footer", "aside", "header"}
BLOCK = {"p", "h1", "h2", "h3", "h4", "li", "blockquote", "pre", "dt", "dd", "figcaption", "td", "th", "div", "section", "article", "summary"}
VOID = {"br", "img", "meta", "link", "input", "hr", "source", "area", "base", "col", "embed", "param", "track", "wbr"}


class _Page(HTMLParser):
    def __init__(self, base):
        super().__init__(convert_charrefs=True)
        self.base = base
        self.title, self.meta, self.icon = "", {}, None
        self.blocks, self.links, self.images, self.frames = [], [], [], []
        self.blocked, self.feeds = [], []
        self._skip = 0
        self._notext = 0
        self._in_title = False
        self._cur = None          # current block: {"tag":, "segs": []}
        self._href = None
        self._link_text = []
        self._seen_links = set()

    def _abs(self, u):
        if not u:
            return None
        u = u.strip()
        if u.startswith(("javascript:", "mailto:", "tel:", "data:", "#")):
            return None
        try:
            a = urllib.parse.urljoin(self.base, u)
        except ValueError:
            return None
        a = a.split("#")[0]
        return a if a.startswith(("http://", "https://")) else None

    def _flush(self):
        c = self._cur
        if c:
            segs = [s for s in c["segs"] if s["t"].strip()]
            text = "".join(s["t"] for s in segs).strip()
            if len(text) >= (2 if c["tag"] in ("h1", "h2", "h3", "h4", "li") else 25) and len(self.blocks) < 400:
                self.blocks.append({"tag": c["tag"], "segs": segs})
        self._cur = None

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        if tag == "base" and a.get("href"):
            self.base = urllib.parse.urljoin(self.base, a["href"])
        if tag == "meta":
            k = (a.get("property") or a.get("name") or "").lower()
            if k and a.get("content") and k not in self.meta:
                self.meta[k] = a["content"][:600]
            return
        if tag == "link":
            rel = (a.get("rel") or "").lower()
            if "alternate" in rel and (a.get("type") or "").lower() in ("application/rss+xml", "application/atom+xml") and len(self.feeds) < 5:
                fu = self._abs(a.get("href"))
                if fu:
                    self.feeds.append({"url": fu, "title": (a.get("title") or "")[:120]})
            if "icon" in rel and not self.icon:
                self.icon = self._abs(a.get("href"))
            return
        if tag == "title":
            self._in_title = True
        if shield and tag in ("script", "img", "iframe", "embed", "link"):
            src = self._abs(a.get("src") or a.get("data-src") or (a.get("href") if tag == "link" else None))
            if src and shield.is_blocked(src):
                self.blocked.append(urllib.parse.urlsplit(src).hostname)
                return
        if tag in ("iframe", "embed") and len(self.frames) < 20:
            s = self._abs(a.get("src") or a.get("data-src"))
            if s:
                self.frames.append(s)
        if tag in SKIP:
            if tag not in VOID:
                self._skip += 1
            return
        if self._skip:
            return
        if tag in NOTEXT:
            self._notext += 1
        if tag == "img" and len(self.images) < 40:
            s = self._abs(a.get("src") or a.get("data-src") or (a.get("srcset") or "").split(" ")[0])
            if s and not s.endswith(".svg"):
                w = a.get("width") or ""
                if not (w.isdigit() and int(w) < 80):
                    self.images.append({"src": s, "alt": (a.get("alt") or "")[:200]})
        if tag == "br" and self._cur:
            self._cur["segs"].append({"t": " "})
        if tag in BLOCK and not self._notext:
            if tag in ("div", "section", "article", "td", "th") and self._cur and self._cur["tag"] not in ("div", "section", "article", "td", "th"):
                pass
            else:
                self._flush()
                self._cur = {"tag": tag if tag not in ("div", "section", "article", "td", "th", "summary") else "p", "segs": []}
        if tag == "a":
            self._href = self._abs(a.get("href"))
            self._link_text = []

    def handle_endtag(self, tag):
        if tag == "title":
            self._in_title = False
        if tag in SKIP:
            if self._skip:
                self._skip -= 1
            return
        if self._skip:
            return
        if tag in NOTEXT and self._notext:
            self._notext -= 1
        if tag == "a":
            if self._href:
                text = " ".join("".join(self._link_text).split())[:160]
                if self._href not in self._seen_links and len(self.links) < 400:
                    self._seen_links.add(self._href)
                    self.links.append({"url": self._href, "text": text})
            self._href = None
        if tag in BLOCK and self._cur and (tag == self._cur["tag"] or tag in ("p", "li", "h1", "h2", "h3", "h4", "div", "section", "article", "td", "th", "blockquote", "pre", "dd", "dt", "figcaption", "summary")):
            self._flush()

    def handle_data(self, data):
        if self._in_title:
            self.title += data
            return
        if self._skip:
            return
        if self._href is not None:
            self._link_text.append(data)
        if self._notext:
            return
        if self._cur is None:
            if not data.strip():
                return
            self._cur = {"tag": "p", "segs": []}
        t = re.sub(r"\s+", " ", data)
        seg = {"t": t}
        if self._href:
            seg["h"] = self._href
        segs = self._cur["segs"]
        if segs and segs[-1].get("h") == seg.get("h"):
            segs[-1]["t"] += t
        else:
            segs.append(seg)

    def close(self):
        super().close()
        self._flush()


def _unwrap(url):
    """Turn search-engine redirect links into the real destination."""
    u = urllib.parse.urlsplit(url)
    if u.hostname and u.hostname.endswith("duckduckgo.com") and u.path.startswith("/l/"):
        q = urllib.parse.parse_qs(u.query).get("uddg")
        if q:
            return q[0]
    return url


def search_url(q):
    return "https://html.duckduckgo.com/html/?" + urllib.parse.urlencode({"q": q})


def read(url):
    url = url.strip()
    if not re.match(r"^https?://", url, re.I):
        url = "https://" + url
    hit = _cache.get(url)
    if hit and time.time() - hit[0] < 600:
        return hit[1]
    check_host(url)
    req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept": "text/html,application/xhtml+xml,*/*;q=0.8",
                                               "Accept-Language": "en-AU,en;q=0.9"})
    try:
        with _opener.open(req, timeout=20) as r:
            final = r.geturl()
            ctype = r.headers.get("Content-Type", "")
            xfo = (r.headers.get("X-Frame-Options") or "").lower()
            csp = (r.headers.get("Content-Security-Policy") or "").lower()
            body = r.read(MAX_BYTES + 1)
    except urllib.error.HTTPError as e:
        raise Blocked(f"The site answered {e.code} {e.reason}. Some sites refuse apps like this one; try Live page or open it in a new tab.")
    except urllib.error.URLError as e:
        raise Blocked(f"Couldn't reach the site ({e.reason}).")
    frameable = not xfo and "frame-ancestors" not in csp
    out = {"url": final, "requested": url, "frameable": frameable, "content_type": ctype.split(";")[0].strip()}
    if not ctype.startswith(("text/html", "application/xhtml")):
        kind = "image" if ctype.startswith("image/") else "video" if ctype.startswith("video/") else "file"
        out.update({"kind": kind, "title": urllib.parse.unquote(final.rstrip("/").split("/")[-1]) or final})
        _cache[url] = (time.time(), out)
        return out
    m = re.search(r"charset=([\w-]+)", ctype)
    enc = m.group(1) if m else None
    if not enc:
        m = re.search(rb"<meta[^>]+charset=[\"']?([\w-]+)", body[:4096], re.I)
        enc = m.group(1).decode("ascii", "ignore") if m else "utf-8"
    try:
        html = body[:MAX_BYTES].decode(enc, "replace")
    except LookupError:
        html = body[:MAX_BYTES].decode("utf-8", "replace")
    p = _Page(final)
    try:
        p.feed(html)
        p.close()
    except Exception:
        pass
    meta = p.meta
    for lk in p.links:
        lk["url"] = _unwrap(lk["url"])
    for b in p.blocks:
        for s in b["segs"]:
            if s.get("h"):
                s["h"] = _unwrap(s["h"])
    og_img = meta.get("og:image") or meta.get("twitter:image")
    out.update({
        "kind": "page",
        "title": (meta.get("og:title") or " ".join(p.title.split()) or final)[:300],
        "site": meta.get("og:site_name") or urllib.parse.urlsplit(final).hostname,
        "description": (meta.get("og:description") or meta.get("description") or "")[:600],
        "image": urllib.parse.urljoin(final, og_img) if og_img else None,
        "video": meta.get("og:video:secure_url") or meta.get("og:video:url") or meta.get("og:video"),
        "icon": p.icon or urllib.parse.urljoin(final, "/favicon.ico"),
        "blocks": p.blocks,
        "links": [l for l in p.links if not (shield and shield.is_blocked(l["url"]))],
        "images": p.images,
        "frames": p.frames,
        "feeds": p.feeds,
        "blocked": len(p.blocked),
        "truncated": len(body) > MAX_BYTES,
    })
    if shield and p.blocked:
        shield.record([h for h in p.blocked if h], "reader")
    _cache[url] = (time.time(), out)
    if len(_cache) > 200:
        for k in sorted(_cache, key=lambda k: _cache[k][0])[:50]:
            _cache.pop(k, None)
    return out


STOP = set("""a about above after again against all am an and any are as at be because been before being below between both but by can
could did do does doing down during each few for from further had has have having he her here hers herself him himself his how i if in into
is it its itself just like me more most my myself no nor not now of off on once only or other our ours ourselves out over own same she
should so some such than that the their theirs them themselves then there these they this those through to too under until up very was we
were what when where which while who whom why will with would you your yours yourself yourselves also said says one two new may might
must much many make made get got really still even well back way us them it's i'm don't can't""".split())


def summarise(text, n=5):
    """A short summary made on this computer: picks the sentences that carry the page's most used words.
    Nothing is sent anywhere."""
    text = (text or "")[:200_000]
    sents = []
    for line in text.splitlines():   # one paragraph per line; headings, menus and bylines don't end like sentences
        line = re.sub(r"\s+", " ", line).strip()
        for x in re.split(r"(?<=[.!?])\s+(?=[A-Z0-9\"'“‘(])", line):
            x = x.strip()
            if 40 <= len(x) <= 600 and len(x.split()) >= 8 and re.search(r"[.!?][\"'”’)]?$", x):
                sents.append(x)
    text = re.sub(r"\s+", " ", text)
    if len(sents) <= n:
        return {"points": sents, "words": len(text.split()), "minutes": max(1, round(len(text.split()) / 230))}
    words = lambda x: [w for w in re.findall(r"[a-z][a-z'\-]{2,}", x.lower()) if w not in STOP]
    freq = {}
    for w in words(text):
        freq[w] = freq.get(w, 0) + 1
    top = max(freq.values()) if freq else 1
    scored = []
    for i, x in enumerate(sents):
        ws = words(x)
        if not ws:
            continue
        sc = sum(freq[w] / top for w in ws) / (len(ws) ** 0.6)
        sc *= 1.25 if i < 3 else 1.0          # opening sentences usually set the scene
        scored.append((sc, i))
    keep = sorted(i for _, i in sorted(scored, reverse=True)[:n])
    return {"points": [sents[i] for i in keep], "words": len(text.split()), "minutes": max(1, round(len(text.split()) / 230))}
