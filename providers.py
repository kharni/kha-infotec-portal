"""Twitch and YouTube sources for KHA INFOTEC PORTAL.

Each is optional and switched on by its own credentials:

    TWITCH_CLIENT_ID / TWITCH_CLIENT_SECRET   (dev.twitch.tv/console, free)
    YOUTUBE_API_KEY                           (Google Cloud console, YouTube Data API v3)

All streams come out in the same shape as Kick's, with `platform`, `name`
(the channel's own handle), `key` (unique across platforms) and `url`.
"""
import json
import re
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

from locations import COUNTRIES, infer_location, language_name

UA = "kickscope/1.0"

YT_CATEGORIES = {
    "1": "Film & Animation", "2": "Autos & Vehicles", "10": "Music", "15": "Pets & Animals",
    "17": "Sports", "19": "Travel & Events", "20": "Gaming", "22": "People & Blogs",
    "23": "Comedy", "24": "Entertainment", "25": "News & Politics", "26": "Howto & Style",
    "27": "Education", "28": "Science & Technology", "29": "Nonprofits & Activism",
}


def _get_json(url, headers=None, data=None, method=None, timeout=20):
    req = urllib.request.Request(url, data=data, method=method,
                                 headers={"User-Agent": UA, "Accept": "application/json", **(headers or {})})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.load(r)


def _record(platform, name, key, url, title, viewers, started, lang_raw, category, tags,
            mature, thumb, avatar, extra=None, country_hint=None):
    loc = infer_location(title or "", tags or [], lang_raw or "")
    if country_hint and country_hint in COUNTRIES and loc["confidence"] in ("low", "unknown"):
        cname, region, _ = COUNTRIES[country_hint]
        loc.update(country=country_hint, country_name=cname, region=region, confidence="high",
                   source="channel's country setting")
    rec = {
        "platform": platform, "id": key, "key": key, "slug": key, "name": name, "url": url,
        "title": title or "", "viewers": int(viewers or 0), "started_at": started,
        "language": loc["language"], "language_name": language_name(loc["language"]),
        "category": category or "Uncategorised", "tags": tags or [], "mature": bool(mature),
        "thumbnail": thumb, "avatar": avatar, "country": loc["country"],
        "country_name": loc["country_name"], "region": loc["region"],
        "confidence": loc["confidence"], "location_source": loc["source"],
    }
    rec.update(extra or {})
    return rec


# ------------------------------------------------------------------ Twitch

class TwitchClient:
    TOKEN_URL = "https://id.twitch.tv/oauth2/token"
    API = "https://api.twitch.tv/helix"

    def __init__(self, client_id, client_secret):
        self.client_id, self.client_secret = client_id, client_secret
        self._token, self._exp, self._lock = None, 0, threading.Lock()

    def token(self):
        with self._lock:
            if self._token and time.time() < self._exp - 60:
                return self._token
            body = urllib.parse.urlencode({"client_id": self.client_id, "client_secret": self.client_secret,
                                           "grant_type": "client_credentials"}).encode()
            d = _get_json(self.TOKEN_URL, data=body, method="POST",
                          headers={"Content-Type": "application/x-www-form-urlencoded"})
            self._token, self._exp = d["access_token"], time.time() + int(d.get("expires_in", 3600))
            return self._token

    def get(self, path, params):
        url = self.API + path + "?" + urllib.parse.urlencode(params, doseq=True)
        for attempt in range(3):
            try:
                return _get_json(url, headers={"Client-Id": self.client_id, "Authorization": "Bearer " + self.token()})
            except urllib.error.HTTPError as e:
                if e.code == 401 and attempt < 2:
                    self._token = None
                    continue
                if e.code == 429 and attempt < 2:
                    time.sleep(2 + attempt * 2)
                    continue
                raise

    def sweep(self, languages, top_pages=5):
        seen, errors = {}, []
        cursor = None
        for _ in range(top_pages):
            try:
                d = self.get("/streams", {"first": 100, **({"after": cursor} if cursor else {})})
            except Exception as e:
                errors.append(f"twitch top: {e}")
                break
            for s in d.get("data", []):
                seen[s["user_login"]] = s
            cursor = (d.get("pagination") or {}).get("cursor")
            if not cursor:
                break
        for lang in languages:
            try:
                for s in self.get("/streams", {"first": 100, "language": lang}).get("data", []):
                    seen[s["user_login"]] = s
            except Exception as e:
                errors.append(f"twitch {lang}: {e}")
        return [twitch_record(s) for s in seen.values()], errors

    def profile(self, login):
        u = (self.get("/users", {"login": login}).get("data") or [{}])[0]
        return {"username": u.get("display_name") or login, "bio": u.get("description") or "",
                "avatar": u.get("profile_image_url"), "created": u.get("created_at"),
                "broadcaster_type": u.get("broadcaster_type")}


def twitch_search(client, q, first=10):
    out = []
    for c in client.get("/search/channels", {"query": q, "first": first}).get("data", []):
        login = c.get("broadcaster_login")
        if not login:
            continue
        out.append({"platform": "twitch", "key": login + "@tw", "name": login, "display": c.get("display_name") or login,
                    "url": f"https://www.twitch.tv/{login}", "avatar": c.get("thumbnail_url"), "live": bool(c.get("is_live")),
                    "title": c.get("title") or "", "category": c.get("game_name") or "", "language": c.get("broadcaster_language") or ""})
    return out


def twitch_record(s):
    login = s["user_login"]
    thumb = (s.get("thumbnail_url") or "").replace("{width}", "440").replace("{height}", "248") or None
    return _record("twitch", login, login + "@tw", f"https://www.twitch.tv/{login}", s.get("title"),
                   s.get("viewer_count"), s.get("started_at"), s.get("language"), s.get("game_name"),
                   s.get("tags") or [], False, thumb, None, {"display": s.get("user_name") or login})


# ------------------------------------------------------------------ YouTube

class YouTubeClient:
    """Live search costs one of the 100 daily search.list calls, so results
    are cached for `ttl` seconds (default 20 minutes = 72 searches a day)."""
    API = "https://www.googleapis.com/youtube/v3"

    def __init__(self, key, regions=None, ttl=1200):
        self.key, self.regions, self.ttl = key, regions or [""], ttl
        self._cache, self._at, self._i = [], 0, 0

    def get(self, path, params):
        return _get_json(self.API + path + "?" + urllib.parse.urlencode({**params, "key": self.key}, doseq=True))

    def sweep(self):
        if self._cache and time.time() - self._at < self.ttl:
            return self._cache, []
        region = self.regions[self._i % len(self.regions)]
        self._i += 1
        try:
            p = {"part": "snippet", "eventType": "live", "type": "video", "order": "viewCount", "maxResults": 50}
            if region:
                p["regionCode"] = region
            ids = [it["id"]["videoId"] for it in self.get("/search", p).get("items", [])]
            if not ids:
                return self._cache, []
            vids = self.get("/videos", {"part": "snippet,liveStreamingDetails", "id": ",".join(ids)}).get("items", [])
            chan_ids = list({v["snippet"]["channelId"] for v in vids})
            chans = {c["id"]: c for c in self.get("/channels", {"part": "snippet", "id": ",".join(chan_ids)}).get("items", [])}
            recs = []
            for v in vids:
                sn, live = v["snippet"], v.get("liveStreamingDetails") or {}
                if not live.get("concurrentViewers"):
                    continue
                ch = chans.get(sn["channelId"], {}).get("snippet", {})
                handle = (ch.get("customUrl") or sn["channelTitle"]).lstrip("@")
                recs.append(_record(
                    "youtube", handle, handle + "@yt", f"https://www.youtube.com/watch?v={v['id']}", sn.get("title"),
                    live.get("concurrentViewers"), live.get("actualStartTime"),
                    sn.get("defaultAudioLanguage") or sn.get("defaultLanguage") or "",
                    YT_CATEGORIES.get(sn.get("categoryId"), "YouTube"), (sn.get("tags") or [])[:8], False,
                    ((sn.get("thumbnails") or {}).get("medium") or {}).get("url"),
                    ((ch.get("thumbnails") or {}).get("default") or {}).get("url"),
                    {"video_id": v["id"], "channel_id": sn["channelId"], "display": sn.get("channelTitle")},
                    country_hint=ch.get("country")))
            # keep last sweep's streams from other regions that are still recent
            merged = {r["key"]: r for r in self._cache}
            merged.update({r["key"]: r for r in recs})
            self._cache, self._at = list(merged.values()), time.time()
            return self._cache, []
        except Exception as e:
            return self._cache, [f"youtube: {e}"]

    def channel(self, handle_or_id):
        q = handle_or_id.strip()
        p = {"part": "snippet,statistics,contentDetails"}
        if q.startswith("UC") and len(q) == 24:
            p["id"] = q
        else:
            p["forHandle"] = q if q.startswith("@") else "@" + q
        ch = (self.get("/channels", p).get("items") or [None])[0]
        if not ch:
            return None
        uploads = ch["contentDetails"]["relatedPlaylists"]["uploads"]
        items = self.get("/playlistItems", {"part": "snippet", "playlistId": uploads, "maxResults": 12}).get("items", [])
        sn = ch["snippet"]
        return {
            "channel": {"id": ch["id"], "title": sn.get("title"), "handle": sn.get("customUrl"),
                        "description": sn.get("description", ""), "country": sn.get("country"),
                        "subscribers": (ch.get("statistics") or {}).get("subscriberCount"),
                        "avatar": ((sn.get("thumbnails") or {}).get("default") or {}).get("url"),
                        "url": f"https://www.youtube.com/channel/{ch['id']}"},
            "videos": [{"id": i["snippet"]["resourceId"]["videoId"], "title": i["snippet"]["title"],
                        "published": i["snippet"]["publishedAt"],
                        "thumb": ((i["snippet"].get("thumbnails") or {}).get("medium") or {}).get("url")} for i in items],
        }


def youtube_find(yt, q):
    """Cheap lookup by @handle (1 quota unit). Returns a lookup result or None."""
    p = {"part": "snippet,statistics", "forHandle": q if q.startswith("@") else "@" + q}
    ch = (yt.get("/channels", p).get("items") or [None])[0]
    if not ch:
        return None
    sn = ch["snippet"]
    handle = (sn.get("customUrl") or q).lstrip("@")
    return {"platform": "youtube", "key": handle + "@yt", "name": handle, "display": sn.get("title") or handle,
            "url": f"https://www.youtube.com/@{handle}", "avatar": ((sn.get("thumbnails") or {}).get("default") or {}).get("url"),
            "live": None, "title": "", "category": "", "language": "",
            "followers": int((ch.get("statistics") or {}).get("subscriberCount") or 0) or None}


# ------------------------------------------------------------------ Trovo
class TrovoClient:
    """Trovo Open Platform: top live channels need only a Client-ID."""
    API = "https://open-api.trovo.live/openplatform"

    def __init__(self, client_id):
        self.client_id = client_id

    def post(self, path, body):
        return _get_json(self.API + path, data=json.dumps(body).encode(), method="POST",
                         headers={"Client-ID": self.client_id, "Content-Type": "application/json"})

    def sweep(self, pages=8):
        out, errors, token, cursor = {}, [], "", 0
        for _ in range(pages):
            try:
                d = self.post("/gettopchannels", {"limit": 100, "after": True, "token": token, "cursor": cursor})
            except Exception as e:
                errors.append(f"trovo: {e}")
                break
            for c in d.get("top_channels_lists", []) or []:
                if c.get("is_live") is False:
                    continue
                name = c.get("username") or c.get("nick_name") or str(c.get("channel_id"))
                out[name] = trovo_record(c)
            token, cursor = d.get("token") or "", d.get("cursor")
            if not token or cursor is None or (d.get("total_page") and cursor >= d["total_page"]):
                break
        return list(out.values()), errors

    def find(self, name):
        try:
            c = self.post("/channels/id", {"username": name})
        except Exception:
            return None
        if not c or not c.get("channel_id"):
            return None
        uname = c.get("username") or name
        return {"platform": "trovo", "key": uname + "@tr", "name": uname, "display": c.get("nick_name") or uname,
                "url": c.get("channel_url") or f"https://trovo.live/s/{uname}", "avatar": c.get("profile_pic"),
                "live": bool(c.get("is_live")), "title": c.get("live_title") or "", "category": c.get("category_name") or "",
                "followers": c.get("followers")}


def trovo_record(c):
    name = c.get("username") or c.get("nick_name") or str(c.get("channel_id"))
    started = c.get("stream_started_at")
    if started and str(started).isdigit():
        started = datetime.fromtimestamp(int(started), timezone.utc).isoformat()
    return _record("trovo", name, name + "@tr", c.get("channel_url") or f"https://trovo.live/s/{name}", c.get("title"),
                   c.get("current_viewers"), started, c.get("language_code"), c.get("category_name"), [],
                   c.get("audi_type") in ("CHANNEL_AUDIENCE_TYPE_EIGHTEENPLUS",), c.get("thumbnail"), c.get("profile_pic"),
                   {"display": c.get("nick_name") or name})


# ------------------------------------------------------------------ Picarto
class PicartoClient:
    """Picarto's public v1 API lists everyone online, no key needed."""
    API = "https://api.picarto.tv/api/v1"

    def sweep(self):
        try:
            d = _get_json(self.API + "/online?adult=true&gaming=true")
        except Exception as e:
            return [], [f"picarto: {e}"]
        out = []
        for c in d if isinstance(d, list) else []:
            name = c.get("name")
            if not name:
                continue
            cat = c.get("category")
            if isinstance(cat, list):
                cat = cat[0] if cat else None
            thumbs = c.get("thumbnails") or {}
            out.append(_record("picarto", name, name + "@pc", f"https://picarto.tv/{name}", c.get("title"),
                               c.get("viewers"), None, None, cat or "Creative", c.get("tags") or [], c.get("adult"),
                               thumbs.get("web") or thumbs.get("web_large"), c.get("avatar"), {"display": name}))
        return out, []

    def find(self, name):
        try:
            c = _get_json(self.API + "/channel/name/" + urllib.parse.quote(name))
        except Exception:
            return None
        if not c or not c.get("name"):
            return None
        return {"platform": "picarto", "key": c["name"] + "@pc", "name": c["name"], "display": c["name"],
                "url": f"https://picarto.tv/{c['name']}", "avatar": c.get("avatar"), "live": bool(c.get("online")),
                "title": c.get("title") or "", "category": (c.get("category") if isinstance(c.get("category"), str) else ""),
                "followers": c.get("followers")}


# ------------------------------------------------------------------ Vaughn Live
class VaughnClient:
    """Vaughn Live's API only answers for a named channel, so KHA INFOTEC PORTAL checks the
    channels you star, look up, or list in VAUGHN_CHANNELS."""
    API = "https://api.vaughnsoft.net/v1/stream/vl/"

    def __init__(self, names=()):
        self.names = {n.lower() for n in names if re.fullmatch(r"[A-Za-z0-9_]{2,40}", n)}

    def watch(self, names):
        for n in names:
            if re.fullmatch(r"[A-Za-z0-9_]{2,40}", n or "") and len(self.names) < 300:
                self.names.add(n.lower())

    def status(self, name):
        return _get_json(self.API + urllib.parse.quote(name))

    def sweep(self):
        out, errors = [], []

        def one(n):
            try:
                return n, self.status(n)
            except Exception as e:
                return n, e
        with ThreadPoolExecutor(max_workers=6) as pool:
            for n, d in pool.map(one, sorted(self.names)):
                if isinstance(d, Exception):
                    errors.append(f"vaughn {n}: {d}")
                    continue
                if str(d.get("live")).lower() in ("true", "1"):
                    out.append(vaughn_record(n, d))
        return out, errors

    def find(self, name):
        try:
            d = self.status(name)
        except Exception:
            return None
        if not isinstance(d, dict) or ("live" not in d and "viewers" not in d):
            return None
        live = str(d.get("live")).lower() in ("true", "1")
        return {"platform": "vaughn", "key": name.lower() + "@vl", "name": name.lower(), "display": name,
                "url": f"https://vaughn.live/{name.lower()}", "avatar": None, "live": live,
                "title": d.get("status") or "", "category": "", "followers": int(d.get("followers") or 0) or None}


def vaughn_record(name, d):
    return _record("vaughn", name, name + "@vl", f"https://vaughn.live/{name}", d.get("status") or "",
                   d.get("viewers"), None, None, "Vaughn Live", [], False, None, None, {"display": name})


# ------------------------------------------------------------------ TikTok
# TikTok has no public API for live streams and no list of who's live, so
# KHA INFOTEC PORTAL checks the TikTok usernames you add (Buddy List, Hive links,
# Worlds), one at a time, through the same web endpoint the TikTok site
# itself uses. It is unofficial: --official-only or --no-tiktok switch it off.

class TikTokClient:
    ROOM = "https://www.tiktok.com/api-live/user/room/"
    UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
          "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36")
    NAME = re.compile(r"[A-Za-z0-9_.]{2,24}")

    def __init__(self, min_gap=1.0):
        import http.cookiejar
        import threading
        self.jar = http.cookiejar.CookieJar()
        self.opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(self.jar))
        self.cache = {}            # name -> (time, result or None)
        self.lock = threading.Lock()
        self.min_gap, self.last = min_gap, 0.0
        self.warm = False
        self.blocked_until = 0.0

    def _open(self, url, accept="application/json"):
        import time as _t
        with self.lock:            # one request at a time, spaced out, to stay polite
            wait = self.last + self.min_gap - _t.time()
            if wait > 0:
                _t.sleep(wait)
            self.last = _t.time()
        req = urllib.request.Request(url, headers={"User-Agent": self.UA, "Accept": accept,
                                                   "Accept-Language": "en-US,en;q=0.9", "Referer": "https://www.tiktok.com/"})
        with self.opener.open(req, timeout=15) as r:
            return r.read().decode("utf-8", "replace")

    def _warm(self):
        if not self.warm:
            self.warm = True
            try:
                self._open("https://www.tiktok.com/", "text/html")   # picks up the ttwid cookie the API wants
            except Exception:
                pass

    def _room(self, name):
        self._warm()
        q = urllib.parse.urlencode({"aid": 1988, "app_name": "tiktok_web", "device_platform": "web_pc",
                                    "sourceType": 54, "uniqueId": name})
        body = self._open(self.ROOM + "?" + q)
        if body.strip():
            try:
                d = json.loads(body)
            except ValueError:
                d = None
            if isinstance(d, dict):
                if d.get("message") == "user_not_found":
                    return {"missing": True}
                if isinstance(d.get("data"), dict) and d["data"].get("user"):
                    return d["data"]
        # fallback: the public /live page carries the same data as JSON
        html = self._open(f"https://www.tiktok.com/@{urllib.parse.quote(name)}/live", "text/html")
        for sid in ("SIGI_STATE", "__UNIVERSAL_DATA_FOR_REHYDRATION__"):
            m = re.search(r'<script[^>]+id="%s"[^>]*>(.*?)</script>' % sid, html, re.S)
            if not m:
                continue
            try:
                j = json.loads(m.group(1))
            except ValueError:
                continue
            info = (j.get("LiveRoom") or {}).get("liveRoomUserInfo")
            if info is None:
                info = _dig(j, "liveRoomUserInfo")
            if isinstance(info, dict) and info.get("user"):
                return info
        raise RuntimeError("TikTok didn't answer (it may be limiting requests from this computer)")

    def find(self, name):
        import time as _t
        name = (name or "").strip().lstrip("@").lower()
        if not self.NAME.fullmatch(name):
            return None
        hit = self.cache.get(name)
        if hit and _t.time() - hit[0] < 120:
            return hit[1]
        if _t.time() < self.blocked_until:
            return hit[1] if hit else None
        try:
            d = self._room(name)
        except Exception:
            self.blocked_until = _t.time() + 120     # back off for a couple of minutes
            return hit[1] if hit else None
        r = None if d.get("missing") else tiktok_find_record(name, d)
        self.cache[name] = (_t.time(), r)
        return r


def _dig(o, key, depth=0):
    if depth > 6:
        return None
    if isinstance(o, dict):
        if key in o:
            return o[key]
        for v in o.values():
            r = _dig(v, key, depth + 1)
            if r is not None:
                return r
    return None


def tiktok_find_record(name, d):
    u, room = d.get("user") or {}, d.get("liveRoom") or {}
    status = room.get("status", u.get("status"))
    live = status == 2
    stats = room.get("liveRoomStats") or {}
    started = room.get("startTime")
    try:
        started = datetime.fromtimestamp(int(started), timezone.utc).isoformat() if started else None
    except (TypeError, ValueError):
        started = None
    return {"platform": "tiktok", "key": name + "@tt", "name": name, "display": u.get("nickname") or u.get("uniqueId") or name,
            "url": f"https://www.tiktok.com/@{name}/live", "avatar": u.get("avatarThumb") or u.get("avatarMedium"),
            "live": live, "title": room.get("title") or "", "category": "TikTok LIVE",
            "viewers": int(stats.get("userCount") or room.get("userCount") or 0) if live else 0,
            "followers": None, "started_at": started, "thumb": room.get("coverUrl"), "room_id": u.get("roomId")}


def tiktok_record(f):
    return _record("tiktok", f["name"], f["key"], f["url"], f.get("title"), f.get("viewers") or 0, f.get("started_at"), None,
                   "TikTok LIVE", [], False, f.get("thumb"), f.get("avatar"), {"display": f.get("display")})
