"""Read-only relay for Kick chat.

Kick chat runs on Pusher. Browsers connecting straight from a localhost page
can be turned away, so KHA INFOTECH PORTAL's server connects instead (as a plain client,
the way chat tools and bots do) and passes the chat events to the page as
Server-Sent Events on /api/kickchat?room=<chatroom id>.

Python's standard library has no WebSocket client, so this is a small one:
TLS socket, HTTP upgrade, and the frame format from RFC 6455.
"""
import base64
import json
import os
import socket
import ssl
import struct
import time

import re
import urllib.request

# Kick rotates its Pusher key now and then (32cbd69e… stopped working in October 2026).
# KHA INFOTECH PORTAL asks Kick's own negotiation endpoint for the current key and cluster,
# the way the kick.com site does, and falls back to the last known one.
FALLBACK_KEY, FALLBACK_CLUSTER = "34bf7a0ff419a2a775b9", "us2"
NEGOTIATE = "https://web.kick.com/api/v1/realtime/connection"
_key_cache = {"at": 0, "key": None, "cluster": None, "source": ""}


def _find(o, names, depth=0):
    if depth > 5:
        return None
    if isinstance(o, dict):
        for n in names:
            if isinstance(o.get(n), str):
                return o[n]
        for v in o.values():
            r = _find(v, names, depth + 1)
            if r:
                return r
    if isinstance(o, list):
        for v in o:
            r = _find(v, names, depth + 1)
            if r:
                return r
    return None


def pusher_key(refresh=False):
    """(key, cluster, where it came from). Env vars win, then Kick's endpoint (cached an hour), then the fallback."""
    if os.environ.get("KICK_PUSHER_KEY"):
        return os.environ["KICK_PUSHER_KEY"], os.environ.get("KICK_PUSHER_CLUSTER", FALLBACK_CLUSTER), "KICK_PUSHER_KEY"
    c = _key_cache
    if c["key"] and not refresh and time.time() - c["at"] < 3600:
        return c["key"], c["cluster"], c["source"]
    key, cluster, source = FALLBACK_KEY, FALLBACK_CLUSTER, "built-in"
    try:
        req = urllib.request.Request(NEGOTIATE, data=json.dumps({"accepted_providers": ["pusher"]}).encode(), method="POST",
                                     headers={"Content-Type": "application/json", "Accept": "application/json",
                                              "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0 Safari/537.36",
                                              "Origin": "https://kick.com", "Referer": "https://kick.com/"})
        with urllib.request.urlopen(req, timeout=10) as r:
            d = json.load(r)
        k = _find(d, ("app_key", "appKey", "key"))
        cl = _find(d, ("cluster",)) or FALLBACK_CLUSTER
        if k and re.fullmatch(r"[A-Za-z0-9]{10,40}", k) and re.fullmatch(r"[a-z0-9-]{2,12}", cl):
            key, cluster, source = k, cl, "kick.com"
    except Exception:
        pass
    c.update(at=time.time(), key=key, cluster=cluster, source=source)
    return key, cluster, source


def _endpoint(refresh=False):
    key, cluster, _ = pusher_key(refresh)
    return f"ws-{cluster}.pusher.com", f"/app/{key}?protocol=7&client=js&version=8.4.0&flash=false"


class WSClosed(Exception):
    def __init__(self, code=None, reason=""):
        super().__init__(f"closed {code} {reason}".strip())
        self.code, self.reason = code, reason


class MiniWS:
    def __init__(self, host=None, path=None, timeout=20, refresh=False):
        if not host:
            host, path = _endpoint(refresh)
        raw = socket.create_connection((host, 443), timeout=timeout)
        self.sock = ssl.create_default_context().wrap_socket(raw, server_hostname=host)
        key = base64.b64encode(os.urandom(16)).decode()
        req = (f"GET {path} HTTP/1.1\r\nHost: {host}\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n"
               f"Sec-WebSocket-Key: {key}\r\nSec-WebSocket-Version: 13\r\nUser-Agent: KHA-Infotech-Portal/1.0\r\n\r\n")
        self.sock.sendall(req.encode())
        head = b""
        while b"\r\n\r\n" not in head:
            chunk = self.sock.recv(4096)
            if not chunk:
                raise WSClosed(None, "no handshake reply")
            head += chunk
        status, _, rest = head.partition(b"\r\n\r\n")
        if b" 101 " not in status.split(b"\r\n")[0] + b" ":
            raise WSClosed(None, status.split(b"\r\n")[0].decode("latin-1"))
        self.buf = rest

    def _read(self, n):
        while len(self.buf) < n:
            chunk = self.sock.recv(65536)
            if not chunk:
                raise WSClosed(1006, "connection lost")
            self.buf += chunk
        out, self.buf = self.buf[:n], self.buf[n:]
        return out

    def send(self, text, opcode=1):
        data = text.encode() if isinstance(text, str) else text
        mask = os.urandom(4)
        n = len(data)
        head = bytes([0x80 | opcode])
        if n < 126:
            head += bytes([0x80 | n])
        elif n < 65536:
            head += bytes([0x80 | 126]) + struct.pack(">H", n)
        else:
            head += bytes([0x80 | 127]) + struct.pack(">Q", n)
        self.sock.sendall(head + mask + bytes(b ^ mask[i % 4] for i, b in enumerate(data)))

    def recv(self):
        """Next text message. Raises socket.timeout when nothing arrives in time."""
        parts = []
        while True:
            b1, b2 = self._read(2)
            fin, op = b1 & 0x80, b1 & 0x0F
            n = b2 & 0x7F
            if n == 126:
                n = struct.unpack(">H", self._read(2))[0]
            elif n == 127:
                n = struct.unpack(">Q", self._read(8))[0]
            mask = self._read(4) if b2 & 0x80 else None
            data = self._read(n)
            if mask:
                data = bytes(b ^ mask[i % 4] for i, b in enumerate(data))
            if op == 8:
                code = struct.unpack(">H", data[:2])[0] if len(data) >= 2 else None
                raise WSClosed(code, data[2:].decode("utf-8", "replace"))
            if op == 9:
                self.send(data, 10)
                continue
            if op == 10:
                continue
            parts.append(data)
            if fin:
                return b"".join(parts).decode("utf-8", "replace")

    def close(self):
        try:
            self.sock.close()
        except Exception:
            pass


def relay(room, emit, alive=lambda: True):
    """Connect to a Kick chat room and call emit(dict) for each event, until the
    browser goes away (emit raises) or the connection can't be kept up."""
    tries, refresh = 0, False
    while alive():
        try:
            ws = MiniWS(refresh=refresh)
            refresh = False
        except Exception as e:
            tries += 1
            emit({"event": "relay:error", "data": f"couldn't reach Kick chat ({e})"})
            if tries >= 3:
                return
            time.sleep(2 * tries)
            continue
        ws.sock.settimeout(25)
        try:
            while True:
                try:
                    m = json.loads(ws.recv())
                except socket.timeout:
                    emit({"event": "relay:keepalive"})      # also detects a closed browser tab
                    ws.send(json.dumps({"event": "pusher:ping", "data": {}}))
                    continue
                ev = m.get("event")
                if ev == "pusher:connection_established":
                    tries = 0
                    ws.send(json.dumps({"event": "pusher:subscribe", "data": {"auth": "", "channel": f"chatrooms.{room}.v2"}}))
                elif ev == "pusher:ping":
                    ws.send(json.dumps({"event": "pusher:pong", "data": {}}))
                elif ev == "pusher:error":
                    d = m.get("data") or {}
                    if isinstance(d, dict) and d.get("code") == 4001 and not refresh and tries < 2:
                        raise WSClosed(4001, "key rotated")   # fetch the current key and try again
                    emit({"event": "relay:error", "data": str(d.get("message") if isinstance(d, dict) else d)})
                else:
                    emit(m)
        except WSClosed as e:
            tries += 1
            if e.code == 4001 and tries <= 2:
                refresh = True
                emit({"event": "relay:reconnecting", "data": "Kick changed its chat key, fetching the new one"})
                continue
            emit({"event": "relay:reconnecting", "data": f"Kick closed the chat connection ({e.code} {e.reason}), reconnecting"})
            if e.code and 4000 <= e.code < 4100 or tries >= 5:
                emit({"event": "relay:error", "data": f"Kick refused the chat connection ({e.code} {e.reason})"})
                return
            time.sleep(min(10, 1 + tries * 2))
        finally:
            ws.close()
