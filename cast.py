"""Cast to the TV: send what's playing in the portal to a Chromecast, Google TV or any smart TV that
speaks DLNA (most Samsung, LG, Sony, Panasonic, Philips and Hisense sets, plus Xbox and many speakers).

The TV fetches the video or audio itself, straight from where it lives. Things only this computer can
play (torrents, relayed TV channels) go through a small relay on your home network: it answers only
for the one stream being cast, behind a long random link, and stops when you stop casting.
Switch it off with --no-cast.
"""
import http.server
import ipaddress
import json
import re
import secrets
import socket
import socketserver
import threading
import time
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from xml.sax.saxutils import escape as xesc

try:
    import pychromecast
except Exception:
    pychromecast = None

_lock = threading.Lock()
_devices = {}     # id -> {"id", "name", "kind": "chromecast"|"dlna", ...}
_cc = {}          # chromecast id -> pychromecast.Chromecast
_scan = {"at": 0, "busy": False}
PORTAL_PORT = 8787


def _private(host):
    try:
        ip = ipaddress.ip_address(socket.gethostbyname(host))
        return ip.is_private and not ip.is_loopback
    except Exception:
        return False


# ---------- finding TVs ----------

def _local_ips():
    """This computer's IPv4 addresses on home networks, so the search goes out on every one (Wi-Fi, cable, not just the VPN)."""
    ips = set()
    try:
        for *_x, addr in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
            ips.add(addr[0])
    except Exception:
        pass
    try:
        ips.add(_lan_ip(None))
    except Exception:
        pass
    out = []
    for ip in ips:
        try:
            a = ipaddress.ip_address(ip)
            if a.is_private and not a.is_loopback and not a.is_link_local:
                out.append(ip)
        except ValueError:
            pass
    return out or [""]


SSDP_TYPES = ("urn:schemas-upnp-org:service:AVTransport:1", "urn:schemas-upnp-org:device:MediaRenderer:1", "urn:dial-multiscreen-org:service:dial:1", "upnp:rootdevice")
DIAG = {"answers": 0, "chromecast": "", "error": ""}  # what the last search saw, shown when nothing is found


def _ssdp(timeout=3.0):
    socks = []
    for ip in _local_ips():
        try:
            s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM, socket.IPPROTO_UDP)
            s.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_TTL, 2)
            if ip:
                s.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_IF, socket.inet_aton(ip))
                s.bind((ip, 0))
            s.setblocking(False)
            socks.append(s)
        except OSError:
            pass
    locs = set()
    try:
        for s in socks:
            for st in SSDP_TYPES:
                msg = (f"M-SEARCH * HTTP/1.1\r\nHOST: 239.255.255.250:1900\r\nMAN: \"ssdp:discover\"\r\nMX: 2\r\nST: {st}\r\n\r\n").encode()
                for _ in range(2):
                    try:
                        s.sendto(msg, ("239.255.255.250", 1900))
                    except OSError:
                        pass
        import select
        end = time.time() + timeout
        while socks and time.time() < end:
            ready, _, _ = select.select(socks, [], [], 0.3)
            for s in ready:
                try:
                    data, _ = s.recvfrom(65507)
                except OSError:
                    continue
                m = re.search(rb"(?im)^location:\s*(\S+)", data)
                if m:
                    locs.add(m.group(1).decode("ascii", "ignore"))
    finally:
        for s in socks:
            s.close()
    return locs


def _dlna_describe(loc):
    u = urllib.parse.urlsplit(loc)
    if u.scheme != "http" or not u.hostname or not _private(u.hostname):
        return None
    with urllib.request.urlopen(urllib.request.Request(loc, headers={"User-Agent": "KHA-Infotech-Portal"}), timeout=4) as r:
        root = ET.fromstring(r.read(400_000))
    tag = lambda e: e.tag.split("}")[-1]
    name = next((e.text for e in root.iter() if tag(e) == "friendlyName" and e.text), u.hostname)
    model = next((e.text for e in root.iter() if tag(e) == "modelName" and e.text), "")
    maker = next((e.text for e in root.iter() if tag(e) == "manufacturer" and e.text), "")
    ctl = None
    for svc in root.iter():
        if tag(svc) != "service":
            continue
        st = next((c.text for c in svc if tag(c) == "serviceType"), "") or ""
        if "AVTransport" in st:
            ctl = next((c.text for c in svc if tag(c) == "controlURL"), None)
            break
    if not ctl:
        if pychromecast and re.search(r"google|chromecast", f"{maker} {model}", re.I):  # a Chromecast or Google TV, found without mDNS
            return {"id": "cc:" + u.hostname, "name": name.strip()[:80], "model": (model or "Chromecast").strip()[:80], "kind": "chromecast", "host": u.hostname}
        return None
    return {"id": "dlna:" + u.hostname + ":" + str(u.port or 80), "name": name.strip()[:80], "model": (model or "").strip()[:80], "kind": "dlna",
            "control": urllib.parse.urljoin(loc, ctl), "host": u.hostname}


def scan(force=False):
    with _lock:
        if _scan["busy"] or (not force and time.time() - _scan["at"] < 60 and _devices):
            return list_devices()
        _scan["busy"] = True
    found = {}
    try:
        def dlna():
            locs = _ssdp()
            DIAG["answers"] = len(locs)
            for loc in locs:
                try:
                    d = _dlna_describe(loc)
                    if d:
                        found[d["id"]] = d
                except Exception:
                    pass
        t = threading.Thread(target=dlna, daemon=True)
        t.start()
        if pychromecast:
            try:
                casts, browser = pychromecast.get_chromecasts(timeout=4)
                DIAG["chromecast"] = f"{len(casts)} found"
                for c in casts:
                    cid = "cc:" + str(getattr(getattr(c, "cast_info", None), "host", "") or c.uuid)
                    _cc[cid] = c
                    info = getattr(c, "cast_info", None)
                    found[cid] = {"id": cid, "name": getattr(info, "friendly_name", None) or getattr(c, "name", "Chromecast"),
                                  "model": getattr(info, "model_name", "") or "", "kind": "chromecast", "host": getattr(info, "host", "")}
                try:
                    browser.stop_discovery()
                except Exception:
                    pass
            except Exception as e:
                DIAG["chromecast"] = f"search failed ({e.__class__.__name__})"
        else:
            DIAG["chromecast"] = "not available"
        t.join(5)
    finally:
        with _lock:
            _devices.clear()
            _devices.update(found)
            _scan.update(at=time.time(), busy=False)
    return list_devices()


def list_devices():
    with _lock:
        return [{k: d[k] for k in ("id", "name", "model", "kind")} for d in sorted(_devices.values(), key=lambda d: d["name"].lower())]


# ---------- the relay for things only this computer can play ----------

_relay = {"srv": None, "port": 0, "tokens": {}}


class _RelayHandler(http.server.BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def _go(self, head=False):
        sp = urllib.parse.urlsplit(self.path)
        m = re.fullmatch(r"/c/([A-Za-z0-9_-]{20,})(?:/[\w.-]{1,60})?", sp.path)
        t = m and _relay["tokens"].get(m.group(1))
        if not t and sp.path == "/api/relay" and any(v["until"] > time.time() for v in _relay["tokens"].values()):
            t = {"path": self.path, "until": time.time() + 60}  # the parts of a cast live stream: links the portal signed itself
        if not t or t["until"] < time.time():
            self.send_error(404)
            return
        hdr = {"User-Agent": "KHA-cast-relay"}
        if self.headers.get("Range"):
            hdr["Range"] = self.headers["Range"]
        req = urllib.request.Request(f"http://127.0.0.1:{PORTAL_PORT}{t['path']}", headers={**hdr, "Host": f"127.0.0.1:{PORTAL_PORT}"}, method="GET")  # HEAD too: the portal's streams only answer GET; the body is just not sent on
        try:
            r = urllib.request.urlopen(req, timeout=600)   # torrents can take a while to buffer: don't give up on the TV early
        except urllib.error.HTTPError as e:
            r = e
        except Exception:
            self.send_error(502)
            return
        self.send_response(r.status if hasattr(r, "status") else r.code)
        for k in ("Content-Type", "Content-Length", "Content-Range", "Accept-Ranges"):
            if r.headers.get(k):
                self.send_header(k, r.headers[k])
        self.send_header("Access-Control-Allow-Origin", "*")
        if self.headers.get("getcontentFeatures.dlna.org"):   # smart TVs ask how they may play the file
            self.send_header("contentFeatures.dlna.org", DLNA_FEATURES)
        self.send_header("transferMode.dlna.org", "Streaming")
        self.end_headers()
        if head:
            r.close()
            return
        try:
            while True:
                b = r.read(256 * 1024)
                if not b:
                    break
                self.wfile.write(b)
        except Exception:
            pass

    def do_GET(self):
        self._go()

    def do_HEAD(self):
        self._go(True)


class _TS(socketserver.ThreadingMixIn, http.server.HTTPServer):
    daemon_threads = True


def _lan_ip(toward):
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect((toward or "192.168.1.1", 9))
        return s.getsockname()[0]
    finally:
        s.close()


def relay_url(path, toward, name=""):
    """A link the TV can open for a stream only this computer can play (path is the portal's own /api/... path)."""
    if not re.fullmatch(r"/api/((torrent|tv|radio|stremio)/|relay\?)[^\s]{1,3000}", path):
        raise ValueError("That can't be cast")
    ip = _lan_ip(toward)
    with _lock:
        if not _relay["srv"]:
            srv = _TS((ip, 0), _RelayHandler)
            _relay.update(srv=srv, port=srv.server_address[1])
            threading.Thread(target=srv.serve_forever, daemon=True).start()
        tok = secrets.token_urlsafe(24)
        _relay["tokens"] = {k: v for k, v in _relay["tokens"].items() if v["until"] > time.time()}
        _relay["tokens"][tok] = {"path": path, "until": time.time() + 6 * 3600}
    return f"http://{ip}:{_relay['port']}/c/{tok}" + (f"/{name}" if name else "")


def relay_stop():
    with _lock:
        _relay["tokens"].clear()


# ---------- playing ----------

DLNA_FEATURES = "DLNA.ORG_OP=01;DLNA.ORG_CI=0;DLNA.ORG_FLAGS=01700000000000000000000000000000"
UPNP_ERR = {"701": "the TV can't do that right now", "714": "the TV doesn't accept this kind of video", "716": "the TV couldn't open the link",
            "718": "the TV refused the link", "402": "the TV didn't understand the request", "501": "the TV hit an error", "712": "the TV can't play this format"}


class TvSaid(Exception):
    pass


def _soap(dev, action, args):
    body = "".join(f"<{k}>{v}</{k}>" for k, v in args)
    env = ('<?xml version="1.0" encoding="utf-8"?><s:Envelope xmlns:s="http://schemas.xmlsoap.org/soap/envelope/" '
           's:encodingStyle="http://schemas.xmlsoap.org/soap/encoding/"><s:Body>'
           f'<u:{action} xmlns:u="urn:schemas-upnp-org:service:AVTransport:1"><InstanceID>0</InstanceID>{body}</u:{action}></s:Body></s:Envelope>')
    req = urllib.request.Request(dev["control"], data=env.encode(), method="POST", headers={
        "Content-Type": 'text/xml; charset="utf-8"', "SOAPACTION": f'"urn:schemas-upnp-org:service:AVTransport:1#{action}"'})
    try:
        with urllib.request.urlopen(req, timeout=8) as r:
            return r.read()
    except urllib.error.HTTPError as e:   # UPnP errors come back as HTTP 500 with a code inside
        body = e.read(4000).decode("utf-8", "replace") if e.fp else ""
        code = re.search(r"<errorCode>\s*(\d+)", body)
        desc = re.search(r"<errorDescription>([^<]{1,120})", body)
        c = code.group(1) if code else str(e.code)
        raise TvSaid(f"{action}: {c} " + (UPNP_ERR.get(c) or (desc.group(1).strip() if desc else e.reason or "error"))) from None


def _mime(url, kind):
    u = url.lower().split("?")[0]
    for ext, m in ((".m3u8", "application/x-mpegURL"), (".mp3", "audio/mpeg"), (".m4a", "audio/mp4"), (".aac", "audio/aac"), (".ogg", "audio/ogg"),
                   (".flac", "audio/flac"), (".mp4", "video/mp4"), (".m4v", "video/mp4"), (".webm", "video/webm"), (".mkv", "video/x-matroska"), (".ts", "video/mp2t")):
        if u.endswith(ext):
            return m
    return "audio/mpeg" if kind == "audio" else "video/mp4"


def play(dev_id, url, title="", art="", kind="video", mime="", start=0):
    with _lock:
        dev = _devices.get(dev_id)
    if not dev:
        raise ValueError("That TV isn't on the list any more. Search again.")
    mime = mime or _mime(url, kind)
    live_list = mime == "application/x-mpegURL" or kind == "live"
    if re.match(r"^https?://", url) and (live_list or (dev["kind"] == "dlna" and url.startswith("https://"))):
        # Live TV lists usually won't play on a TV straight from the web (Chromecasts need permission headers the
        # channels don't send; most smart TVs can't open https). This computer passes the stream on instead.
        try:
            import media
            url = media.proxy_url(url)
        except Exception:
            pass
    if url.startswith("/"):
        ext = {"video/x-matroska": "mkv", "video/webm": "webm", "video/mp2t": "ts", "application/x-mpegURL": "m3u8"}.get(mime) or (mime.split("/")[-1] if mime.startswith("audio") else "mp4")
        url = relay_url(url, dev.get("host"), f"{'media' if not title else re.sub(r'[^A-Za-z0-9]+', '-', title)[:40].strip('-') or 'media'}.{ext}")
    if not re.match(r"^https?://", url):
        raise ValueError("That can't be cast")
    if dev["kind"] == "chromecast":
        c = _cc.get(dev_id)
        if not c and dev.get("host"):
            c = _cc[dev_id] = pychromecast.get_chromecast_from_host((dev["host"], 8009, None, dev.get("model"), dev.get("name")))
        if not c:
            raise ValueError("Search for TVs again")
        start = 0 if kind == "live" else max(0, float(start or 0))
        for attempt in range(2):   # a link that dropped is made again once
            try:
                c.wait(timeout=10)
                mc = c.media_controller
                try:
                    mc.play_media(url, mime, title=title or None, thumb=art or None, stream_type="LIVE" if kind == "live" else "BUFFERED",
                                  current_time=start or None)   # start where the player here was
                except TypeError:   # older pychromecast
                    mc.play_media(url, mime, title=title or None, thumb=art or None, stream_type="LIVE" if kind == "live" else "BUFFERED")
                    if start:
                        mc.block_until_active(timeout=10)
                        mc.seek(start)
                mc.block_until_active(timeout=10)
                break
            except Exception:
                if attempt or not dev.get("host"):
                    raise
                try:
                    c.disconnect(timeout=2)
                except Exception:
                    pass
                c = _cc[dev_id] = pychromecast.get_chromecast_from_host((dev["host"], 8009, None, dev.get("model"), dev.get("name")))
        return {"ok": True, "device": dev["name"]}
    cls = "object.item.audioItem.musicTrack" if mime.startswith("audio") else "object.item.videoItem.movie"

    def didl(m, feats):
        return ('<DIDL-Lite xmlns="urn:schemas-upnp-org:metadata-1-0/DIDL-Lite/" xmlns:dc="http://purl.org/dc/elements/1.1/" '
                'xmlns:upnp="urn:schemas-upnp-org:metadata-1-0/upnp/"><item id="0" parentID="-1" restricted="1">'
                f'<dc:title>{xesc(title or "KHA INFOTECH PORTAL")}</dc:title><upnp:class>{cls}</upnp:class>'
                f'<res protocolInfo="http-get:*:{m}:{feats}">{xesc(url)}</res></item></DIDL-Lite>')
    # TVs differ in what they accept, so try the common shapes in turn: full DLNA details, a plain type, then no details
    tries = [didl(mime, DLNA_FEATURES), didl(mime, "*")]
    if mime not in ("video/mp4", "audio/mpeg") and not mime.startswith("application/"):
        tries.append(didl("audio/mpeg" if mime.startswith("audio") else "video/mp4", DLNA_FEATURES))
    tries.append("")
    try:
        _soap(dev, "Stop", [])
    except Exception:
        pass
    err = None
    for meta in tries:
        try:
            _soap(dev, "SetAVTransportURI", [("CurrentURI", xesc(url)), ("CurrentURIMetaData", xesc(meta))])
            err = None
            break
        except TvSaid as e:
            err = e
    if err:
        raise ValueError(f"The TV said no ({err}). Try another source, or another TV or speaker.")
    for i in range(3):   # some TVs need a moment after loading the link
        try:
            _soap(dev, "Play", [("Speed", "1")])
            break
        except TvSaid as e:
            if i == 2:
                raise ValueError(f"The TV took the link but wouldn't start ({e}).")
            time.sleep(1.2)
    start = 0 if live_list else int(float(start or 0))
    if start > 3:   # jump to where the player here was; most TVs only take a seek once they are playing
        def later():
            for _ in range(12):
                time.sleep(1.5)
                try:
                    _soap(dev, "Seek", [("Unit", "REL_TIME"), ("Target", _hms(start))])
                    return
                except Exception:
                    pass
        threading.Thread(target=later, daemon=True).start()
    return {"ok": True, "device": dev["name"]}


def _hms(t):
    t = int(t)
    return f"{t // 3600}:{t // 60 % 60:02d}:{t % 60:02d}"


def _secs(v):
    try:
        h, m, sec = (v or "").strip().split(":")
        return int(h) * 3600 + int(m) * 60 + float(sec)
    except ValueError:
        return 0


def status(dev_id):
    """What the TV is doing now: state (playing, paused, buffering, idle), position and length in seconds."""
    with _lock:
        dev = _devices.get(dev_id)
    if not dev:
        raise ValueError("Not casting")
    if dev["kind"] == "chromecast":
        c = _cc.get(dev_id)
        if not c:
            return {"state": "idle", "pos": 0, "dur": 0}
        st = c.media_controller.status
        state = {"PLAYING": "playing", "PAUSED": "paused", "BUFFERING": "buffering"}.get(st.player_state or "", "idle")
        return {"state": state, "pos": st.adjusted_current_time or st.current_time or 0, "dur": st.duration or 0,
                "why": (st.idle_reason or "").lower()}
    tr = _soap(dev, "GetTransportInfo", []).decode("utf-8", "replace")
    m = re.search(r"<CurrentTransportState>([^<]*)<", tr)
    state = {"PLAYING": "playing", "PAUSED_PLAYBACK": "paused", "TRANSITIONING": "buffering"}.get((m.group(1) if m else "").strip(), "idle")
    pos = dur = 0
    try:
        pi = _soap(dev, "GetPositionInfo", []).decode("utf-8", "replace")
        a, b = re.search(r"<RelTime>([^<]*)<", pi), re.search(r"<TrackDuration>([^<]*)<", pi)
        pos, dur = _secs(a.group(1) if a else ""), _secs(b.group(1) if b else "")
    except Exception:
        pass
    return {"state": state, "pos": pos, "dur": dur}


def control(dev_id, op, t=0):
    with _lock:
        dev = _devices.get(dev_id)
    if not dev:
        raise ValueError("Not casting")
    if dev["kind"] == "chromecast":
        mc = _cc[dev_id].media_controller
        {"pause": mc.pause, "play": mc.play, "stop": mc.stop}.get(op, lambda: mc.seek(float(t)))()
    else:
        if op == "seek":
            _soap(dev, "Seek", [("Unit", "REL_TIME"), ("Target", _hms(float(t)))])
        else:
            _soap(dev, {"pause": "Pause", "play": "Play", "stop": "Stop"}[op], [("Speed", "1")] if op == "play" else [])
    if op == "stop":
        relay_stop()
    return {"ok": True}
