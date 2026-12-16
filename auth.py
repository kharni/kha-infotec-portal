"""Sign in with Kick, Twitch or YouTube (Google) from the local app.

Each sign-in is a normal OAuth "authorization code" flow. You approve
KHA INFOTECH PORTAL on the platform's own site, it sends you back to
http://localhost:<port>/auth/<platform>/callback, and the app keeps the
tokens in accounts.json next to this file, on your computer only.

What each sign-in brings in:
  Twitch  - everyone you follow (scope user:read:follows)
  YouTube - every channel you subscribe to (scope youtube.readonly)
  Kick    - your Kick name and picture. Kick's public API has no list of
            the channels you follow yet, so those can't be imported.
"""
import base64
import hashlib
import json
import os
import secrets
import threading
import time
import urllib.parse
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
from paths import data as _data
STORE = _data("accounts.json")

PROVIDERS = {
    "kick": {
        "label": "Kick",
        "authorize": "https://id.kick.com/oauth/authorize",
        "token": "https://id.kick.com/oauth/token",
        "scope": "user:read",
        "env": ("KICK_CLIENT_ID", "KICK_CLIENT_SECRET"),
        "pkce": True,
    },
    "twitch": {
        "label": "Twitch",
        "authorize": "https://id.twitch.tv/oauth2/authorize",
        "token": "https://id.twitch.tv/oauth2/token",
        "scope": "user:read:follows",
        "env": ("TWITCH_CLIENT_ID", "TWITCH_CLIENT_SECRET"),
        "pkce": False,
    },
    "youtube": {
        "label": "YouTube",
        "authorize": "https://accounts.google.com/o/oauth2/v2/auth",
        "token": "https://oauth2.googleapis.com/token",
        "scope": "https://www.googleapis.com/auth/youtube.readonly",
        "env": ("GOOGLE_CLIENT_ID", "GOOGLE_CLIENT_SECRET"),
        "pkce": True,
        "extra": {"access_type": "offline", "prompt": "consent"},
    },
}


def _post(url, fields):
    req = urllib.request.Request(url, data=urllib.parse.urlencode(fields).encode(), method="POST",
                                 headers={"Content-Type": "application/x-www-form-urlencoded", "Accept": "application/json"})
    with urllib.request.urlopen(req, timeout=20) as r:
        return json.load(r)


def _get(url, headers):
    req = urllib.request.Request(url, headers={"Accept": "application/json", **headers})
    with urllib.request.urlopen(req, timeout=20) as r:
        return json.load(r)


class Accounts:
    def __init__(self, port):
        self.port = port
        self._lock = threading.Lock()
        self._pending = {}   # state -> (provider, verifier, created)
        self._follow_cache = {}
        try:
            with open(STORE, encoding="utf-8") as fh:
                self.data = json.load(fh)
        except (OSError, ValueError):
            self.data = {}

    # ---- helpers
    def creds(self, p):
        a, b = PROVIDERS[p]["env"]
        return os.environ.get(a), os.environ.get(b)

    def available(self, p):
        cid, sec = self.creds(p)
        return bool(cid and sec)

    def redirect_uri(self, p, host=None):
        return f"http://localhost:{self.port}/auth/{p}/callback"

    def _save(self):
        tmp = STORE + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(self.data, fh)
        os.replace(tmp, STORE)

    # ---- flow
    def login_url(self, p):
        cfg = PROVIDERS[p]
        cid, _ = self.creds(p)
        state = secrets.token_urlsafe(24)
        params = {"response_type": "code", "client_id": cid, "redirect_uri": self.redirect_uri(p),
                  "scope": cfg["scope"], "state": state, **cfg.get("extra", {})}
        verifier = None
        if cfg["pkce"]:
            verifier = secrets.token_urlsafe(48)
            params["code_challenge"] = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
            params["code_challenge_method"] = "S256"
        with self._lock:
            now = time.time()
            self._pending = {k: v for k, v in self._pending.items() if now - v[2] < 600}
            self._pending[state] = (p, verifier, now)
        return cfg["authorize"] + "?" + urllib.parse.urlencode(params)

    def callback(self, p, code, state):
        with self._lock:
            pend = self._pending.pop(state or "", None)
        if not pend or pend[0] != p:
            raise ValueError("This sign-in link expired or didn't come from this app. Try again.")
        cid, sec = self.creds(p)
        fields = {"grant_type": "authorization_code", "code": code, "redirect_uri": self.redirect_uri(p),
                  "client_id": cid, "client_secret": sec}
        if pend[1]:
            fields["code_verifier"] = pend[1]
        tok = _post(PROVIDERS[p]["token"], fields)
        acct = {"access_token": tok["access_token"], "refresh_token": tok.get("refresh_token"),
                "expires": time.time() + int(tok.get("expires_in") or 3600)}
        with self._lock:
            self.data[p] = acct
        acct["user"] = self._whoami(p)
        with self._lock:
            self.data[p] = acct
            self._save()
        self._follow_cache.pop(p, None)
        return acct["user"]

    def logout(self, p):
        with self._lock:
            self.data.pop(p, None)
            self._save()
        self._follow_cache.pop(p, None)

    def token(self, p):
        with self._lock:
            acct = self.data.get(p)
            if not acct:
                return None
            if time.time() < acct.get("expires", 0) - 60:
                return acct["access_token"]
            if not acct.get("refresh_token"):
                return acct["access_token"]
            cid, sec = self.creds(p)
            try:
                tok = _post(PROVIDERS[p]["token"], {"grant_type": "refresh_token", "refresh_token": acct["refresh_token"],
                                                    "client_id": cid, "client_secret": sec})
            except Exception:
                return acct["access_token"]
            acct["access_token"] = tok["access_token"]
            acct["refresh_token"] = tok.get("refresh_token") or acct["refresh_token"]
            acct["expires"] = time.time() + int(tok.get("expires_in") or 3600)
            self._save()
            return acct["access_token"]

    def _auth_get(self, p, url):
        t = self.token(p)
        h = {"Authorization": "Bearer " + t}
        if p == "twitch":
            h["Client-Id"] = self.creds(p)[0]
        return _get(url, h)

    def _whoami(self, p):
        if p == "twitch":
            u = (self._auth_get(p, "https://api.twitch.tv/helix/users").get("data") or [{}])[0]
            return {"id": u.get("id"), "name": u.get("login"), "display": u.get("display_name"), "avatar": u.get("profile_image_url")}
        if p == "kick":
            u = (self._auth_get(p, "https://api.kick.com/public/v1/users").get("data") or [{}])[0]
            return {"id": u.get("user_id"), "name": u.get("name"), "display": u.get("name"), "avatar": u.get("profile_picture")}
        d = self._auth_get(p, "https://www.googleapis.com/youtube/v3/channels?part=snippet&mine=true")
        ch = (d.get("items") or [{}])[0]
        sn = ch.get("snippet") or {}
        return {"id": ch.get("id"), "name": (sn.get("customUrl") or "").lstrip("@"), "display": sn.get("title") or "YouTube account",
                "avatar": ((sn.get("thumbnails") or {}).get("default") or {}).get("url")}

    def me(self):
        out = {}
        for p, cfg in PROVIDERS.items():
            acct = self.data.get(p)
            out[p] = {"label": cfg["label"], "available": self.available(p), "signed_in": bool(acct),
                      "user": (acct or {}).get("user"), "redirect_uri": self.redirect_uri(p)}
        out["kick"]["note"] = "Kick's public API doesn't share who you follow yet, so signing in shows your Kick name. Add Kick favourites with the star."
        return out

    # ---- follows
    def follows(self, p):
        hit = self._follow_cache.get(p)
        if hit and time.time() - hit[0] < 600:
            return hit[1]
        if p == "twitch":
            res = self._twitch_follows()
        elif p == "youtube":
            res = self._youtube_subs()
        else:
            res = []
        self._follow_cache[p] = (time.time(), res)
        return res

    def _twitch_follows(self):
        uid = ((self.data.get("twitch") or {}).get("user") or {}).get("id")
        if not uid:
            return []
        out, cursor = [], None
        for _ in range(20):
            q = {"user_id": uid, "first": 100, **({"after": cursor} if cursor else {})}
            d = self._auth_get("twitch", "https://api.twitch.tv/helix/channels/followed?" + urllib.parse.urlencode(q))
            for c in d.get("data", []):
                out.append({"platform": "twitch", "key": c["broadcaster_login"] + "@tw", "name": c["broadcaster_login"],
                            "display": c.get("broadcaster_name") or c["broadcaster_login"], "url": f"https://www.twitch.tv/{c['broadcaster_login']}"})
            cursor = (d.get("pagination") or {}).get("cursor")
            if not cursor:
                break
        return out

    def _youtube_subs(self):
        out, page, ids = [], None, []
        for _ in range(20):
            q = {"part": "snippet", "mine": "true", "maxResults": 50, **({"pageToken": page} if page else {})}
            d = self._auth_get("youtube", "https://www.googleapis.com/youtube/v3/subscriptions?" + urllib.parse.urlencode(q))
            for it in d.get("items", []):
                sn = it.get("snippet") or {}
                cid = (sn.get("resourceId") or {}).get("channelId")
                if cid:
                    ids.append((cid, sn.get("title"), ((sn.get("thumbnails") or {}).get("default") or {}).get("url")))
            page = d.get("nextPageToken")
            if not page:
                break
        # look up @handles so they match the live list (50 channels per call)
        handles = {}
        for i in range(0, len(ids), 50):
            chunk = ",".join(c[0] for c in ids[i:i + 50])
            try:
                d = self._auth_get("youtube", "https://www.googleapis.com/youtube/v3/channels?" + urllib.parse.urlencode({"part": "snippet", "id": chunk, "maxResults": 50}))
                for ch in d.get("items", []):
                    handles[ch["id"]] = ((ch.get("snippet") or {}).get("customUrl") or "").lstrip("@")
            except Exception:
                pass
        for cid, title, av in ids:
            h = handles.get(cid) or cid
            out.append({"platform": "youtube", "key": h + "@yt", "name": h, "display": title or h, "avatar": av,
                        "url": f"https://www.youtube.com/@{h}" if handles.get(cid) else f"https://www.youtube.com/channel/{cid}"})
        return out
