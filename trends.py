"""Spot streams that are suddenly picking up, measured against their own recent numbers.

Every sweep (about once a minute) KHA INFOTECH PORTAL notes each stream's viewer count.
A stream is "hot" when it's well above where it sat 10-30 minutes ago, or has
jumped in the last few minutes. Growth is measured relative to the stream's
own size, so 12 -> 40 viewers counts as much as 2,000 -> 6,500.

It also remembers when each streamer was first seen (seen.json, on this
computer only), so new faces can be flagged.
"""
import json
import math
import os
import statistics
import threading
import time
from collections import deque

HERE = os.path.dirname(os.path.abspath(__file__))
from paths import data as _data
SEEN_FILE = _data("seen.json")
HOT_MAX_BASE = 3000          # focus on small and mid streams
NEW_DAYS = 3


class Trends:
    def __init__(self):
        self.hist = {}               # key -> deque[(t, viewers)]
        self.lock = threading.Lock()
        self.started = time.time()
        try:
            with open(SEEN_FILE, encoding="utf-8") as fh:
                d = json.load(fh)
            self.seen, self.since = d.get("seen", {}), d.get("since", time.time())
        except (OSError, ValueError):
            self.seen, self.since = {}, time.time()
        self._saved = 0

    def _save(self):
        if time.time() - self._saved < 300:
            return
        self._saved = time.time()
        # keep the file small: forget people not seen for 60 days
        cut = time.time() - 60 * 86400
        self.seen = {k: v for k, v in self.seen.items() if v[1] > cut}
        tmp = SEEN_FILE + ".tmp"
        try:
            with open(tmp, "w", encoding="utf-8") as fh:
                json.dump({"since": self.since, "seen": self.seen}, fh)
            os.replace(tmp, SEEN_FILE)
        except OSError:
            pass

    def update(self, streams):
        now = time.time()
        hot = []
        with self.lock:
            live = set()
            for s in streams:
                k = s["key"]
                live.add(k)
                h = self.hist.get(k)
                if h is None:
                    h = self.hist[k] = deque(maxlen=90)
                h.append((now, s["viewers"]))
                fs = self.seen.get(k)
                if fs:
                    fs[1] = now
                else:
                    self.seen[k] = [now, now]
                tracked_days = (now - self.since) / 86400
                s["first_seen"] = self.seen[k][0]
                s["new"] = tracked_days >= 1 and now - self.seen[k][0] < NEW_DAYS * 86400
                t = self._trend(h, now, s["viewers"])
                s["trend"] = t
                if t and t["hot"]:
                    s["spark"] = [v for _, v in list(h)[-30:]]
                    hot.append(s)
            for k in list(self.hist):
                if k not in live and now - self.hist[k][-1][0] > 1800:
                    del self.hist[k]
            self._save()
        hot.sort(key=lambda s: -s["trend"]["score"])
        return [{"key": s["key"], "viewers": s["viewers"], **{k: s["trend"][k] for k in ("base", "pct", "delta", "why", "score", "v5", "d5")}} for s in hot[:40]]

    @staticmethod
    def _trend(h, now, v):
        pts = list(h)
        older = [x for t, x in pts if 600 <= now - t <= 1800]
        recent5 = [x for t, x in pts if 240 <= now - t <= 420]
        steady = len([1 for t, _ in pts if now - t <= 600]) >= 6   # seen in most of the last 10 sweeps
        base = round(statistics.median(older)) if len(older) >= 3 else None
        v5 = recent5[-1] if recent5 else None
        out = {"base": base, "v5": v5, "d5": (v - v5) if v5 is not None else None, "pct": None, "delta": None, "hot": False, "score": 0, "why": ""}
        if base is not None:
            out["delta"] = v - base
            out["pct"] = round(100 * (v - base) / max(base, 5))
        reasons, score = [], 0.0
        if base is not None and base <= HOT_MAX_BASE and v - base >= max(8, 0.25 * base) and (v - base) / max(base, 5) >= 0.4:
            g = (v - base) / max(base, 5)
            score = g * math.log1p(v - base)
            reasons.append(f"up {out['pct']}% in the last half hour")
        if v5 is not None and steady and v5 <= HOT_MAX_BASE and v - v5 >= max(10, 0.5 * v5):
            g = (v - v5) / max(v5, 5)
            score = max(score, g * math.log1p(v - v5) * 1.2)
            reasons.append(f"+{v - v5} viewers in 5 minutes")
        if reasons:
            out.update(hot=True, score=round(score, 3), why="; ".join(reasons))
        return out
