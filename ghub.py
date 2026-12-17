"""GitHub for KHA INFOTECH PORTAL: trending and most-starred repositories, with a short rundown of each.

Uses GitHub's official public REST API (api.github.com), no account or key. GitHub has no official
"trending" list, so Trending here means the new repositories that gathered the most stars over the
chosen period (created in that time, sorted by stars). Answers are cached: GitHub allows about ten
searches a minute without a key.
"""
import base64
import datetime
import json
import re
import threading
import time
import urllib.parse
import urllib.request

UA = "KHA-Infotech-Portal"
_cache = {}
_lock = threading.Lock()
LANGS = ["", "python", "javascript", "typescript", "rust", "go", "c++", "c", "java", "kotlin", "swift", "c#", "php", "ruby", "shell", "zig", "lua", "html"]


def _get(url, accept="application/vnd.github+json"):
    req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept": accept, "X-GitHub-Api-Version": "2022-11-28"})
    try:
        with urllib.request.urlopen(req, timeout=15) as r:
            return r.read(2_000_000)
    except urllib.error.HTTPError as e:
        if e.code in (403, 429):
            raise ValueError("GitHub asked the portal to slow down. Try again in a minute.")
        raise


def _cached(key, ttl, fn):
    with _lock:
        hit = _cache.get(key)
        if hit and time.time() - hit[0] < ttl:
            return hit[1]
    try:
        val = fn()
    except Exception:
        if hit:      # keep showing the last good answer when GitHub is busy
            return hit[1]
        raise
    with _lock:
        _cache[key] = (time.time(), val)
    return val


def _row(r):
    return {"name": r.get("full_name", ""), "url": r.get("html_url", ""), "about": (r.get("description") or "")[:400], "stars": r.get("stargazers_count", 0),
            "forks": r.get("forks_count", 0), "lang": r.get("language") or "", "topics": (r.get("topics") or [])[:8], "owner": (r.get("owner") or {}).get("login", ""),
            "avatar": (r.get("owner") or {}).get("avatar_url", ""), "created": (r.get("created_at") or "")[:10], "pushed": (r.get("pushed_at") or "")[:10],
            "license": ((r.get("license") or {}).get("spdx_id") or "").replace("NOASSERTION", ""), "homepage": r.get("homepage") or ""}


def repos(kind="trending", period="week", lang=""):
    lang = lang if lang in LANGS else ""
    days = {"day": 1, "week": 7, "month": 30, "year": 365}.get(period, 7)

    def build():
        q = []
        if kind == "popular":
            q.append("stars:>20000")
        else:
            since = (datetime.date.today() - datetime.timedelta(days=days)).isoformat()
            q.append(f"created:>{since}")
            q.append("stars:>5" if days <= 1 else "stars:>20")
        if lang:
            q.append(f"language:{json.dumps(lang) if ' ' in lang else lang}")
        u = "https://api.github.com/search/repositories?" + urllib.parse.urlencode({"q": " ".join(q), "sort": "stars", "order": "desc", "per_page": 50})
        d = json.loads(_get(u))
        return {"items": [_row(r) for r in d.get("items", []) if not r.get("archived")], "total": d.get("total_count", 0), "at": int(time.time())}
    return _cached(("r", kind, days, lang), 1800, build)


def search(q, lang=""):
    q = (q or "").strip()[:120]
    if not q:
        return {"items": []}
    lang = lang if lang in LANGS else ""

    def build():
        qq = q + (f" language:{lang}" if lang else "")
        u = "https://api.github.com/search/repositories?" + urllib.parse.urlencode({"q": qq, "sort": "stars", "order": "desc", "per_page": 40})
        return {"items": [_row(r) for r in json.loads(_get(u)).get("items", [])]}
    return _cached(("s", q.lower(), lang), 1800, build)


def _clean_md(md):
    md = re.sub(r"```.*?```", " ", md, flags=re.S)
    md = re.sub(r"<!--.*?-->", " ", md, flags=re.S)
    md = re.sub(r"<[^>]+>", " ", md)
    md = re.sub(r"!\[[^\]]*\]\([^)]*\)", " ", md)            # images and badges
    md = re.sub(r"\[([^\]]*)\]\([^)]*\)", r"\1", md)         # links: keep the words
    md = re.sub(r"^\s{0,3}(#+|[-*+]|\d+\.)\s*", "", md, flags=re.M)
    md = re.sub(r"[*_`>|]", "", md)
    return md


def rundown(name):
    """A short plain-words rundown of a repository, made from its README on this computer."""
    if not re.fullmatch(r"[\w.-]{1,100}/[\w.-]{1,100}", name or ""):
        raise ValueError("Unknown repository")

    def build():
        raw = None
        for fn in ("README.md", "readme.md", "README.markdown", "README.rst", "README.txt", "README", "Readme.md"):
            try:   # raw.githubusercontent.com serves files directly and doesn't count against the API limit
                raw = _get(f"https://raw.githubusercontent.com/{name}/HEAD/{fn}", accept="text/plain").decode("utf-8", "replace")
                break
            except urllib.error.HTTPError as e:
                if e.code != 404:
                    raise
        if raw is None:
            return {"name": name, "points": [], "note": "This repository has no README."}
        text = _clean_md(raw)
        paras = [re.sub(r"\s+", " ", p).strip() for p in re.split(r"\n\s*\n", text)]
        paras = [p for p in paras if len(p.split()) >= 8 and not re.search(r"(?i)^(license|installation|install|contributing|table of contents|build status)", p)]
        try:
            import reader
            s = reader.summarise("\n".join(paras[:40]), 4)
            pts = s["points"]
        except Exception:
            pts = []
        if not pts and paras:
            pts = [paras[0][:400]]
        return {"name": name, "points": [p[:400] for p in pts], "words": len(raw.split())}
    return _cached(("d", name), 6 * 3600, build)
