#!/usr/bin/env python3
"""Kick live stream dashboard - local server.

Uses Kick's official public API (https://api.kick.com/public/v1) with an
app access token (OAuth client credentials). Your client id and secret stay
on your computer: they are read from environment variables and never sent
anywhere except Kick's token endpoint.

    export KICK_CLIENT_ID=...      # from kick.com > Settings > Developer
    export KICK_CLIENT_SECRET=...
    python3 server.py              # then open http://localhost:8787

    python3 server.py --demo       # sample data, no credentials needed

Standard library only (Python 3.8+).
"""
try:
    import certs  # noqa: F401  (HTTPS certificates on Macs; must come before anything that connects)
except Exception:
    pass
import argparse
from html import escape as html_escape
import json
import math
import os
import random
import re
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer

from locations import infer_location, language_name
import hashlib
try:
    import kickchat
except ImportError:          # an older copy of the folder without kickchat.py
    kickchat = None
try:
    import ytfeed
except ImportError:
    ytfeed = None
try:
    import media
except ImportError:
    media = None
try:
    import torrent
except Exception:
    torrent = None
try:
    import p2pchat
except Exception:
    p2pchat = None
try:
    import binge
except Exception:
    binge = None
try:
    import ask
except Exception:
    ask = None
try:
    import weather
except Exception:
    weather = None
try:
    import news
except Exception:
    news = None
try:
    import credits
except Exception:
    credits = None
try:
    import listen
except Exception:
    listen = None
try:
    import shield
except Exception:
    shield = None
try:
    import ghub
except Exception:
    ghub = None
try:
    import cast
except Exception:
    cast = None
try:
    import updater
except Exception:
    updater = None
FLAGS = {}  # which feeds and features are switched on, for the privacy panel
CHAT = None  # the peer-to-peer chat node, made in main()
import reader
from trends import Trends
from auth import Accounts, PROVIDERS
from providers import (TwitchClient, YouTubeClient, TrovoClient, VaughnClient, TikTokClient,
                       tiktok_record, twitch_record, twitch_search, youtube_find, _record)

API_BASE = "https://api.kick.com/public/v1"
TIKTOK_PER_CALL = int(os.environ.get("TIKTOK_PER_CALL", "8"))
TOKEN_URL = "https://id.kick.com/oauth/token"
from paths import APP_DIR, DATA_DIR, FROZEN, data as _data
from version import __version__, GITHUB_REPO
HERE = APP_DIR
STATIC = os.path.join(APP_DIR, "static")

# Languages to sweep. /livestreams returns at most 100 per call, so one call
# per language widens coverage well beyond the global top 100.
SWEEP_LANGUAGES = [
    "en", "es", "pt", "tr", "ar", "fr", "de", "it", "ru", "pl", "nl", "ro",
    "el", "uk", "cs", "hu", "sv", "no", "da", "fi", "ja", "ko", "zh", "vi",
    "th", "id", "tl", "hi", "he", "bg", "sr", "hr", "fa", "ms",
]

CACHE_SECONDS = 60


class KickClient:
    def __init__(self, client_id, client_secret):
        self.client_id = client_id
        self.client_secret = client_secret
        self._token = None
        self._token_exp = 0
        self._lock = threading.Lock()

    def token(self):
        with self._lock:
            if self._token and time.time() < self._token_exp - 60:
                return self._token
            body = urllib.parse.urlencode({
                "grant_type": "client_credentials",
                "client_id": self.client_id,
                "client_secret": self.client_secret,
            }).encode()
            req = urllib.request.Request(
                TOKEN_URL, data=body, method="POST",
                headers={"Content-Type": "application/x-www-form-urlencoded",
                         "User-Agent": "kick-location-dashboard/1.0"})
            with urllib.request.urlopen(req, timeout=20) as r:
                data = json.load(r)
            self._token = data["access_token"]
            self._token_exp = time.time() + int(data.get("expires_in", 3600))
            return self._token

    def get(self, path, params=None, retries=3):
        url = API_BASE + path
        if params:
            url += "?" + urllib.parse.urlencode(params, doseq=True)
        for attempt in range(retries):
            self._pace()
            req = urllib.request.Request(url, headers={
                "Authorization": "Bearer " + self.token(),
                "Accept": "application/json",
                "User-Agent": "kick-location-dashboard/1.0"})
            try:
                with urllib.request.urlopen(req, timeout=20) as r:
                    return json.load(r)
            except urllib.error.HTTPError as e:
                if e.code == 429:
                    # Kick wants us to slow down: everyone waits, then this request tries again
                    try:
                        wait = float(e.headers.get("Retry-After") or 0)
                    except ValueError:
                        wait = 0
                    with KICK_PACE["lock"]:
                        KICK_PACE["until"] = max(KICK_PACE["until"], time.time() + min(60, max(wait, 5 * (attempt + 1))))
                        KICK_PACE["gap"] = min(2.0, KICK_PACE["gap"] * 1.5 + 0.1)
                    if attempt < retries - 1:
                        continue
                if e.code == 401 and attempt < retries - 1:
                    self._token = None
                    continue
                raise
        return {}

    def _pace(self):
        """Space out calls to Kick so it doesn't answer 429 Too Many Requests."""
        while True:
            with KICK_PACE["lock"]:
                now = time.time()
                at = max(KICK_PACE["next"], KICK_PACE["until"])
                if now >= at:
                    KICK_PACE["next"] = now + KICK_PACE["gap"]
                    KICK_PACE["gap"] = max(KICK_PACE["min"], KICK_PACE["gap"] * 0.97)
                    return
            time.sleep(min(1.0, at - now))

    def livestreams(self, **params):
        params.setdefault("limit", 100)
        params.setdefault("sort", "viewer_count")
        return self.get("/livestreams", params).get("data") or []


CATEGORY_SWEEP = int(os.environ.get("KICK_CATEGORY_SWEEP", "30"))
_gap = float(os.environ.get("KICK_REQUEST_GAP", "0.35"))
KICK_PACE = {"lock": threading.Lock(), "next": 0.0, "until": 0.0, "gap": _gap, "min": _gap}
EXTRA_EVERY = int(os.environ.get("KICK_EXTRA_EVERY", "300"))  # seconds between the bigger category / newest passes
NEW_SWEEP = os.environ.get("KICK_NEW_SWEEP", "1") not in ("0", "false", "no")


def enrich(raw):
    cat = raw.get("category") or {}
    tags = raw.get("custom_tags") or []
    lang = (raw.get("language") or "").strip()
    loc = infer_location(raw.get("stream_title") or "", tags, lang)
    return {
        "id": raw.get("channel_id") or raw.get("broadcaster_user_id"),
        "slug": raw.get("slug") or "",
        "title": raw.get("stream_title") or "",
        "viewers": int(raw.get("viewer_count") or 0),
        "started_at": raw.get("started_at"),
        "language": loc["language"],
        "language_name": language_name(loc["language"]),
        "category": cat.get("name") or "Uncategorised",
        "category_id": cat.get("id"),
        "tags": tags,
        "mature": bool(raw.get("has_mature_content")),
        "thumbnail": raw.get("thumbnail"),
        "avatar": raw.get("profile_picture"),
        "country": loc["country"],
        "country_name": loc["country_name"],
        "region": loc["region"],
        "confidence": loc["confidence"],
        "location_source": loc["source"],
        "platform": "kick", "key": raw.get("slug") or "", "name": raw.get("slug") or "",
        "url": "https://kick.com/" + (raw.get("slug") or ""),
    }


class LiveData:
    def __init__(self, client, demo=False, twitch=None, youtube=None, trovo=None, vaughn=None):
        self.client = client
        self.demo = demo
        self.twitch, self.youtube = twitch, youtube
        self.trovo, self.vaughn = trovo, vaughn
        self.tiktok = None
        self._cache = None
        self._cache_at = 0
        self.trends = Trends()
        self._lock = threading.Lock()

    def snapshot(self, force=False):
        with self._lock:
            if self._cache and not force and time.time() - self._cache_at < CACHE_SECONDS:
                return self._cache
            streams, errors = (demo_streams(), []) if self.demo else self._sweep()
            hot = demo_trends(streams) if self.demo else self.trends.update(streams)
            self._cache = {
                "hot": hot,
                "fetched_at": datetime.now(timezone.utc).isoformat(),
                "demo": self.demo,
                "streams": streams,
                "errors": errors,
                "platforms": self.platforms(),
                "coverage_note": (
                    "Each platform returns at most 100 streams per request. KHA INFOTECH PORTAL "
                    "sweeps the top streams plus the top 100 for each of "
                    f"{len(SWEEP_LANGUAGES)} languages (YouTube: top 50 live, refreshed "
                    "every 20 minutes), so very small streams can be missing."),
            }
            self._cache_at = time.time()
            return self._cache

    def platforms(self):
        if self.demo:
            return ["kick", "twitch", "youtube", "trovo", "vaughn", "tiktok"]
        return [p for p, c in (("kick", self.client), ("twitch", self.twitch), ("youtube", self.youtube),
                               ("trovo", self.trovo), ("vaughn", self.vaughn), ("tiktok", self.tiktok)) if c]

    def _sweep(self):
        streams, errors = [], []
        if self.client:
            k, e = self._sweep_kick(); streams += k; errors += e
        if self.twitch:
            t, e = self.twitch.sweep(SWEEP_LANGUAGES); streams += t; errors += e
        if self.youtube:
            y, e = self.youtube.sweep(); streams += y; errors += e
        for extra in (self.trovo, self.vaughn):
            if extra:
                x, e = extra.sweep(); streams += x; errors += e
        if not streams and errors:
            raise RuntimeError("; ".join(errors[:3]))
        return sorted(streams, key=lambda s: -s["viewers"]), errors

    def _sweep_kick(self):
        jobs = [dict()] + [{"language": l} for l in SWEEP_LANGUAGES]
        seen, errors, slow = {}, [], []

        def run(p):
            try:
                return p, self.client.livestreams(**p)
            except Exception as e:  # keep going on partial failure
                return p, e

        def collect(jobs):
            with ThreadPoolExecutor(max_workers=2) as pool:
                for p, res in pool.map(run, jobs):
                    if isinstance(res, Exception):
                        if isinstance(res, urllib.error.HTTPError) and res.code == 429:
                            slow.append(p)
                        else:
                            errors.append(f"{p or 'global'}: {res}")
                        continue
                    for raw in res:
                        s = enrich(raw)
                        if s["id"] is not None:
                            seen[s["id"]] = s
        collect(jobs)
        # second pass: the top 100 of each of the busiest categories, which finds
        # many smaller streams the language sweep misses
        cats = {}
        for s in seen.values():
            if s.get("category_id"):
                cats[s["category_id"]] = cats.get(s["category_id"], 0) + s["viewers"]
        top = sorted(cats, key=cats.get, reverse=True)[:CATEGORY_SWEEP]
        # the bigger passes run every few minutes, not every refresh, to stay inside Kick's limits;
        # in between, streams they found are kept (with fresh numbers where the main pass has them)
        extra = getattr(self, "_kick_extra", {"at": 0, "streams": {}})
        if time.time() - extra["at"] < EXTRA_EVERY:
            for k, v in extra["streams"].items():
                seen.setdefault(k, v)
            if slow:
                errors.append(f"Kick asked KHA INFOTECH PORTAL to slow down, so {len(slow)} of its lists will catch up on the next refresh.")
            return list(seen.values()), errors
        main_ids = set(seen)
        collect([{"category_id": c} for c in top])
        # third pass: the 100 streams that started most recently, overall, per language
        # and per busy category. Kick's API has no paging, so this is how the long tail
        # of tiny (often 0-viewer) streams gets in.
        global NEW_SWEEP
        if NEW_SWEEP:
            before = len(errors)
            jobs = [{"sort": "started_at"}] + [{"sort": "started_at", "language": l} for l in SWEEP_LANGUAGES] + [{"sort": "started_at", "category_id": c} for c in top]
            collect(jobs)
            if len(errors) - before >= len(jobs) * 0.8:
                # Kick doesn't accept this sort here: stop asking, and say so once
                del errors[before:]
                errors.append("Kick didn't accept sort=started_at, so the newest-streams pass is off (set KICK_NEW_SWEEP=0 to hide this)")
                NEW_SWEEP = False
        self._kick_extra = {"at": time.time(), "streams": {k: v for k, v in seen.items() if k not in main_ids}}
        if slow:
            errors.append(f"Kick asked KHA INFOTECH PORTAL to slow down, so {len(slow)} of its lists will catch up in a few minutes.")
        return list(seen.values()), errors


def demo_trends(streams):
    """Made-up rising streams for demo mode."""
    rng = random.Random(int(time.time() // CACHE_SECONDS))
    small = [s for s in streams if s["viewers"] < 400]
    picks = rng.sample(small, min(12, len(small)))
    now = time.time()
    for s in streams:
        s["first_seen"] = now - rng.randint(4, 60) * 86400
        s["new"] = rng.random() < 0.06 and s["viewers"] < 300
        s["trend"] = {"base": None, "d5": None, "pct": None, "delta": None, "hot": False, "score": 0, "why": ""}
    hot = []
    for s in picks:
        base = max(3, int(s["viewers"] / rng.uniform(1.6, 5)))
        pct = round(100 * (s["viewers"] - base) / max(base, 5))
        s["trend"] = {"base": base, "d5": int((s["viewers"] - base) * 0.6), "pct": pct, "delta": s["viewers"] - base, "hot": True,
                      "score": round(pct / 100 * math.log1p(s["viewers"] - base), 3), "why": f"up {pct}% in the last half hour (demo)"}
        s["spark"] = [int(base + (s["viewers"] - base) * max(0, (i - 18) / 11) ** 1.5 + rng.randint(-2, 2)) for i in range(30)]
        hot.append(s)
    hot.sort(key=lambda s: -s["trend"]["score"])
    return [{"key": s["key"], "viewers": s["viewers"], **{k: s["trend"].get(k) for k in ("base", "pct", "delta", "why", "score", "v5", "d5")}} for s in hot]


def demo_streams():
    """Clearly fake sample streams so the page can be previewed without keys."""
    rng = random.Random(int(time.time() // CACHE_SECONDS))
    cats = ["Just Chatting", "Slots & Casino", "GTA V", "Counter-Strike 2",
            "Fortnite", "League of Legends", "IRL", "Valorant", "Minecraft",
            "Pools, Hot Tubs & Bikinis", "Call of Duty", "Music"]
    samples = [
        ("en", "Late night chill stream 🇺🇸", []),
        ("en", "UK grind | !discord", ["UK"]),
        ("en", "Aussie morning vibes 🇦🇺", ["Australia"]),
        ("en", "Sydney late night IRL walk 🇦🇺", ["IRL"]),
        ("en", "Melbourne coffee + chat | AEDT", []),
        ("en", "Brisbane GTA RP grind", ["Australia"]),
        ("en", "Perth arvo slots session", []),
        ("en", "Ranked till I drop", []),
        ("en", "Canada IRL walk", ["Canada"]),
        ("es", "ARGENTINA 🇦🇷 charlando con el chat", ["Argentina"]),
        ("es", "Desde México 🇲🇽 jugando", []),
        ("es", "Colombia en la casa", ["Colombia"]),
        ("es", "Directo desde España", ["España"]),
        ("es", "jugando con amigos", []),
        ("pt", "Brasil 🇧🇷 live diária", ["Brasil"]),
        ("pt", "jogando ranked", []),
        ("tr", "Türkiye sohbet yayını", ["Türkçe"]),
        ("tr", "rekabetçi maçlar", []),
        ("ar", "بث مباشر 🇸🇦", ["KSA"]),
        ("ar", "Morocco 🇲🇦 live", ["Maroc"]),
        ("fr", "Live depuis la France 🇫🇷", []),
        ("de", "Deutsch | entspannter Stream", ["Deutsch"]),
        ("ru", "стрим 🇷🇺", []),
        ("pl", "Polska gra dalej", ["Polska"]),
        ("tl", "Pinoy stream 🇵🇭", ["Philippines"]),
        ("ja", "日本から配信 🇯🇵", []),
        ("ko", "한국 방송", []),
        ("it", "Live dall'Italia", ["Italia"]),
        ("ro", "Stream din România", []),
    ]
    now = datetime.now(timezone.utc)
    out = []
    for i in range(260):
        lang, title, tags = rng.choice(samples)
        viewers = int(rng.paretovariate(1.1) * 40)
        raw = {
            "channel_id": 900000 + i,
            "slug": f"demo-channel-{i}",
            "stream_title": f"[DEMO] {title}",
            "viewer_count": min(viewers, 60000),
            "started_at": (now - timedelta(minutes=rng.randint(5, 600))).isoformat(),
            "language": lang,
            "category": {"id": 1, "name": rng.choice(cats)},
            "custom_tags": tags,
            "has_mature_content": rng.random() < 0.15,
            "thumbnail": None,
            "profile_picture": None,
        }
        plat = rng.choices(["kick", "twitch", "youtube", "trovo", "vaughn"], [5, 4, 2, 1, 1])[0]
        if plat == "kick":
            out.append(enrich(raw))
        else:
            name = f"demo-{plat[:2]}-{i}"
            suf = {"twitch": "@tw", "youtube": "@yt", "trovo": "@tr", "vaughn": "@vl"}[plat]
            out.append(_record(plat, name, name + suf, None, raw["stream_title"],
                               raw["viewer_count"], raw["started_at"], raw["language"], raw["category"]["name"],
                               raw["custom_tags"], raw["has_mature_content"], None, None, {"display": name}))
    # a small made-up crew whose titles mention each other, to try Worlds → Discover
    crew = [("crew_alpha", "Sydney night walk w/ @crew_bravo 🇦🇺"), ("crew_bravo", "IRL chaos with @crew_alpha and @crew_charlie"),
            ("crew_charlie", "Melbourne trip ft @crew_delta"), ("crew_delta", "Q&A, then raid @crew_echo"), ("crew_echo", "chill stream, shoutout @crew_alpha")]
    for j, (name, title) in enumerate(crew):
        out.append(enrich({"channel_id": 990000 + j, "slug": name, "stream_title": f"[DEMO] {title}", "viewer_count": rng.randint(80, 4000),
                           "started_at": (now - timedelta(minutes=rng.randint(5, 300))).isoformat(), "language": "en",
                           "category": {"id": 2, "name": "IRL"}, "custom_tags": ["IRL"], "has_mature_content": False}))
    # a few made-up TikTok LIVE streams (real TikTok is only checked for names you add)
    for j, (name, title) in enumerate([("demo_tt_gold_coast", "Gold Coast beach live 🇦🇺 come say hi"), ("demo_tt_cooking", "late night ramen, ask me anything"),
                                       ("demo_tt_crew_alpha", "TikTok side stream with @crew_alpha")]):
        out.append(_record("tiktok", name, name + "@tt", f"https://www.tiktok.com/@{name}/live", f"[DEMO] {title}", rng.randint(40, 2500),
                           (now - timedelta(minutes=rng.randint(5, 200))).isoformat(), "en", "TikTok LIVE", [], False, None, None, {"display": name}))
    return sorted(out, key=lambda s: -s["viewers"])


# ---------------------------------------------------------------- profiles

SOCIAL_NETWORKS = {
    "instagram": ("Instagram", "https://instagram.com/{}"),
    "twitter": ("X / Twitter", "https://x.com/{}"),
    "youtube": ("YouTube", "https://youtube.com/{}"),
    "tiktok": ("TikTok", "https://tiktok.com/@{}"),
    "discord": ("Discord", "https://discord.gg/{}"),
    "facebook": ("Facebook", "https://facebook.com/{}"),
}
_LINK_RE = re.compile(r"https?://[^\s<>\"')\]]+", re.I)
_DOMAIN_NET = [("instagram.com", "instagram"), ("twitter.com", "twitter"), ("x.com", "twitter"),
               ("youtube.com", "youtube"), ("youtu.be", "youtube"), ("tiktok.com", "tiktok"),
               ("discord.gg", "discord"), ("discord.com", "discord"), ("facebook.com", "facebook"),
               ("twitch.tv", "twitch"), ("linktr.ee", "linktree"), ("t.me", "telegram"),
               ("snapchat.com", "snapchat"), ("onlyfans.com", None)]
_NET_LABEL = {"twitch": "Twitch", "linktree": "Linktree", "telegram": "Telegram", "snapchat": "Snapchat",
              "web": "Website", **{k: v[0] for k, v in SOCIAL_NETWORKS.items()}}


def social_from_field(net, value):
    v = str(value or "").strip()
    if not v:
        return None
    if v.lower().startswith(("http://", "https://")):
        url = v
        handle = urllib.parse.urlparse(v).path.strip("/") or v
    else:
        handle = v.lstrip("@")
        if net == "youtube" and not handle.startswith(("channel/", "c/", "user/", "@")):
            handle = "@" + handle
        url = SOCIAL_NETWORKS[net][1].format(urllib.parse.quote(handle, safe="/@"))
    return {"network": net, "label": _NET_LABEL[net], "handle": handle, "url": url}


def socials_from_text(text):
    out = []
    for url in _LINK_RE.findall(text or ""):
        host = urllib.parse.urlparse(url).netloc.lower().removeprefix("www.")
        net = "web"
        for dom, n in _DOMAIN_NET:
            if host == dom or host.endswith("." + dom):
                net = n
                break
        if net is None:
            continue
        out.append({"network": net, "label": _NET_LABEL.get(net, "Website"),
                    "handle": urllib.parse.urlparse(url).path.strip("/") or host, "url": url})
    return out


class Profiles:
    """Channel details for the streamer window.

    Official API: /channels (description, banner, subscribers) and /users
    (name, picture). Kick's official API has no social links, so unless the
    server runs with --official-only, the socials come from the public JSON
    behind each channel page (kick.com/api/v2/channels/<slug>), fetched once
    per click and cached for 10 minutes.
    """

    def __init__(self, client, demo=False, official_only=False, twitch=None, youtube=None, trovo=None, vaughn=None):
        self.client, self.demo, self.official_only = client, demo, official_only
        self.twitch, self.youtube = twitch, youtube
        self.trovo, self.vaughn = trovo, vaughn
        self.tiktok = None
        self._cache = {}

    def get(self, slug):
        hit = self._cache.get(slug)
        if hit and time.time() - hit[0] < 600:
            return hit[1]
        if self.demo:
            data = demo_profile(slug)
        elif slug.endswith("@tw"):
            data = self._twitch(slug[:-3])
        elif slug.endswith("@yt"):
            data = self._youtube(slug[:-3])
        elif slug[-3:] in ("@tr", "@pc", "@vl", "@tt"):
            data = self._other(slug[:-3], slug[-3:])
        else:
            data = self._fetch(slug)
        self._cache[slug] = (time.time(), data)
        return data

    def _fetch(self, slug):
        notes, prof, socials = [], {"slug": slug}, []
        try:
            ch = (self.client.get("/channels", {"slug": slug}).get("data") or [{}])[0]
            prof.update({
                "description": ch.get("channel_description") or "",
                "banner": ch.get("banner_picture"),
                "subscribers": ch.get("active_subscribers_count"),
                "user_id": ch.get("broadcaster_user_id"),
                "stream": ch.get("stream") or {},
            })
            if ch.get("broadcaster_user_id"):
                u = (self.client.get("/users", {"id": ch["broadcaster_user_id"]}).get("data") or [{}])[0]
                prof.update({"username": u.get("name"), "avatar": u.get("profile_picture")})
        except Exception as e:
            notes.append(f"Official API: {e}")
        socials += socials_from_text(prof.get("description"))

        if not self.official_only:
            try:
                req = urllib.request.Request(
                    "https://kick.com/api/v2/channels/" + urllib.parse.quote(slug),
                    headers={"Accept": "application/json", "User-Agent": "Mozilla/5.0 kick-location-dashboard/1.0"})
                with urllib.request.urlopen(req, timeout=15) as r:
                    v2 = json.load(r)
                user = v2.get("user") or {}
                prof.setdefault("username", user.get("username"))
                prof["bio"] = user.get("bio") or ""
                prof["avatar"] = prof.get("avatar") or user.get("profile_pic")
                prof["followers"] = v2.get("followers_count") or v2.get("followersCount")
                prof["verified"] = bool(v2.get("verified"))
                prof["chatroom_id"] = (v2.get("chatroom") or {}).get("id")
                for net in SOCIAL_NETWORKS:
                    s = social_from_field(net, user.get(net))
                    if s:
                        socials.append(s)
                socials += socials_from_text(prof["bio"])
            except Exception as e:
                notes.append("Couldn't read the channel's social links from kick.com "
                             f"({e}). Open the channel's About page instead.")
        else:
            notes.append("Running with --official-only: Kick's official API has no social links.")

        seen, uniq = set(), []
        for s in socials:
            key = s["url"].lower().rstrip("/")
            if key not in seen:
                seen.add(key)
                uniq.append(s)
        return {"profile": prof, "socials": uniq, "notes": notes,
                "about_url": f"https://kick.com/{slug}/about"}


    def _twitch(self, login):
        if not self.twitch:
            return {"profile": {}, "socials": [], "notes": ["Twitch isn't switched on."], "about_url": f"https://www.twitch.tv/{login}/about"}
        try:
            prof = self.twitch.profile(login)
        except Exception as e:
            return {"profile": {}, "socials": [], "notes": [f"Twitch: {e}"], "about_url": f"https://www.twitch.tv/{login}/about"}
        return {"profile": {"slug": login, **prof}, "socials": socials_from_text(prof.get("bio")),
                "notes": ["Twitch's API doesn't list social links; these come from the channel bio. See their About page for panels."],
                "about_url": f"https://www.twitch.tv/{login}/about"}

    def _other(self, name, suf):
        label, client, about = {"@tr": ("Trovo", self.trovo, f"https://trovo.live/s/{name}"),
                                "@vl": ("Vaughn Live", self.vaughn, f"https://vaughn.live/{name}"),
                                "@tt": ("TikTok", self.tiktok, f"https://www.tiktok.com/@{name}")}[suf]
        r = client.find(name) if client else None
        if not r:
            return {"profile": {"slug": name}, "socials": [], "notes": [f"{label} didn't return a profile for this channel."], "about_url": about}
        return {"profile": {"slug": name, "username": r.get("display"), "avatar": r.get("avatar"), "followers": r.get("followers"),
                            "bio": r.get("title") or ""},
                "socials": [], "notes": [f"{label}'s API doesn't list social links. Check their channel page."], "about_url": about}

    def _youtube(self, handle):
        if not self.youtube:
            return {"profile": {}, "socials": [], "notes": ["YouTube isn't switched on."], "about_url": f"https://www.youtube.com/@{handle}/about"}
        try:
            yt = self.youtube.channel(handle)
        except Exception as e:
            return {"profile": {}, "socials": [], "notes": [f"YouTube: {e}"], "about_url": f"https://www.youtube.com/@{handle}/about"}
        ch = (yt or {}).get("channel") or {}
        return {"profile": {"slug": handle, "username": ch.get("title"), "bio": ch.get("description", ""),
                            "avatar": ch.get("avatar"), "followers": int(ch["subscribers"]) if ch.get("subscribers") else None},
                "socials": socials_from_text(ch.get("description")), "notes": [],
                "about_url": f"https://www.youtube.com/@{handle}/about"}


def demo_profile(slug):
    rng = random.Random(slug)
    handle = slug.replace("-", "_")
    nets = rng.sample(list(SOCIAL_NETWORKS), rng.randint(1, 5))
    return {
        "profile": {"slug": slug, "username": slug, "bio": "Sample streamer bio for demo mode.",
                    "followers": rng.randint(200, 400000), "subscribers": rng.randint(0, 3000),
                    "verified": rng.random() < 0.2, "avatar": None, "banner": None},
        "socials": [{"network": n, "label": _NET_LABEL[n], "handle": handle, "url": None} for n in nets],
        "notes": ["Demo mode: made-up profile, links disabled."],
        "about_url": None,
    }


youtube_cache = {}
lookup_cache = {}


def kick_find(client, q):
    out, seen = [], set()
    base = q.strip().lstrip("@").lower()
    for slug in dict.fromkeys([base, base.replace("_", "-"), base.replace(" ", ""), base.replace(" ", "-"), base.replace(" ", "_")]):
        if not re.fullmatch(r"[a-z0-9_\-]{2,40}", slug) or slug in seen:
            continue
        seen.add(slug)
        try:
            ch = (client.get("/channels", {"slug": slug}, retries=2).get("data") or [None])[0]
        except urllib.error.HTTPError as e:
            if e.code in (400, 404):
                continue
            raise
        if not ch or ch.get("slug") in {o["name"] for o in out}:
            continue
        st = ch.get("stream") or {}
        name = ch.get("slug") or slug
        rec = {"platform": "kick", "key": name, "name": name, "display": name, "url": f"https://kick.com/{name}",
               "avatar": None, "live": bool(st.get("is_live")), "title": ch.get("stream_title") or "",
               "category": ((ch.get("category") or {}).get("name")) or "", "language": st.get("language") or ""}
        try:
            if ch.get("broadcaster_user_id"):
                u = (client.get("/users", {"id": ch["broadcaster_user_id"]}).get("data") or [{}])[0]
                rec["display"] = u.get("name") or name
                rec["avatar"] = u.get("profile_picture")
        except Exception:
            pass
        out.append(rec)
    return out


status_cache = {}


def kick_status(client, slugs):
    """Live records for named Kick channels, straight from /channels (50 per call)."""
    out = []

    def rec(ch):
        st = ch.get("stream") or {}
        if not st.get("is_live"):
            return None
        return enrich({"channel_id": ch.get("broadcaster_user_id"), "slug": ch.get("slug"), "stream_title": ch.get("stream_title"),
                       "viewer_count": st.get("viewer_count"), "started_at": st.get("start_time"), "language": st.get("language"),
                       "category": ch.get("category") or {}, "custom_tags": st.get("custom_tags") or [], "has_mature_content": st.get("is_mature"),
                       "thumbnail": st.get("thumbnail"), "profile_picture": None})
    for i in range(0, len(slugs), 50):
        chunk = slugs[i:i + 50]
        try:
            data = client.get("/channels", {"slug": chunk}).get("data") or []
        except Exception:
            data = []
            for sl in chunk:
                try:
                    data += client.get("/channels", {"slug": sl}, retries=2).get("data") or []
                except Exception:
                    pass
        for ch in data:
            r = rec(ch)
            if r:
                out.append(r)
    return out


def status(live, keys):
    """Check named channels directly, so people outside the sweep don't look offline."""
    keys = [k for k in dict.fromkeys(keys) if re.fullmatch(r"[A-Za-z0-9_.@\-]{1,100}", k)][:300]
    if live.demo or not keys:
        return {"streams": [], "checked": keys}
    snap = live.snapshot()
    have = {s["key"].lower() for s in snap["streams"]}
    todo = [k for k in keys if k.lower() not in have]
    fresh = [k for k in todo if k in status_cache and time.time() - status_cache[k][0] < 90]
    need = [k for k in todo if k not in fresh]
    by = {}
    for k in need:
        by.setdefault(k[-3:] if k[-3:] in ("@tw", "@yt", "@tr", "@pc", "@vl", "@tt") else "kick", []).append(k)
    found, notes = {}, []
    try:
        if by.get("kick") and live.client:
            for r in kick_status(live.client, [k.lower().replace("_", "-") if "_" in k else k.lower() for k in by["kick"]]):
                found[r["key"].lower()] = r
        if by.get("@tw") and live.twitch:
            names = [k[:-3].lower() for k in by["@tw"]]
            for i in range(0, len(names), 100):
                for st in live.twitch.get("/streams", {"user_login": names[i:i + 100], "first": 100}).get("data", []):
                    r = twitch_record(st)
                    found[r["key"].lower()] = r
        for suf, cl in (("@tr", live.trovo),):
            for k in by.get(suf, []) if cl else []:
                f = cl.find(k[:-3])
                if f and f.get("live"):
                    found[k.lower()] = _record(f["platform"], f["name"], f["key"], f["url"], f.get("title"), f.get("viewers") or 0, None, None,
                                               f.get("category"), [], False, None, f.get("avatar"), {"display": f.get("display")})
        if by.get("@tt") and live.tiktok:
            # one TikTok request per second at most, so check a few names per call; the rest come next round
            budget = TIKTOK_PER_CALL
            for k in by["@tt"]:
                n = k[:-3].lower()
                cached = n in live.tiktok.cache and time.time() - live.tiktok.cache[n][0] < 120
                if not cached:
                    if budget <= 0:
                        need.remove(k)
                        continue
                    budget -= 1
                f = live.tiktok.find(n)
                if f and f.get("live"):
                    found[k.lower()] = tiktok_record(f)
                elif not cached and n not in live.tiktok.cache:
                    need.remove(k)          # not checked yet: ask again next round
    except Exception as e:
        notes.append(str(e))
    for k in need:
        status_cache[k] = (time.time(), found.get(k.lower()) or (found.get(k.lower().replace("_", "-")) if "@" not in k else None))
    out = [status_cache[k][1] for k in todo if status_cache.get(k) and status_cache[k][1]]
    return {"streams": out, "checked": keys, "notes": notes}


def lookup(live, q):
    """Find channels by name on every switched-on platform, live or not."""
    hit = lookup_cache.get(q.lower())
    if hit and time.time() - hit[0] < 300:
        return hit[1]
    results, notes = [], []
    if live.demo:
        rng = random.Random(q.lower())
        for plat, suf, url in (("kick", "", "https://kick.com/"), ("twitch", "@tw", "https://www.twitch.tv/"), ("youtube", "@yt", "https://www.youtube.com/@"),
                               ("trovo", "@tr", "https://trovo.live/s/"), ("vaughn", "@vl", "https://vaughn.live/"), ("tiktok", "@tt", "https://www.tiktok.com/@")):
            for i in range(rng.randint(1, 3)):
                name = q.lower().replace(" ", "_") + ("" if i == 0 else rng.choice(["_tv", "live", "_irl", "gg"]))
                results.append({"platform": plat, "key": name + suf, "name": name, "display": name, "url": None, "avatar": None,
                                "live": False, "title": "", "category": "", "language": "", "followers": rng.randint(50, 90000)})
        return {"demo": True, "q": q, "results": results, "notes": ["Demo mode: made-up channels."]}
    jobs = []
    if live.client:
        jobs.append(("Kick", lambda: kick_find(live.client, q)))
    if live.twitch:
        jobs.append(("Twitch", lambda: twitch_search(live.twitch, q)))
    if live.youtube:
        jobs.append(("YouTube", lambda: [r for r in [youtube_find(live.youtube, q.replace(" ", ""))] if r]))
    one = q.strip().lstrip("@").replace(" ", "")
    for label, cl in (("Trovo", live.trovo), ("Vaughn Live", live.vaughn), ("TikTok", live.tiktok)):
        if cl:
            jobs.append((label, (lambda c=cl: [r for r in [c.find(one)] if r])))
    # every platform at once, and never wait on a slow one for long: answer with what came back in time
    from concurrent.futures import wait as _wait
    ex = ThreadPoolExecutor(max_workers=max(1, len(jobs)))
    futs = [(label, ex.submit(fn)) for label, fn in jobs]
    _wait([f for _, f in futs], timeout=9)
    slow = []
    for label, f in futs:
        if not f.done():
            slow.append(label)
            continue
        try:
            results += f.result() or []
        except Exception as e:
            notes.append(f"{label}: {str(e)[:160]}")
    ex.shutdown(wait=False)
    if slow:
        notes.append(", ".join(slow) + " didn't answer in time. Try again in a moment.")
    if not jobs:
        notes.append("No platforms are switched on. Add your Kick or Twitch keys in Options → Setup to search them.")
    if live.client:
        notes.append("Kick can only match an exact channel name, so type it the way it appears in kick.com/<name>.")
    if live.youtube:
        notes.append("YouTube matches an exact @handle.")
    payload = {"q": q, "results": results, "notes": notes}
    if not slow:
        lookup_cache[q.lower()] = (time.time(), payload)
    return payload


def demo_youtube(q):
    rng = random.Random(q)
    return {"demo": True,
            "channel": {"id": "demo", "title": q or "demo channel", "handle": "@" + (q or "demo"), "subscribers": str(rng.randint(1000, 900000)),
                        "description": "Sample YouTube channel for demo mode.", "url": None},
            "videos": [{"id": None, "title": t, "published": f"2026-12-0{d}T12:00:00Z", "thumb": None}
                       for d, t in zip(range(7, 0, -1), ["Best moments this week", "We tried the new update", "Full stream VOD",
                                                       "Q&A with chat", "Road to rank 1 (part 3)", "Clip compilation", "Live reaction"])]}


def _probe(url, timeout=8, method="GET", data=None, headers=None):
    t0 = time.time()
    try:
        req = urllib.request.Request(url, data=data, method=method, headers={"User-Agent": "KHA-Infotech-Portal/1.0", **(headers or {})})
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return True, f"HTTP {r.status} in {int((time.time() - t0) * 1000)} ms"
    except urllib.error.HTTPError as e:
        # any HTTP answer means the internet works; 4xx is fine for a bare probe
        return e.code < 500, f"HTTP {e.code} {e.reason}"
    except Exception as e:
        return False, f"{type(e).__name__}: {e}"


def diagnose(live):
    """Check each piece KHA INFOTECH PORTAL needs, in plain words. Shown by Help > Connection check and at startup."""
    out = []
    def add(name, ok, detail, fix=""):
        out.append({"name": name, "ok": ok, "detail": detail, "fix": "" if ok else fix})
    proxy = {k: v for k, v in os.environ.items() if k.lower() in ("http_proxy", "https_proxy", "all_proxy")}
    if proxy:
        add("Proxy settings", True, "Using " + ", ".join(proxy), "")
    ok, d = _probe("https://www.google.com/generate_204")
    if not ok and "CERTIFICATE" in d.upper():
        add("Internet", ok, d, "The internet works, but Python can't check website certificates. Update to the latest KHA INFOTECH PORTAL"
            " (it brings its own). Running from source on a Mac: open Applications → Python 3 → Install Certificates.command once.")
    else:
        add("Internet", ok, d, "This computer can't reach the internet from Python. Check your connection, VPN, or that a firewall/antivirus isn't blocking the portal.")
    if live.demo:
        add("Mode", False, "Running in demo mode (--demo), so it shows made-up streams.", "Start it with start-kha-portal.bat (or python server.py) without --demo.")
    ok, d = _probe("https://api.kick.com/public/v1/categories?q=a")
    add("Kick API reachable", ok, d, "api.kick.com can't be reached: something on this network blocks it.")
    if live.client:
        try:
            live.client.token(); add("Kick keys", True, "Kick accepted your client ID and secret")
        except Exception as e:
            add("Kick keys", False, str(e)[:200], "Check KICK_CLIENT_ID and KICK_CLIENT_SECRET in keys.env (no spaces or quotes). Make a new secret at kick.com > Settings > Developer if needed.")
    elif not live.demo:
        add("Kick keys", False, "No Kick keys loaded", "Put KICK_CLIENT_ID and KICK_CLIENT_SECRET in keys.env next to server.py, then restart.")
    if live.twitch:
        try:
            live.twitch.get("/streams", {"first": 1}); add("Twitch", True, "Twitch keys work")
        except Exception as e:
            add("Twitch", False, str(e)[:200], "Check TWITCH_CLIENT_ID and TWITCH_CLIENT_SECRET in keys.env.")
    ok, d = _probe("https://www.youtube.com/feeds/videos.xml?channel_id=UC_x5XG1OV2P6uZZ5FSM9Ttw")
    add("YouTube feeds", ok, d, "youtube.com can't be reached from Python on this computer.")
    if kickchat:
        try:
            k, c, src = kickchat.pusher_key()
            add("Kick chat key", True, f"{k[:6]}… on {c} (from {src})")
        except Exception as e:
            add("Kick chat key", False, str(e)[:200], "")
    else:
        add("Kick chat", False, "kickchat.py is missing", "Copy every file from the latest zip into the KHA INFOTECH PORTAL folder.")
    if not ytfeed:
        add("YouTube feeds module", False, "ytfeed.py is missing", "Copy every file from the latest zip into the KHA INFOTECH PORTAL folder.")
    snap = live._cache
    if snap and snap.get("errors"):
        add("Last refresh", False, f"{len(snap['errors'])} requests failed, e.g. {snap['errors'][0][:160]}", "See the details above; most often keys or a blocked network.")
    elif snap:
        add("Last refresh", True, f"{len(snap.get('streams', []))} live streams loaded")
    if CHAT is not None:
        out.append({"name": "Portal chat (peer to peer)", "ok": True, "detail": ("ready" if CHAT.available() else "needs the cryptography package: run start-kha-portal.bat again")
                    + f", {'private (Tor)' if CHAT.mode == 'tor' else 'direct (shows your IP to peers)'} mode"
            + (f", {CHAT.status()['peers']} peers connected" if CHAT.key else ", not signed in") + (f". {CHAT.tor_note}" if CHAT.mode == "tor" and CHAT.tor_note else ""), "fix": ""})
    if torrent and not os.environ.get("KS_NO_TORRENTS"):
        ok, d = torrent.status()
        out.append({"name": "Torrent engine (only for torrents in Networks)", "ok": True,
                    "detail": d + ("" if ok else ". Fine unless you play torrents in Networks: then run start-kha-portal.bat again, which installs it."), "fix": ""})
    return {"checks": out, "ok": all(c["ok"] for c in out)}


def lan_ip():
    """This computer's address on the home network (no data is sent)."""
    import socket
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as so:
            so.connect(("192.168.0.1", 9))
            return so.getsockname()[0]
    except OSError:
        return socket.gethostbyname(socket.gethostname())


def make_handler(live, profiles, accounts=None, phone_key=None):
    names = {"localhost", "127.0.0.1", "[::1]"}
    if phone_key:
        names.add(lan_ip())

    def host_ok(h):
        h = (h or "").strip().lower()
        if h.startswith("["):
            h = h.split("]")[0] + "]"
        else:
            h = h.split(":")[0]
        return h in names

    class Handler(SimpleHTTPRequestHandler):
        def _local(self):
            return self.client_address[0] in ("127.0.0.1", "::1", "::ffff:127.0.0.1")

        def _gate(self):
            """Phone access: other devices need the key from the startup URL once; it's then kept in a cookie.
            Every request must also name this computer as its Host (so a web page can't reach the portal through a
            look-alike domain), and a request a web page sends must come from the portal's own pages."""
            if not host_ok(self.headers.get("Host")):
                self.send_error(403, "Unknown host")
                return False
            origin = self.headers.get("Origin")
            if origin and (origin == "null" or not host_ok(urllib.parse.urlparse(origin).netloc)):
                self.send_error(403, "Cross-site request refused")
                return False
            upload = self.path.startswith("/api/p2p/file-upload?") and self.headers.get("X-KHA-Upload") == "1"  # a custom header: web pages can't send it cross-site
            if self.command == "POST" and self.path.startswith(("/api/", "/auth/")) and not upload and \
                    not (self.headers.get("Content-Type") or "").startswith("application/json"):
                self.send_error(415, "Send JSON")
                return False
            if self._local() or not phone_key:
                return True
            path = urllib.parse.urlparse(self.path)
            cookies = dict(c.strip().split("=", 1) for c in (self.headers.get("Cookie") or "").split(";") if "=" in c)
            if cookies.get("ks_key") == phone_key:
                if path.path.startswith("/auth/"):
                    self._page("Sign in on the computer", "Sign-in only works on the computer running KHA INFOTECH PORTAL. "
                               "Your phone uses the same accounts once you've signed in there.", 403)
                    return False
                return True
            if urllib.parse.parse_qs(path.query).get("key", [""])[0] == phone_key:
                self.send_response(302)
                self.send_header("Set-Cookie", f"ks_key={phone_key}; Path=/; Max-Age=31536000; SameSite=Lax; HttpOnly")
                self.send_header("Location", "/")
                self.end_headers()
                return False
            self._page("Ask for the phone link", "Open the phone link shown in the KHA INFOTECH PORTAL window on your computer "
                       "(it ends in ?key=...). You only need it once on each device.", 403)
            return False

        def __init__(self, *a, **kw):
            super().__init__(*a, directory=STATIC, **kw)

        def log_message(self, fmt, *args):
            pass

        def send_head(self):  # the app's own pages are always fetched fresh, so an update never shows old screens
            self._fresh = True
            try:
                return super().send_head()
            finally:
                self._fresh = False

        def end_headers(self):
            if getattr(self, "_fresh", False):
                self.send_header("Cache-Control", "no-cache")
            super().end_headers()

        def _json(self, payload, code):
            body = json.dumps(payload).encode()
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def _redirect(self, to):
            self.send_response(302)
            self.send_header("Location", to)
            self.send_header("Cache-Control", "no-store")
            self.end_headers()

        def _page(self, title, msg, code=200):
            body = ("<!doctype html><meta charset=utf-8><title>KHA INFOTECH PORTAL</title><body style='background:#000;color:#ddd;font:14px Tahoma,sans-serif;padding:30px'>"
                    f"<h2 style='color:#53fc18'>{html_escape(title)}</h2><p>{html_escape(msg)}</p><p><a style='color:#53fc18' href='/'>Back to KHA INFOTECH PORTAL</a></p>").encode()
            self.send_response(code)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def _app(self, method):
            """The app itself: version, first-run key setup, update check, opening links in your own browser, restart."""
            u = urllib.parse.urlparse(self.path)
            what = u.path[len("/api/app/"):] if u.path.startswith("/api/app/") else ""
            if method == "GET" and u.path == "/api/app":
                return self._json({"version": __version__, "frozen": FROZEN, "setup_needed": SETUP["needed"], "data_dir": DATA_DIR,
                                   "platform": sys.platform, "repo": GITHUB_REPO, "keys": sorted(k for k in KEY_NAMES if os.environ.get(k))}, 200)
            if method == "GET" and what == "update":
                return self._json(check_update(force="force=1" in (u.query or "")), 200)
            if method == "GET" and what == "update-status":
                return self._json(updater.status() if updater else {"state": "idle", "can_install": False}, 200)
            if method == "GET" and what == "privacy":
                chat = None
                if CHAT is not None:
                    try:
                        st = CHAT.status()
                        chat = {k: st.get(k) for k in ("mode", "tor", "torReady", "peers", "signedIn", "nick") if k in st}
                    except Exception:
                        chat = None
                import paths
                return self._json({"flags": FLAGS, "shield": shield.summary() if shield else {"on": False}, "chat": chat,
                                   "portable": paths.PORTABLE, "frozen": FROZEN}, 200)
            if method == "GET" and what == "storage":
                return self._json(storage_report(), 200)
            if method == "GET" and what == "phone":
                if not self._local():
                    return self._json({"error": "Only on the computer running the portal"}, 403)
                return self._json(phone_info(phone_key, self.server.server_address[1]), 200)
            if method != "POST" or not self._local():
                return self._json({"error": "Only on the computer running the portal"}, 403)
            n = int(self.headers.get("Content-Length") or 0)
            b = json.loads(self.rfile.read(min(n, 65536)) or b"{}") if n else {}
            if what == "storage-open":
                k = str(b.get("what") or "")
                if k == "data":
                    open_folder(DATA_DIR)
                else:
                    r = storage_report()
                    part = next((x for x in r["parts"] if x["key"] == k), None)
                    if not part:
                        return self._json({"error": "Unknown"}, 400)
                    if k == "torrents":
                        os.makedirs(part["path"], exist_ok=True)
                    open_folder(part["path"])
                return self._json({"ok": True}, 200)
            if what == "storage-cachedir":
                try:
                    where = set_cache_location(str(b.get("folder") or ""))
                except ValueError as e:
                    return self._json({"error": str(e)}, 400)
                except OSError as e:
                    return self._json({"error": f"Couldn't save that ({e})"}, 500)
                self._json({"ok": True, "cache": where, "restarting": True}, 200)
                restart_soon()
                return
            if what == "phone":
                on = bool(b.get("on"))
                f = _data("phone.on")
                try:
                    if on:
                        open(f, "w").write("1")
                    elif os.path.exists(f):
                        os.remove(f)
                except OSError as e:
                    return self._json({"error": f"Couldn't save that ({e})"}, 500)
                restart = on != bool(phone_key)
                self._json({"ok": True, "restarting": restart}, 200)
                if restart:
                    restart_soon()
                return
            if what == "keys":
                vals = {k: str(v).strip() for k, v in (b.get("keys") or {}).items() if k in KEY_NAMES and isinstance(v, str)}
                if not any(vals.values()):
                    return self._json({"error": "Fill in at least one key"}, 400)
                save_keys(vals)
                self._json({"ok": True, "restarting": True}, 200)
                restart_soon()
                return
            if what.startswith("update-") and updater:
                try:
                    if what == "update-download":
                        return self._json(updater.start(str(b.get("url", "")), str(b.get("version", ""))), 200)
                    if what == "update-cancel":
                        return self._json(updater.cancel(), 200)
                    if what == "update-reveal":
                        return self._json(updater.reveal(), 200)
                    if what == "update-install":
                        stop_children()
                        return self._json(updater.install(), 200)
                except Exception as e:
                    return self._json({"error": str(e) if isinstance(e, ValueError) else f"Couldn't do that ({e.__class__.__name__})"}, 400)
            if what == "storage-clear":
                return self._json({"ok": True, "freed": storage_clear(str(b.get("what", ""))), **storage_report()}, 200)
            if what == "shield-reset" and shield:
                shield.reset()
                return self._json({"ok": True}, 200)
            if what == "portable":
                import paths
                if not FROZEN:
                    return self._json({"error": "Running from the source folder already keeps everything in that folder."}, 400)
                try:
                    folder = paths.set_portable(bool(b.get("on")))
                except OSError as e:
                    return self._json({"error": f"Couldn't change it here ({e.strerror}). Is the app on a read-only drive?"}, 400)
                return self._json({"ok": True, "folder": folder}, 200)
            if what == "open":
                url = str(b.get("url", ""))
                if not re.match(r"^https://", url):
                    return self._json({"error": "Only https links"}, 400)
                import webbrowser
                webbrowser.open(url)
                return self._json({"ok": True}, 200)
            if what == "restart":
                self._json({"ok": True}, 200)
                restart_soon()
                return
            if what == "quit":  # a newer copy of the app is starting and needs this port
                if not self._local():
                    return self._json({"error": "local only"}, 403)
                self._json({"ok": True}, 200)

                def bye():
                    time.sleep(0.3)
                    stop_children()
                    os._exit(0)
                threading.Thread(target=bye, daemon=True).start()
                return
            return self._json({"error": "not found"}, 404)

        def _p2p(self, method):
            """Peer-to-peer chat: /api/p2p/status, /events, and POST create, login, logout, join, part, say, peer."""
            u = urllib.parse.urlparse(self.path)
            what = u.path[len("/api/p2p/"):]
            if CHAT is None:
                return self._json({"error": "The portal chat is switched off (--no-p2p) or p2pchat.py is missing"}, 501)
            try:
                if method == "GET" and what == "status":
                    return self._json(CHAT.status(), 200)
                if method == "GET" and what == "events":
                    q = urllib.parse.parse_qs(u.query)
                    since = int((q.get("since") or ["0"])[0])
                    evs, seq = CHAT.wait_events(since, timeout=min(25, float((q.get("wait") or ["20"])[0])))
                    return self._json({"events": evs, "seq": seq}, 200)
                if method == "GET" and what == "profile":
                    pub = (urllib.parse.parse_qs(u.query).get("pub") or [""])[0]
                    return self._json(CHAT.profile(pub), 200)
                if method == "GET" and what == "files":
                    return self._json({"files": CHAT.files_list()}, 200)
                if method == "POST" and what == "file-upload":
                    if not self._local():
                        return self._json({"error": "Send files from the computer running the portal"}, 403)
                    q = urllib.parse.parse_qs(u.query)
                    pub, name = (q.get("pub") or [""])[0], (q.get("name") or ["file"])[0]
                    n = int(self.headers.get("Content-Length") or 0)
                    if n <= 0 or n > p2pchat.FILE_MAX:
                        return self._json({"error": "Files can be up to 2 GB"}, 400)
                    if pub not in CHAT.friends:
                        return self._json({"error": "Files go to friends only"}, 400)
                    out = os.path.join(DATA_DIR, "chat-files")
                    os.makedirs(out, exist_ok=True)
                    path = os.path.join(out, os.urandom(6).hex() + "-" + re.sub(r"[^A-Za-z0-9._ -]", "_", os.path.basename(name))[-120:])
                    with open(path, "wb") as fh:
                        left = n
                        while left:
                            b = self.rfile.read(min(left, 1 << 20))
                            if not b:
                                break
                            fh.write(b)
                            left -= len(b)
                    if left:
                        os.remove(path)
                        return self._json({"error": "The file didn't arrive whole"}, 400)
                    return self._json({"ok": True, "id": CHAT.send_file(pub, path, name)}, 200)
                    pub = (urllib.parse.parse_qs(u.query).get("pub") or [""])[0]
                    return self._json({"messages": CHAT.dm_log(pub)}, 200)
                if method != "POST":
                    return self._json({"error": "not found"}, 404)
                n = int(self.headers.get("Content-Length") or 0)
                b = json.loads(self.rfile.read(min(n, 65536)) or b"{}") if n else {}
                if what == "quick":
                    r = CHAT.quick_start(str(b.get("nick", "")).strip())
                    return self._json({"ok": True, **r, **CHAT.status()}, 200)
                elif what == "password":
                    CHAT.set_password("", str(b.get("password", "")))
                elif what == "create":
                    CHAT.create(str(b.get("nick", "")).strip(), str(b.get("password", "")), bool(b.get("remember")))
                elif what == "login":
                    CHAT.login(str(b.get("password", "")), bool(b.get("remember")))
                elif what == "hidden":
                    CHAT.set_hidden(bool(b.get("hidden")))
                elif what == "profile":
                    CHAT.set_profile(bool(b.get("public")), b.get("recent") if isinstance(b.get("recent"), list) else None, str(b.get("now") or ""))
                elif what == "file-answer":
                    CHAT.answer_file(str(b.get("id", "")), bool(b.get("ok")))
                elif what == "file-cancel":
                    CHAT.cancel_file(str(b.get("id", "")))
                elif what == "file-reveal":
                    if not self._local():
                        return self._json({"error": "Only on the computer running the portal"}, 403)
                    f = CHAT.files.get(str(b.get("id", "")))
                    path = f and f.get("state") == "done" and f["dir"] == "in" and f.get("path")
                    if not path or not os.path.exists(path):
                        return self._json({"error": "That file isn't there any more"}, 404)
                    if sys.platform == "win32":
                        subprocess.Popen(["explorer", "/select,", path])
                    elif sys.platform == "darwin":
                        subprocess.Popen(["open", "-R", path])
                    else:
                        subprocess.Popen(["xdg-open", os.path.dirname(path)])
                elif what == "logout":
                    CHAT.logout()
                elif what == "join":
                    return self._json({"ok": True, "history": [
                        {"nick": p["m"]["nick"], "tag": p["m"]["pub"][:4], "pub": p["m"]["pub"], "ts": p["m"]["ts"], "text": p["m"]["text"],
                         "kind": p["m"].get("kind", "say"), "mine": p["m"]["pub"] == CHAT.pub} for p in CHAT.join(str(b.get("ch", "")), quiet=True)]}, 200)
                elif what == "part":
                    CHAT.part(str(b.get("ch", "")))
                elif what == "say":
                    CHAT.say(str(b.get("ch", "")), str(b.get("text", "")), str(b.get("kind", "say")))
                elif what == "party":
                    CHAT.party(str(b.get("pub", "")), b.get("party"))
                elif what == "peer":
                    CHAT.peer(str(b.get("addr", "")))
                elif what == "friend-add":
                    return self._json({"ok": True, "pub": CHAT.add_friend(str(b.get("code", "")), str(b.get("nick") or "") or None)}, 200)
                elif what == "friend-remove":
                    CHAT.remove_friend(str(b.get("pub", "")))
                elif what == "dm":
                    CHAT.dm(str(b.get("pub", "")), str(b.get("text", "")), str(b.get("url", "")), b.get("share") if isinstance(b.get("share"), dict) else None)
                elif what == "mode":
                    note = CHAT.set_mode(str(b.get("mode", "")))
                    return self._json({"ok": True, "note": note, **CHAT.status()}, 200)
                else:
                    return self._json({"error": "not found"}, 404)
                return self._json({"ok": True, **CHAT.status()}, 200)
            except p2pchat.ChatError as e:
                return self._json({"error": str(e)}, 400)
            except (ValueError, TypeError) as e:
                return self._json({"error": f"Bad request: {e}"}, 400)

        def _torrent(self, method):
            """Built-in torrent engine: /api/torrent/status, POST /{hash}/create, /{hash}/stats, /{hash}/{file}."""
            parts = urllib.parse.urlparse(self.path).path.split("/")[3:]
            if not torrent or os.environ.get("KS_NO_TORRENTS"):
                return self._json({"error": "The built-in torrent engine is switched off or missing"}, 501)
            if parts == ["status"]:
                ok, d = torrent.status()
                return self._json({"ok": ok, "detail": d}, 200)
            if not torrent.available():
                return self._json({"error": torrent.status()[1]}, 501)
            try:
                if method == "POST" and len(parts) == 2 and parts[1] == "create":
                    n = int(self.headers.get("Content-Length") or 0)
                    body = json.loads(self.rfile.read(min(n, 1 << 20)) or b"{}") if n else {}
                    peers = []
                    for p in body.get("peers") or []:
                        h_, _, port = str(p).rpartition(":")
                        if h_ and port.isdigit():
                            peers.append((h_.strip("[]"), int(port)))
                    return self._json(torrent.add(parts[0], [str(x) for x in body.get("trackers") or []], peers), 200)
                if method == "GET" and len(parts) == 2 and parts[1] == "stats":
                    return self._json(torrent.stats(parts[0]), 200)
                if method == "GET" and len(parts) == 2 and re.fullmatch(r"-?\d+", parts[1]):
                    return torrent.serve(self, parts[0], int(parts[1]))
            except TimeoutError as e:
                return self._json({"error": str(e)}, 504)
            except ValueError as e:
                return self._json({"error": str(e)}, 400)
            except Exception as e:
                return self._json({"error": f"Torrent engine error: {e}"}, 500)
            return self._json({"error": "not found"}, 404)

        def _cast(self, verb):
            if not cast or not FLAGS.get("cast", True):
                return self._json({"error": "Cast is switched off." if cast else "cast.py is missing. Copy every file from the latest zip, then restart."}, 503)
            u = urllib.parse.urlparse(self.path)
            try:
                if verb == "GET" and u.path == "/api/cast/devices":
                    qs = urllib.parse.parse_qs(u.query)
                    return self._json({"devices": cast.scan(bool((qs.get("force") or [""])[0])), "diag": cast.DIAG, "platform": sys.platform}, 200)
                if verb == "GET" and u.path == "/api/cast/status":
                    qs = urllib.parse.parse_qs(u.query)
                    return self._json(cast.status(str((qs.get("dev") or [""])[0])), 200)
                if verb == "POST":
                    n = int(self.headers.get("Content-Length") or 0)
                    b = json.loads(self.rfile.read(min(n, 64_000)) or b"{}") if n else {}
                    if u.path == "/api/cast/play":
                        return self._json(cast.play(str(b.get("dev", "")), str(b.get("url", "")), str(b.get("title", ""))[:200],
                                                    str(b.get("art", "")), str(b.get("kind", "video")), str(b.get("mime", "")), float(b.get("start") or 0)), 200)
                    if u.path == "/api/cast/firewall":  # Windows: let the app hear TVs answer (Windows asks the user first)
                        if not self._local() or sys.platform != "win32":
                            return self._json({"error": "Only on Windows, on this computer"}, 403)
                        import ctypes
                        exe = sys.executable
                        args = (f'advfirewall firewall add rule name="KHA INFOTECH PORTAL (home network)" dir=in action=allow '
                                f'program="{exe}" enable=yes profile=private,domain')
                        rc = ctypes.windll.shell32.ShellExecuteW(None, "runas", "netsh", args, None, 0)
                        return self._json({"ok": rc > 32}, 200)
                    if u.path == "/api/cast/control":
                        return self._json(cast.control(str(b.get("dev", "")), str(b.get("op", "")), float(b.get("t") or 0)), 200)
            except Exception as e:
                msg = str(e) if isinstance(e, ValueError) else f"The TV didn't answer ({e.__class__.__name__})"
                return self._json({"error": msg}, 502)
            return self._json({"error": "not found"}, 404)

        def do_POST(self):
            if not self._gate():
                return
            if self.path.startswith("/api/torrent/"):
                return self._torrent("POST")
            if self.path.startswith("/api/p2p/"):
                return self._p2p("POST")
            if self.path.startswith("/api/app"):
                return self._app("POST")
            if self.path.startswith("/api/cast/"):
                return self._cast("POST")
            if self.path.startswith("/api/summarise"):
                n = int(self.headers.get("Content-Length") or 0)
                b = json.loads(self.rfile.read(min(n, 400_000)) or b"{}") if n else {}
                return self._json(reader.summarise(str(b.get("text", "")), int(b.get("n") or 5)), 200)
            if self.path.startswith("/api/stremio/") and media:
                n = int(self.headers.get("Content-Length") or 0)
                p_ = urllib.parse.urlparse(self.path)
                return media.stremio_proxy(self, "POST", p_.path[len("/api/stremio/"):], p_.query, self.rfile.read(min(n, 1 << 20)) if n else b"{}")
            path = urllib.parse.urlparse(self.path)
            m = re.fullmatch(r"/auth/(kick|twitch|youtube)/logout", path.path)
            if m and accounts and not live.demo:
                accounts.logout(m.group(1))
                return self._json({"ok": True}, 200)
            return self._json({"error": "not found"}, 404)

        def do_GET(self):
            if not self._gate():
                return
            if self.path.startswith("/api/torrent/"):
                return self._torrent("GET")
            if self.path.startswith("/api/p2p/"):
                return self._p2p("GET")
            if self.path.startswith("/api/app"):
                return self._app("GET")
            if self.path.startswith("/api/credits?"):
                if not credits or not FLAGS.get("credits", True):
                    return self._json({"error": "Film credits are switched off"}, 503)
                qs = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
                try:
                    return self._json(credits.credits((qs.get("imdb") or [""])[0]), 200)
                except ValueError as e:
                    return self._json({"error": str(e)}, 400)
                except Exception as e:
                    return self._json({"error": f"Wikidata didn't answer ({e.__class__.__name__})"}, 502)
            if self.path.startswith(("/api/podcasts", "/api/feed", "/api/books", "/api/book?", "/api/archive")):
                if not listen:
                    return self._json({"error": "listen.py is missing. Copy every file from the latest zip, then restart."}, 500)
                u = urllib.parse.urlparse(self.path)
                qs = urllib.parse.parse_qs(u.query)
                g = lambda k: (qs.get(k) or [""])[0]
                try:
                    if u.path == "/api/podcasts":
                        return self._json(listen.podcast_search(g("q"), g("cc") or "AU") if g("q") else listen.podcast_top(g("cc") or "AU", g("genre")), 200)
                    if u.path == "/api/feed":
                        return self._json(listen.feed(g("u")), 200)
                    if u.path == "/api/feeds":
                        return self._json(listen.feeds(qs.get("u") or []), 200)
                    if u.path == "/api/books":
                        return self._json(listen.books(g("q"), g("genre")), 200)
                    if u.path == "/api/book":
                        return self._json(listen.book(g("id")), 200)
                    if u.path == "/api/archive/search":
                        return self._json(listen.archive_search(g("q"), g("type"), g("page") or 1, g("sort"), g("coll")), 200)
                    if u.path == "/api/archive/item":
                        return self._json(listen.archive_item(g("id")), 200)
                    if u.path == "/api/archive/wayback":
                        return self._json(listen.wayback(g("u")), 200)
                except Exception as e:
                    msg = str(e) if e.__class__.__name__ in ("Blocked", "ValueError") else f"Couldn't load that ({e.__class__.__name__})"
                    return self._json({"error": msg}, 502)
                return self._json({"error": "not found"}, 404)
            if self.path.startswith("/api/cast/"):
                return self._cast("GET")
            if self.path.startswith("/api/github/"):
                if not ghub:
                    return self._json({"error": "ghub.py is missing. Copy every file from the latest zip, then restart."}, 500)
                u = urllib.parse.urlparse(self.path)
                qs = urllib.parse.parse_qs(u.query)
                g = lambda k: (qs.get(k) or [""])[0]
                try:
                    if u.path == "/api/github/repos":
                        return self._json(ghub.repos(g("kind") or "trending", g("period") or "week", g("lang")), 200)
                    if u.path == "/api/github/search":
                        return self._json(ghub.search(g("q"), g("lang")), 200)
                    if u.path == "/api/github/rundown":
                        return self._json(ghub.rundown(g("name")), 200)
                except Exception as e:
                    return self._json({"error": str(e) if isinstance(e, ValueError) else f"Couldn't reach GitHub ({e.__class__.__name__})"}, 502)
                return self._json({"error": "not found"}, 404)
            if self.path.startswith("/api/binge"):
                if not binge or not FLAGS.get("binge", True):
                    return self._json({"error": "Binge is switched off (--no-binge)"}, 501)
                binge.DATA_DIR = DATA_DIR
                try:
                    if self.path.startswith("/api/binge/now"):
                        room = (urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query).get("room") or [""])[0]
                        return self._json(binge.now(room), 200)
                    return self._json(binge.rooms(force="force=1" in self.path), 200)
                except ValueError as e:
                    print(f"binge: {e}", file=sys.stderr)
                    return self._json({"error": str(e)}, 404)
                except Exception as e:
                    print(f"binge: {e!r}", file=sys.stderr)
                    return self._json({"error": f"Couldn't reach CyTube ({e.__class__.__name__}: {str(e)[:120]})"}, 502)
            if self.path.startswith("/api/ask"):
                if not ask:
                    return self._json({"error": "ask.py is missing. Copy every file from the latest zip, then restart."}, 500)
                q_ = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
                try:
                    return self._json(ask.ask((q_.get("q") or [""])[0], (q_.get("from") or [""])[0][:4], (q_.get("to") or [""])[0][:4], (q_.get("page") or ["0"])[0][:3]), 200)
                except ValueError as e:
                    return self._json({"error": str(e)}, 400)
                except Exception as e:
                    print(f"ask: {e!r}", file=sys.stderr)
                    return self._json({"error": f"Couldn't search ({e.__class__.__name__})"}, 502)
            if self.path.startswith("/api/weather"):
                if not weather or not FLAGS.get("weather", True):
                    return self._json({"error": "Weather is switched off (--no-weather)"}, 501)
                u = urllib.parse.urlparse(self.path)
                q_ = urllib.parse.parse_qs(u.query)
                g = lambda k: (q_.get(k) or [""])[0]
                try:
                    if u.path == "/api/weather":
                        return self._json(weather.forecast(g("lat"), g("lon")), 200)
                    if u.path == "/api/weather/places":
                        return self._json(weather.places(g("q")), 200)
                except ValueError as e:
                    return self._json({"error": str(e) or "Bad place"}, 400)
                except Exception as e:
                    return self._json({"error": f"Couldn't reach the weather service ({e.__class__.__name__})"}, 502)
                return self._json({"error": "not found"}, 404)
            if self.path.startswith(("/api/news", "/api/quotes")):
                if not news or os.environ.get("KHA_NO_NEWS"):
                    return self._json({"error": "News is switched off (--no-news)"}, 501)
                u = urllib.parse.urlparse(self.path)
                if u.path == "/api/news":
                    return self._json(news.headlines(), 200)
                if u.path == "/api/quotes":
                    s_ = (urllib.parse.parse_qs(u.query).get("s") or [""])[0]
                    return self._json(news.quotes([x for x in s_.split(",") if x] or None), 200)
                return self._json({"error": "not found"}, 404)
            if self.path.startswith("/api/stremio/") and media:
                p_ = urllib.parse.urlparse(self.path)
                return media.stremio_proxy(self, "GET", p_.path[len("/api/stremio/"):], p_.query)
            path = urllib.parse.urlparse(self.path)
            m = re.fullmatch(r"/auth/(kick|twitch|youtube)/(login|callback)", path.path)
            if m:
                p, step = m.groups()
                label = PROVIDERS[p]["label"]
                if live.demo or not accounts:
                    return self._page("Sign-in is off in demo mode", "Run KHA INFOTECH PORTAL without --demo to sign in.", 400)
                if not accounts.available(p):
                    need = " and ".join(PROVIDERS[p]["env"])
                    return self._page(f"{label} sign-in isn't set up", f"Add {need} to keys.env, then restart KHA INFOTECH PORTAL.", 400)
                if step == "login":
                    return self._redirect(accounts.login_url(p))
                qs = urllib.parse.parse_qs(path.query or "")
                if qs.get("error"):
                    return self._page(f"{label} sign-in was cancelled", qs.get("error_description", qs["error"])[0], 400)
                try:
                    accounts.callback(p, qs.get("code", [""])[0], qs.get("state", [""])[0])
                except urllib.error.HTTPError as e:
                    detail = e.read().decode("utf-8", "replace")[:300]
                    return self._page(f"{label} sign-in failed", f"{e.code} {e.reason}. {detail}", 502)
                except Exception as e:
                    return self._page(f"{label} sign-in failed", str(e), 502)
                return self._redirect("/?signedin=" + p)
            if path.path == "/api/me":
                if live.demo or not accounts:
                    return self._json({"demo": True}, 200)
                return self._json(accounts.me(), 200)
            if path.path == "/api/follows":
                if live.demo or not accounts:
                    return self._json({"demo": True, "follows": []}, 200)
                out, notes = [], []
                for p in ("twitch", "youtube"):
                    if accounts.data.get(p):
                        try:
                            out += accounts.follows(p)
                        except Exception as e:
                            notes.append(f"{PROVIDERS[p]['label']}: {e}")
                return self._json({"follows": out, "notes": notes}, 200)
            if path.path.startswith("/api/channel/"):
                slug = urllib.parse.unquote(path.path[len("/api/channel/"):]).strip("/")
                if not re.fullmatch(r"[A-Za-z0-9_.@\-]{1,100}", slug):
                    return self._json({"error": "bad channel name"}, 400)
                try:
                    return self._json(profiles.get(slug), 200)
                except Exception as e:
                    return self._json({"error": str(e)}, 502)
            if path.path == "/api/read":
                qs = urllib.parse.parse_qs(path.query or "")
                url, q = qs.get("url", [""])[0].strip()[:2000], qs.get("q", [""])[0].strip()[:200]
                if q and not url:
                    url = reader.search_url(q)
                if not url:
                    return self._json({"error": "No address."}, 400)
                try:
                    return self._json(reader.read(url), 200)
                except reader.Blocked as e:
                    return self._json({"error": str(e), "url": url}, 200)
                except Exception as e:
                    return self._json({"error": f"Couldn't open that page ({e}).", "url": url}, 200)
            if path.path == "/api/diag":
                return self._json(diagnose(live), 200)
            if path.path in ("/api/yt/resolve", "/api/yt/feeds", "/api/kickchat", "/api/kickchat/key") and \
                    not (ytfeed if path.path.startswith("/api/yt") else kickchat):
                missing = "ytfeed.py" if path.path.startswith("/api/yt") else "kickchat.py"
                return self._json({"error": f"{missing} is missing from the KHA INFOTECH PORTAL folder. Copy every file from the latest zip, then restart."}, 500)
            if path.path.startswith(("/api/radio", "/api/tv", "/api/relay", "/api/addon")):
                if not media:
                    return self._json({"error": "media.py is missing from the KHA INFOTECH PORTAL folder. Copy every file from the latest zip, then restart."}, 500)
                qs = urllib.parse.parse_qs(path.query or "")
                one = lambda k, n=200: qs.get(k, [""])[0][:n]
                if path.path == "/api/relay":
                    return media.relay(self, qs)
                if path.path == "/api/relay/sign":   # same-origin copy of an audio link, so the visualiser can read its real frequencies
                    u_ = one("u", 4000); pu = urllib.parse.urlparse(u_)
                    if pu.scheme not in ("http", "https") or not pu.hostname:
                        return self._json({"error": "Not a web link"}, 400)
                    return self._json({"url": media.proxy_url(u_)}, 200)
                try:
                    if path.path == "/api/radio":
                        return self._json({"stations": media.radio_search(one("q"), one("cc", 2), one("tag", 60), one("limit", 4) or 120)}, 200)
                    if path.path == "/api/radio/globe":
                        return self._json({"rows": media.radio_globe_compact()}, 200)
                    if path.path == "/api/radio/click":
                        threading.Thread(target=media.radio_click, args=(one("id", 60),), daemon=True).start()
                        return self._json({"ok": True}, 200)
                    if path.path == "/api/tv":
                        return self._json(media.tv_search(one("q"), one("cc", 2), one("cat", 40), one("limit", 4) or 200), 200)
                    if path.path == "/api/addon":
                        try:
                            return self._json(media.addon_get(qs.get("url", [""])[0][:2000]), 200)
                        except ValueError as e:
                            return self._json({"error": str(e)}, 400)
                        except urllib.error.HTTPError as e:
                            return self._json({"error": f"The add-on answered {e.code}"}, 502)
                        except Exception as e:
                            return self._json({"error": f"Couldn't reach the add-on ({e.__class__.__name__})"}, 502)
                    if path.path == "/api/tv/countries":
                        return self._json(media.tv_countries(), 200)
                except Exception as e:
                    return self._json({"error": f"Couldn't reach the {'radio' if 'radio' in path.path else 'TV'} directory: {e}"}, 502)
                return self._json({"error": "unknown"}, 404)
            if path.path in ("/api/yt/resolve", "/api/yt/feeds"):
                qs = urllib.parse.parse_qs(path.query or "")
                oo = getattr(profiles, "official_only", False)
                try:
                    if path.path == "/api/yt/resolve":
                        q = qs.get("q", [""])[0][:300]
                        if live.demo:
                            h = hashlib.sha1(q.encode()).hexdigest()
                            return self._json({"id": "UCdemo" + h[:18], "title": q.strip().lstrip("@").split("/")[-1] or "Demo", "avatar": None}, 200)
                        return self._json(ytfeed.resolve(q, oo), 200)
                    ids = [i for i in qs.get("ids", [""])[0].split(",") if re.fullmatch(r"UC[A-Za-z0-9_-]{22}", i)]
                    return self._json({"channels": ytfeed.demo_feeds(ids) if live.demo else ytfeed.feeds(ids, oo), "demo": live.demo}, 200)
                except ValueError as e:
                    return self._json({"error": str(e)}, 400)
                except Exception as e:
                    return self._json({"error": f"YouTube didn't answer ({e})"}, 502)
            if path.path == "/api/kickchat/key":
                key, cluster, source = kickchat.pusher_key()
                return self._json({"key": key, "cluster": cluster, "source": source}, 200)
            if path.path == "/api/kickchat":
                room = urllib.parse.parse_qs(path.query or "").get("room", [""])[0]
                if not room.isdigit() or live.demo:
                    return self._json({"error": "bad room"}, 400)
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.send_header("Cache-Control", "no-store")
                self.end_headers()

                def emit(ev):
                    self.wfile.write(b"data: " + json.dumps(ev).encode() + b"\n\n")
                    self.wfile.flush()
                try:
                    emit({"event": "relay:open"})
                    kickchat.relay(room, emit)
                except Exception:
                    pass                      # the browser closed the tab, or Kick went away
                return
            if path.path == "/api/status":
                ks = urllib.parse.parse_qs(path.query or "").get("keys", [""])[0]
                try:
                    return self._json(status(live, [k.strip() for k in ks.split(",") if k.strip()]), 200)
                except Exception as e:
                    return self._json({"error": str(e), "streams": []}, 200)
            if path.path == "/api/lookup":
                q = urllib.parse.parse_qs(path.query or "").get("q", [""])[0].strip()[:60]
                if len(q) < 2:
                    return self._json({"error": "Type at least 2 letters."}, 400)
                try:
                    return self._json(lookup(live, q), 200)
                except Exception as e:
                    return self._json({"error": str(e)}, 502)
            if path.path == "/api/youtube":
                q = urllib.parse.parse_qs(path.query or "").get("q", [""])[0].strip()
                if live.demo:
                    return self._json(demo_youtube(q), 200)
                if not live.youtube:
                    return self._json({"error": "Add a YOUTUBE_API_KEY to show YouTube channels here."}, 200)
                if not q:
                    return self._json({"error": "no channel"}, 400)
                try:
                    hit = youtube_cache.get(q)
                    if not hit or time.time() - hit[0] > 1800:
                        hit = (time.time(), live.youtube.channel(q))
                        youtube_cache[q] = hit
                    return self._json(hit[1] or {"error": "No YouTube channel found for " + q}, 200)
                except Exception as e:
                    return self._json({"error": str(e)}, 502)
            if path.path == "/api/streams":
                force = "refresh=1" in (path.query or "")
                vl = urllib.parse.parse_qs(path.query or "").get("vl", [""])[0]
                if vl and live.vaughn and not live.demo:
                    before = len(live.vaughn.names)
                    live.vaughn.watch([n.strip() for n in vl.split(",")][:100])
                    force = force or len(live.vaughn.names) > before
                try:
                    payload, code = live.snapshot(force=force), 200
                except urllib.error.HTTPError as e:
                    payload, code = {"error": f"Kick API error {e.code}: {e.reason}. "
                                     "Check your client id and secret."}, 502
                except Exception as e:
                    payload, code = {"error": str(e)}, 502
                body = json.dumps(payload).encode()
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Cache-Control", "no-store")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            return super().do_GET()

    return Handler


def load_keys_file(path=None):
    """Read KEY=VALUE lines from keys.env next to this file, without overriding real env vars."""
    path = path or _data("keys.env")
    try:
        with open(path, encoding="utf-8-sig") as fh:
            for line in fh:
                line = line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                k, v = line.split("=", 1)
                k, v = k.strip(), v.strip().strip('"').strip("'")
                if k and v and not os.environ.get(k):
                    os.environ[k] = v
    except OSError:
        pass


KEY_NAMES = ("ANTHROPIC_API_KEY", "KICK_CLIENT_ID", "KICK_CLIENT_SECRET", "TWITCH_CLIENT_ID", "TWITCH_CLIENT_SECRET", "YOUTUBE_API_KEY",
             "GOOGLE_CLIENT_ID", "GOOGLE_CLIENT_SECRET", "TROVO_CLIENT_ID", "VAUGHN_CHANNELS")
SETUP = {"needed": False}
_UPD = {"t": 0, "d": None}


def save_keys(vals):
    """Merge keys into keys.env in your data folder (only on this computer)."""
    path = _data("keys.env")
    lines, seen = [], set()
    try:
        with open(path, encoding="utf-8-sig") as fh:
            for line in fh:
                k = line.split("=", 1)[0].strip()
                if k in vals:
                    seen.add(k)
                    if vals[k]:
                        lines.append(f"{k}={vals[k]}\n")
                else:
                    lines.append(line if line.endswith("\n") else line + "\n")
    except OSError:
        pass
    lines += [f"{k}={v}\n" for k, v in vals.items() if k not in seen and v]
    with open(path + ".tmp", "w", encoding="utf-8") as fh:
        fh.writelines(lines)
    os.replace(path + ".tmp", path)
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass
    for k, v in vals.items():
        if v:
            os.environ[k] = v


def stop_children():
    """Stop helper programs (Tor) before the portal quits, so they don't keep files busy or linger."""
    try:
        t = CHAT and getattr(CHAT, "tor", None)
        if t and t.poll() is None:
            t.terminate()
            t.wait(5)
    except Exception:
        pass


def phone_info(phone_key, port):
    """The link (and a QR code of it) a phone on the same Wi-Fi opens. The QR code is made here; nothing is sent anywhere."""
    out = {"on": bool(phone_key), "saved": os.path.exists(_data("phone.on")), "url": "", "svg": ""}
    if not phone_key:
        return out
    out["url"] = f"http://{lan_ip()}:{port}/?key={phone_key}"
    try:
        import io
        import segno
        buf = io.BytesIO()
        segno.make(out["url"], error="m").save(buf, kind="svg", scale=6, border=2, dark="#000", light="#fff", xmldecl=False, svgns=True)
        out["svg"] = buf.getvalue().decode()
    except Exception as e:
        print(f"phone: no QR code ({e.__class__.__name__})", file=sys.stderr)
    return out


def restart_soon(delay=0.8):
    """Start a fresh copy of the portal and quit this one (used after saving keys)."""
    import subprocess

    def go():
        time.sleep(delay)
        args = [sys.executable] + (sys.argv[1:] if FROZEN else [os.path.abspath(sys.argv[0])] + sys.argv[1:])
        flags = 0x00000008 if sys.platform == "win32" else 0  # DETACHED_PROCESS
        stop_children()
        subprocess.Popen(args, close_fds=True, creationflags=flags, env={**os.environ, "KHA_RESTARTED": "1"})
        os._exit(0)
    threading.Thread(target=go, daemon=True).start()


def _vt(v):
    return tuple(int(x) for x in re.findall(r"\d+", v or "0")[:3]) or (0,)


STORE_PARTS = [  # what the portal keeps on this computer, and what can safely be cleared
    ("torrents", "Torrent downloads", "torrent-cache", "Videos streamed from torrents, kept so they play again without downloading. The oldest go first if the drive gets low on space."),
    ("caches", "Radio and TV lists", ("radio-globe.json", "tv-cache.json", "seen.json"), "Station and channel lists, fetched again when needed."),
    ("logs", "Logs", ("app.log",), "What the app printed while running. Useful when something breaks."),
    ("shield", "Shield counts", ("shield.json",), "How many ads and trackers were stopped (host names only)."),
]


def _size(p):
    if os.path.isfile(p):
        return os.path.getsize(p)
    tot = 0
    for d, _, fs in os.walk(p):
        for f in fs:
            try:
                tot += os.path.getsize(os.path.join(d, f))
            except OSError:
                pass
    return tot


def storage_report():
    out = []
    for key, label, names, note in STORE_PARTS:
        names = (names,) if isinstance(names, str) else names
        paths_ = [_part_path(key, n) for n in names]
        out.append({"key": key, "label": label, "note": note, "bytes": sum(_size(x) for x in paths_ if os.path.exists(x)),
                    "path": next((x for x in paths_ if os.path.exists(x)), paths_[0] if paths_ else "")})
    keep = sum(_size(_data(n)) for n in os.listdir(DATA_DIR) if n.startswith("chat") or n in ("accounts.json", "keys.env", "phone.key")) if FROZEN or os.path.isdir(DATA_DIR) else 0
    import shutil as _sh
    try:
        free = _sh.disk_usage(DATA_DIR).free
    except OSError:
        free = None
    return {"parts": out, "kept": keep, "folder": DATA_DIR, "free": free, "cache": _part_path("torrents", "torrent-cache"),
            "cacheCustom": _part_path("torrents", "torrent-cache") != _data("torrent-cache")}


def _part_path(key, name):
    if key == "torrents" and torrent:
        return torrent.CACHE
    return _data(name)


def open_folder(path):
    """Show a file or folder in Explorer or Finder."""
    import subprocess
    if not path or not os.path.exists(path):
        path = os.path.dirname(path) if path and os.path.exists(os.path.dirname(path)) else DATA_DIR
    if sys.platform == "win32":
        subprocess.Popen(["explorer", "/select,", path] if os.path.isfile(path) else ["explorer", path])
    elif sys.platform == "darwin":
        subprocess.Popen(["open", "-R", path] if os.path.isfile(path) else ["open", path])
    else:
        subprocess.Popen(["xdg-open", path if os.path.isdir(path) else os.path.dirname(path)])


def set_cache_location(folder):
    """Move torrent downloads to a folder you pick (a subfolder is made there), or back to the data folder with ""."""
    folder = (folder or "").strip()
    f = _data("cache-location.txt")
    if not folder:
        if os.path.exists(f):
            os.remove(f)
        return ""
    folder = os.path.abspath(os.path.expanduser(folder))
    if not os.path.isdir(folder):
        raise ValueError("That folder doesn't exist")
    test = os.path.join(folder, ".kha-write-test")
    try:
        open(test, "w").close()
        os.remove(test)
    except OSError:
        raise ValueError("The portal can't write to that folder")
    with open(f, "w", encoding="utf-8") as fh:
        fh.write(folder)
    return os.path.join(folder, torrent.CACHE_SUB if torrent else "KHA torrent cache")


def storage_clear(what):
    import shutil as _sh
    freed = 0
    for key, _, names, _ in STORE_PARTS:
        if what not in (key, "all") or (what == "all" and key == "shield"):
            continue
        if key == "torrents" and torrent:
            try:
                freed += _size(_data("torrent-cache"))
                torrent.clear_all()
            except Exception:
                pass
            continue
        if key == "shield" and shield:
            freed += _size(_data("shield.json")) if os.path.exists(_data("shield.json")) else 0
            shield.reset()
            continue
        for n in ((names,) if isinstance(names, str) else names):
            p = _data(n)
            if not os.path.exists(p):
                continue
            freed += _size(p)
            try:
                if key == "logs":
                    open(p, "w").close()   # the app may still be writing to it
                elif os.path.isdir(p):
                    _sh.rmtree(p, ignore_errors=True)
                else:
                    os.remove(p)
            except OSError:
                pass
    return freed


def check_update(force=False):
    """Ask GitHub for the latest published release. Cached for 3 hours. Switch off with --no-update-check."""
    if os.environ.get("KHA_NO_UPDATE_CHECK"):
        return {"ok": False, "current": __version__, "error": "Update checks are switched off"}
    if not force and _UPD["d"] and time.time() - _UPD["t"] < 3 * 3600:
        return _UPD["d"]
    url = f"https://api.github.com/repos/{GITHUB_REPO}/releases/latest"
    try:
        req = urllib.request.Request(url, headers={"Accept": "application/vnd.github+json", "User-Agent": f"KHA-Infotech-Portal/{__version__}"})
        with urllib.request.urlopen(req, timeout=12) as r:
            j = json.load(r)
        latest = str(j.get("tag_name", "")).lstrip("vV")
        import platform
        intel = sys.platform == "darwin" and platform.machine() == "x86_64"
        want = "windows" if sys.platform == "win32" else "mac-intel" if intel else "mac" if sys.platform == "darwin" else "linux"
        names = [(x.get("name", "").lower(), x.get("browser_download_url")) for x in j.get("assets", [])]
        asset = next((u for n, u in names if want in n and (intel or "intel" not in n)), None)
        d = {"ok": True, "current": __version__, "latest": latest, "newer": _vt(latest) > _vt(__version__), "name": j.get("name") or f"v{latest}",
             "notes": (j.get("body") or "")[:3000], "url": j.get("html_url"), "download": asset or j.get("html_url"), "published": j.get("published_at")}
    except urllib.error.HTTPError as e:
        d = {"ok": False, "current": __version__, "error": "No release published yet (or the repository is private)" if e.code == 404 else f"GitHub answered {e.code}"}
    except Exception as e:
        d = {"ok": False, "current": __version__, "error": f"Couldn't reach GitHub ({e.__class__.__name__})"}
    _UPD.update(t=time.time(), d=d)
    return d


def main(argv=None):
    load_keys_file()
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--port", type=int, default=8787)
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--phone", action="store_true",
                    help="let phones and tablets on your Wi-Fi open KHA INFOTECH PORTAL (they need the key link it prints)")
    ap.add_argument("--demo", action="store_true", help="use sample data, no credentials")
    ap.add_argument("--no-picarto", action="store_true", help=argparse.SUPPRESS)  # Picarto was removed; kept so old shortcuts still start
    ap.add_argument("--no-tiktok", action="store_true", help="don't check TikTok LIVE for the TikTok names you add")
    ap.add_argument("--official-only", action="store_true",
                    help="never read kick.com channel pages; socials then come only from channel descriptions")
    ap.add_argument("--no-p2p", action="store_true", help="switch off the peer-to-peer portal chat")
    ap.add_argument("--chat-port", type=int, default=int(os.environ.get("CHAT_PORT") or 6883), help="port for the portal chat (default 6883)")
    ap.add_argument("--no-torrents", action="store_true", help="switch off the built-in torrent engine in Networks")
    ap.add_argument("--no-update-check", action="store_true", help="don't check GitHub for new versions")
    ap.add_argument("--no-news", action="store_true", help="don't fetch headlines and prices for the new-tab page")
    ap.add_argument("--no-shield", action="store_true", help="switch off the ad and tracker shield")
    ap.add_argument("--no-binge", action="store_true", help="switch off Binge (the CyTube room list)")
    ap.add_argument("--no-weather", action="store_true", help="don't fetch the weather for the top bar")
    ap.add_argument("--no-credits", action="store_true", help="don't look up who made a film (Wikidata)")
    ap.add_argument("--no-meet", action="store_true", help="don't use the public board (over Tor) that lets portals find each other")
    ap.add_argument("--no-cast", action="store_true", help="switch off Cast to TV (no scanning your home network)")
    args = ap.parse_args(argv)
    if os.path.exists(_data("phone.on")):  # switched on in Options → Phone access
        args.phone = True
    if args.no_shield:
        os.environ["KHA_NO_SHIELD"] = "1"
        if shield:
            shield.OFF = True
    FLAGS.update(news=not args.no_news, update_check=not args.no_update_check, torrents=not args.no_torrents, p2p=not args.no_p2p,
                 tiktok=not (args.no_tiktok or args.official_only), official_only=args.official_only, shield=not args.no_shield, phone=args.phone,
                 cast=bool(cast) and not args.no_cast, weather=bool(weather) and not args.no_weather, binge=bool(binge) and not args.no_binge, credits=not args.no_credits)
    if cast:
        cast.PORTAL_PORT = args.port
    if args.no_meet:
        os.environ["KHA_NO_MEET"] = "1"
    if args.no_news:
        os.environ["KHA_NO_NEWS"] = "1"
    if args.no_update_check:
        os.environ["KHA_NO_UPDATE_CHECK"] = "1"
    if args.no_torrents:
        os.environ["KS_NO_TORRENTS"] = "1"
    global CHAT
    if p2pchat and not args.no_p2p:
        CHAT = p2pchat.Node(DATA_DIR, args.chat_port)
        threading.Thread(target=CHAT.auto_login, daemon=True).start()  # "keep me signed in"

    client = twitch = youtube = trovo = vaughn = tiktok = None
    if not args.demo:
        env = os.environ.get
        if env("KICK_CLIENT_ID") and env("KICK_CLIENT_SECRET"):
            client = KickClient(env("KICK_CLIENT_ID"), env("KICK_CLIENT_SECRET"))
        if env("TWITCH_CLIENT_ID") and env("TWITCH_CLIENT_SECRET"):
            twitch = TwitchClient(env("TWITCH_CLIENT_ID"), env("TWITCH_CLIENT_SECRET"))
        if env("TROVO_CLIENT_ID"):
            trovo = TrovoClient(env("TROVO_CLIENT_ID"))
        vaughn = VaughnClient([n.strip() for n in env("VAUGHN_CHANNELS", "").split(",") if n.strip()])
        if not (args.no_tiktok or args.official_only):
            tiktok = TikTokClient()
        if env("YOUTUBE_API_KEY"):
            regions = [r.strip().upper() for r in env("YOUTUBE_REGIONS", "").split(",") if r.strip()]
            youtube = YouTubeClient(env("YOUTUBE_API_KEY"), regions)
        if not (client or twitch or youtube or trovo):
            print("No platform keys yet: starting with sample data. Add your keys in the window that opens "
                  "(or in keys.env in " + DATA_DIR + ").", flush=True)
            SETUP["needed"] = True
            args.demo = True
        print("Platforms:", ", ".join(p for p, c in (("Kick", client), ("Twitch", twitch), ("YouTube", youtube), ("Trovo", trovo),
                                                      ("Vaughn Live (starred channels)", vaughn),
                                                      ("TikTok LIVE (names you add, unofficial)", tiktok)) if c))

    live = LiveData(client, demo=args.demo, twitch=twitch, youtube=youtube, trovo=trovo, vaughn=vaughn)
    live.tiktok = tiktok
    accounts = None if args.demo else Accounts(args.port)
    profiles = Profiles(client, demo=args.demo, official_only=args.official_only, twitch=twitch, youtube=youtube,
                        trovo=trovo, vaughn=vaughn)
    profiles.tiktok = tiktok
    phone_key = None
    if args.phone:
        import secrets
        args.host = "0.0.0.0"
        kf = _data("phone.key")
        try:
            phone_key = open(kf).read().strip()
        except OSError:
            phone_key = ""
        if len(phone_key) < 12:
            phone_key = secrets.token_urlsafe(9)
            with open(kf, "w") as f:
                f.write(phone_key)
    srv, err = None, None
    for _ in range(8 if os.environ.get("KHA_RESTARTED") else 1):  # after a restart the old copy may still hold the port briefly
        try:
            srv = ThreadingHTTPServer((args.host, args.port), make_handler(live, profiles, accounts, phone_key))
            break
        except OSError as e:
            err = e
            time.sleep(0.5)
    if srv is None:
        e = err
        raise SystemExit(f"Can't start on port {args.port}: {e}\n"
                         "KHA INFOTECH PORTAL may already be running (close the other black window), or try --port 8788.")
    mode = "DEMO data" if args.demo else "live Kick data"
    print(f"KHA INFOTECH PORTAL ({mode}) on http://localhost:{args.port}  (Ctrl+C to stop)")
    if phone_key:
        ip = lan_ip()
        print("\n  ON YOUR PHONE (same Wi-Fi), open:\n"
              f"     http://{ip}:{args.port}/?key={phone_key}\n"
              "  If Windows asks, tick 'Private networks' and click Allow.\n"
              "  Keep this link to yourself: anyone on your Wi-Fi with it can use KHA INFOTECH PORTAL.\n", flush=True)
    if not args.demo:
        def startup_check():
            try:
                lines = [f"  [{'OK' if c['ok'] else '!!'}] {c['name']}: {c['detail']}" + (f"\n       -> {c['fix']}" if c["fix"] else "")
                         for c in diagnose(live)["checks"]]
                print("Connection check:\n" + "\n".join(lines), flush=True)
            except Exception as e:
                print("  (connection check failed:", e, ")")
        threading.Thread(target=startup_check, daemon=True).start()
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
