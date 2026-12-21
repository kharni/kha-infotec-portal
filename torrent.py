"""KHA INFOTECH PORTAL's built-in torrent streaming engine.

Uses libtorrent (BSD licence, `pip install libtorrent`). A torrent is added by its
info-hash, only the file you watch is downloaded, and the pieces just ahead of what
the player asks for are fetched first, so playback can start (and seek) before the
whole file is there. Files go in the `torrent-cache` folder and are deleted when
they haven't been watched for a while and when KHA INFOTECH PORTAL starts.

While a torrent plays, it also uploads pieces to other people, as all BitTorrent does.
"""
import os
import shutil
import threading
import time

try:
    import libtorrent as lt
except Exception:  # not installed, or no build for this Python version
    lt = None

HERE = os.path.dirname(os.path.abspath(__file__))
from paths import data as _data
CACHE_SUB = "KHA torrent cache"   # always a folder of our own inside the place you pick (Clear in Storage empties it)


def _cache_dir():
    """Where torrent videos are kept while they play. Options → Storage can move it (to a bigger drive, say)."""
    try:
        want = open(_data("cache-location.txt"), encoding="utf-8").read().strip()
        if want and os.path.isdir(want):
            return os.path.join(want, CACHE_SUB)
    except OSError:
        pass
    return _data("torrent-cache")


CACHE = _cache_dir()
IDLE_SECONDS = 20 * 60
VIDEO_EXT = (".mp4", ".m4v", ".webm", ".mkv", ".mov", ".avi", ".ts", ".m2ts", ".wmv", ".flv", ".mpg", ".mpeg", ".ogv")
MIME = {".mp4": "video/mp4", ".m4v": "video/mp4", ".webm": "video/webm", ".mkv": "video/x-matroska", ".mov": "video/quicktime",
        ".ts": "video/mp2t", ".ogv": "video/ogg", ".avi": "video/x-msvideo", ".mp3": "audio/mpeg", ".m4a": "audio/mp4"}
TRACKERS = [
    "udp://tracker.opentrackr.org:1337/announce", "udp://open.stealth.si:80/announce", "udp://tracker.torrent.eu.org:451/announce",
    "udp://exodus.desync.com:6969/announce", "udp://open.demonii.com:1337/announce", "udp://tracker.openbittorrent.com:6969/announce",
    "udp://explodie.org:6969/announce", "udp://tracker.dler.org:6969/announce",
]

_lock = threading.RLock()
_ses = None
_torrents = {}  # info-hash -> {"h": handle, "used": time, "file": idx}


def available():
    return lt is not None


def status():
    if not lt:
        return False, "libtorrent isn't installed (run: python -m pip install libtorrent)"
    return True, f"built-in engine ready (libtorrent {lt.__version__})"


def _session():
    global _ses
    with _lock:
        if _ses is None:
            os.makedirs(CACHE, exist_ok=True)   # kept between runs: what you watched plays again without downloading
            _ses = lt.session({
                "user_agent": "KHA-Infotech-Portal/1.0 libtorrent/" + lt.__version__,
                "listen_interfaces": "0.0.0.0:6881,[::]:6881",
                "enable_dht": True, "enable_lsd": True, "enable_upnp": True, "enable_natpmp": True,
                "alert_mask": 0, "connections_limit": 200,
                "dht_bootstrap_nodes": "dht.libtorrent.org:25401,router.bittorrent.com:6881,router.utorrent.com:6881,dht.transmissionbt.com:6881",
            })
            threading.Thread(target=_janitor, daemon=True).start()
        return _ses


def _janitor():
    while True:
        time.sleep(60)
        now = time.time()
        with _lock:
            old = [ih for ih, t in _torrents.items() if now - t["used"] > IDLE_SECONDS]
            for ih in old:   # stop sharing it, but keep the file
                try:
                    _ses.remove_torrent(_torrents[ih]["h"])
                except Exception:
                    pass
                _torrents.pop(ih, None)
        _trim()


KEEP_FREE = 5 * 1024 ** 3   # never fill the drive: below 5 GB free, the oldest downloads go first


def _trim():
    try:
        if shutil.disk_usage(CACHE).free >= KEEP_FREE:
            return
        items = sorted((e for e in os.scandir(CACHE)), key=lambda e: e.stat().st_mtime)
    except OSError:
        return
    active = set()
    with _lock:
        for t in _torrents.values():
            try:
                active.add(t["h"].status().name)
            except Exception:
                pass
    for e in items:
        if e.name in active or time.time() - e.stat().st_mtime < IDLE_SECONDS:   # playing now, or just was
            continue
        try:
            shutil.rmtree(e.path) if e.is_dir() else os.remove(e.path)
        except OSError:
            pass
        try:
            if shutil.disk_usage(CACHE).free >= KEEP_FREE:
                return
        except OSError:
            return


def _clean_hash(ih):
    ih = (ih or "").strip().lower()
    if len(ih) != 40 or any(c not in "0123456789abcdef" for c in ih):
        raise ValueError("That isn't a torrent info-hash")
    return ih


def add(ih, trackers=(), peers=(), wait=75):
    """Start (or reuse) a torrent and wait for its file list. Returns files and a best guess."""
    if not lt:
        raise RuntimeError("libtorrent isn't installed")
    ih = _clean_hash(ih)
    ses = _session()
    with _lock:
        t = _torrents.get(ih)
        if not t:
            p = lt.parse_magnet_uri(f"magnet:?xt=urn:btih:{ih}")
            p.save_path = CACHE
            p.trackers = list(dict.fromkeys([u for u in trackers if u.startswith(("udp://", "http://", "https://"))] + TRACKERS))
            p.flags &= ~lt.torrent_flags.auto_managed
            p.flags &= ~lt.torrent_flags.paused
            h = ses.add_torrent(p)
            t = _torrents[ih] = {"h": h, "used": time.time(), "file": None, "peers": []}
        t["used"] = time.time()
        t["peers"] = list(dict.fromkeys(t["peers"] + list(peers)))
    h = t["h"]
    for ep in peers:
        try:
            h.connect_peer(ep)
        except Exception:
            pass
    end = time.time() + wait
    while not h.status().has_metadata:
        if time.time() > end:
            raise TimeoutError("No one sharing this torrent answered in time. Try another source.")
        time.sleep(0.25)
    ti = h.torrent_file()
    fs = ti.files()
    files = [{"idx": i, "path": fs.file_path(i), "length": fs.file_size(i)} for i in range(fs.num_files())
             if not fs.file_flags(i) & fs.flag_pad_file]
    vids = [f for f in files if f["path"].lower().endswith(VIDEO_EXT)] or files
    guess = max(vids, key=lambda f: f["length"])["idx"]
    if t["file"] is None:
        _choose(t, guess)  # don't fetch the whole torrent before the player asks for a file
    return {"infoHash": ih, "name": ti.name(), "files": files, "guessedFileIdx": guess}


def _choose(t, idx):
    h = t["h"]
    ti = h.torrent_file()
    n = ti.files().num_files()
    if idx < 0 or idx >= n:
        raise ValueError("No such file in this torrent")
    if t["file"] != idx:
        was = t["file"]
        h.prioritize_files([4 if i == idx else 0 for i in range(n)])
        t["file"] = idx
        if was is not None:  # a finished torrent has let its peers go; find them again
            for ep in t.get("peers", []):
                try:
                    h.connect_peer(ep)
                except Exception:
                    pass
            try:
                h.force_reannounce(); h.force_dht_announce()
            except Exception:
                pass
        # the ends of a video file hold its index; fetch them first
        fs = ti.files()
        off, size, pl = fs.file_offset(idx), fs.file_size(idx), ti.piece_length()
        first, last = off // pl, (off + max(size, 1) - 1) // pl
        for k, p in enumerate(list(range(first, min(first + 3, last + 1))) + list(range(max(first, last - 1), last + 1))):
            h.set_piece_deadline(p, 200 + 100 * k)
    return h, ti


def stats(ih):
    with _lock:
        t = _torrents.get((ih or "").lower())
    if not t:
        return {"active": False}
    s = t["h"].status()
    return {"active": True, "peers": s.num_peers, "seeds": s.num_seeds, "down": int(s.download_rate), "up": int(s.upload_rate),
            "progress": round(s.progress * 100, 1), "state": str(s.state).split(".")[-1], "has_metadata": s.has_metadata}


def serve(handler, ih, idx):
    """Write the file (or the asked-for byte range) to an HTTP response, fetching pieces as needed."""
    ih = _clean_hash(ih)
    with _lock:
        t = _torrents.get(ih)
    if not t:
        add(ih)
        with _lock:
            t = _torrents[ih]
    if idx < 0:
        idx = add(ih)["guessedFileIdx"]
    h, ti = _choose(t, idx)
    fs = ti.files()
    size, off, pl = fs.file_size(idx), fs.file_offset(idx), ti.piece_length()
    path = os.path.join(CACHE, fs.file_path(idx))
    start, end = 0, size - 1
    rng = handler.headers.get("Range")
    if rng and rng.startswith("bytes="):
        a, _, b = rng[6:].split(",")[0].partition("-")
        if a.strip():
            start = int(a)
            if b.strip():
                end = min(int(b), size - 1)
        elif b.strip():
            start = max(0, size - int(b))
    if start >= size:
        handler.send_response(416)
        handler.send_header("Content-Range", f"bytes */{size}")
        handler.end_headers()
        return
    ext = os.path.splitext(path)[1].lower()
    handler.send_response(206 if rng else 200)
    handler.send_header("Content-Type", MIME.get(ext, "application/octet-stream"))
    handler.send_header("Accept-Ranges", "bytes")
    handler.send_header("Content-Length", str(end - start + 1))
    if rng:
        handler.send_header("Content-Range", f"bytes {start}-{end}/{size}")
    handler.send_header("Cache-Control", "no-store")
    handler.end_headers()
    pos = start
    try:
        while pos <= end:
            t["used"] = time.time()
            piece = (off + pos) // pl
            last_piece = (off + end) // pl
            # ask for the next stretch of pieces first, nearest soonest
            for k in range(0, 24):
                p = piece + k
                if p > last_piece:
                    break
                if not h.have_piece(p):
                    h.set_piece_deadline(p, 50 + 150 * k)
            waited = time.time()
            while not h.have_piece(piece):
                if time.time() - waited > 180:
                    return  # nobody is sending this piece; the player will retry
                time.sleep(0.05)
            piece_end = (piece + 1) * pl - off  # first byte of the file after this piece
            stop = min(end + 1, piece_end)
            data = _read(path, pos, stop - pos)
            if not data:
                time.sleep(0.2)
                continue
            handler.wfile.write(data)
            pos += len(data)
    except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
        pass


def _read(path, pos, n):
    for _ in range(40):  # the piece is verified; the disk write may lag a moment
        try:
            with open(path, "rb") as f:
                f.seek(pos)
                data = f.read(n)
            if len(data) == n:
                return data
        except FileNotFoundError:
            pass
        time.sleep(0.05)
    return data if "data" in locals() else b""


def clear_all():
    """Stop every torrent and delete everything downloaded (Drive → Storage → Clear)."""
    with _lock:
        for ih, t in list(_torrents.items()):
            try:
                _ses.remove_torrent(t["h"], lt.options_t.delete_files)
            except Exception:
                pass
            _torrents.pop(ih, None)
        shutil.rmtree(CACHE, ignore_errors=True)
        os.makedirs(CACHE, exist_ok=True)
