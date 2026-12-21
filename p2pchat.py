"""KHA INFOTECH PORTAL peer-to-peer chat.

No server in the middle. Each person's portal is a node:

* Your account lives only on this computer: a nickname and an Ed25519 key pair. The
  private key is locked with your password (scrypt + AES-GCM) in chat-identity.json.
  Every message you send is signed with it, so nobody can post as you, and other
  people see your nick with a short tag from your key (k#3fa2), so look-alike nicks
  stand out.
* Private mode (the default): every connection goes through Tor. Your portal is a
  Tor onion service, and it reaches others through Tor too, so nobody you chat with
  (and nobody watching the network) learns your IP address. Nothing is announced on
  the DHT or your LAN and no router port is opened. Portals find each other from
  addresses you add (a friend's portal address, or chat-seeds.txt) and then from the
  onion addresses other portals pass on.
* Direct mode (opt in): faster, and finds strangers by itself through the BitTorrent
  DHT and a broadcast on your home network, but the people you connect to see your IP.
* Friends: private messages are end-to-end encrypted (X25519 + AES-GCM) to your
  friend's key and signed by you. Other portals pass them along but can't read them.
* Messages travel node to node: each node checks the signature and passes new
  messages on to its other peers in that channel. Late joiners get the recent
  history from the peers they meet.

Needs: cryptography (signatures, encryption, key lock); Tor for private mode (the portal
uses Tor Browser's Tor if it's installed, or tor on the PATH, or tor/tor.exe in this
folder); libtorrent only for direct mode's DHT discovery.
"""
import base64
import collections
import hashlib
import ipaddress
import json
import os
import random
import re
import shutil
import socket
import subprocess
import sys
import threading
import time

try:
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey, Ed25519PublicKey
    from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PrivateKey, X25519PublicKey
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    from cryptography.exceptions import InvalidSignature
except Exception:  # not installed
    Ed25519PrivateKey = None
try:
    import libtorrent as lt
except Exception:
    lt = None

HERE = os.path.dirname(os.path.abspath(__file__))
PROTO = 1
NICK_RE = re.compile(r"^[A-Za-z0-9_\-\[\]\\^{}|`]{2,24}$")
CHAN_RE = re.compile(r"^#[a-z0-9][a-z0-9\-]{0,47}$")
MAX_LINE = 16 * 1024
MAX_TEXT = 500
MAX_CONN = 40
WANT_PER_CHAN = 8
LAN_PORT = 6885
LOBBY = "#lobby"
KEEP_PER_CHAN = 300
HISTORY_FILE = "chat-history.json"
DM = "@dm"
ONION_RE = re.compile(r"^[a-z2-7]{56}\.onion:\d{1,5}$")
IP_RE = re.compile(r"^[0-9a-fA-F.:]+:\d{1,5}$")
VIRT_PORT = 6883  # the port other portals use on your onion address
REMEMBER_SVC = "KHA INFOTECH PORTAL chat"
FILE_MAX = 2 * 1024 ** 3      # biggest file you can send a friend
FILE_CHUNK = 8192
PROFILE_KINDS = ("video", "tv", "radio", "listen", "book", "archive", "music")


def _dpapi(data, protect):
    """Windows: lock or unlock bytes so only this Windows user account can read them."""
    import ctypes
    from ctypes import wintypes

    class Blob(ctypes.Structure):
        _fields_ = [("cbData", wintypes.DWORD), ("pbData", ctypes.POINTER(ctypes.c_char))]
    buf = ctypes.create_string_buffer(data, len(data))
    i, o = Blob(len(data), ctypes.cast(buf, ctypes.POINTER(ctypes.c_char))), Blob()
    c = ctypes.windll.crypt32
    ok = (c.CryptProtectData if protect else c.CryptUnprotectData)(ctypes.byref(i), None, None, None, None, 0x1, ctypes.byref(o))
    if not ok:
        raise OSError("Windows wouldn't lock or unlock the saved sign-in")
    try:
        return ctypes.string_at(o.pbData, o.cbData)
    finally:
        ctypes.windll.kernel32.LocalFree(o.pbData)


def _downloads():
    d = os.path.join(os.path.expanduser("~"), "Downloads")
    return os.path.join(d if os.path.isdir(d) else os.path.expanduser("~"), "KHA Portal")


def find_tor():
    home = os.path.expanduser("~")
    from paths import DATA_DIR
    c = [os.environ.get("TOR_PATH"), os.path.join(HERE, "tor", "tor.exe"), os.path.join(HERE, "tor", "tor"),
         os.path.join(DATA_DIR, "tor", "tor.exe"), os.path.join(DATA_DIR, "tor", "tor"), shutil.which("tor")]
    for base in (os.path.join(home, "Desktop", "Tor Browser"), os.path.join(home, "OneDrive", "Desktop", "Tor Browser"),
                 os.path.join(os.environ.get("LOCALAPPDATA", ""), "Tor Browser"), r"C:\Program Files\Tor Browser", r"C:\Program Files (x86)\Tor Browser"):
        c.append(os.path.join(base, "Browser", "TorBrowser", "Tor", "tor.exe"))
    c.append("/Applications/Tor Browser.app/Contents/MacOS/Tor/tor")
    c.append(os.path.join(home, ".local", "share", "torbrowser", "tbb", "x86_64", "tor-browser", "Browser", "TorBrowser", "Tor", "tor"))
    for p in c:
        if p and os.path.isfile(p):
            return p
    return None


def _recvn(s, n):
    b = b""
    while len(b) < n:
        x = s.recv(n - len(b))
        if not x:
            raise OSError("closed")
        b += x
    return b


def socks_connect(host, port, socks, timeout=90):
    """Open a TCP connection through Tor's SOCKS5 port. The name is resolved by Tor, never locally."""
    s = socket.create_connection(socks, timeout=timeout)
    try:
        s.sendall(b"\x05\x01\x00")
        if _recvn(s, 2) != b"\x05\x00":
            raise OSError("Tor refused the connection")
        hb = host.encode("idna")
        s.sendall(b"\x05\x01\x00\x03" + bytes([len(hb)]) + hb + int(port).to_bytes(2, "big"))
        r = _recvn(s, 4)
        if r[1] != 0:
            raise OSError(f"Tor couldn't reach it (code {r[1]})")
        _recvn(s, {1: 4, 4: 16}.get(r[3]) or _recvn(s, 1)[0])
        _recvn(s, 2)
        s.settimeout(None)
        return s
    except Exception:
        s.close()
        raise


MEET_HOST = "ntfy.sh"                       # a free public message board, reached only through Tor
MEET_TOPIC = "8d3ea61b5578dc079f1e2d98"  # random name, nothing to say whose it is; portals post their onion address here


def tor_https(socks, host, path, method="GET", body=b"", timeout=60):
    """A small HTTPS request through Tor (HTTP/1.0, so no chunking). The site sees a Tor exit, never your IP."""
    import ssl
    ctx = ssl.create_default_context()
    try:
        import certifi
        ctx.load_verify_locations(certifi.where())
    except Exception:
        pass
    raw = socks_connect(host, 443, socks, timeout=timeout)
    raw.settimeout(timeout)
    s = ctx.wrap_socket(raw, server_hostname=host)
    try:
        hdr = f"{method} {path} HTTP/1.0\r\nHost: {host}\r\nUser-Agent: kha-portal\r\nContent-Length: {len(body)}\r\nConnection: close\r\n\r\n"
        s.sendall(hdr.encode() + body)
        out = b""
        while len(out) < 2_000_000:
            x = s.recv(65536)
            if not x:
                break
            out += x
    finally:
        s.close()
    head, _, data = out.partition(b"\r\n\r\n")
    code = int((head.split(b" ") + [b"0", b"0"])[1] or 0)
    if code != 200:
        raise OSError(f"{host} answered {code}")
    return data


CODE_RE = re.compile(r"^[A-Z2-7]{10}$")


def short_code(pub):
    """A friend code you can read out: 10 letters and digits from a hash of the public key, like K7Q2M-X9PDA."""
    c = base64.b32encode(hashlib.sha256(b"friend-code" + bytes.fromhex(pub)).digest()).decode()[:10]
    return c[:5] + "-" + c[5:]


def now_ms():
    return int(time.time() * 1000)


def canon(d):
    return json.dumps(d, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()


def chan_key(ch):
    return hashlib.sha1(f"kha-infotec-portal/chat/v{PROTO}/{ch}".encode()).digest()


def short(pub):
    return pub[:4]


def _private(ip):
    try:
        a = ipaddress.ip_address(ip)
        return a.is_private or a.is_loopback or a.is_link_local
    except ValueError:
        return True


class ChatError(Exception):
    pass


class Node:
    def __init__(self, folder=None, port=None):
        if folder is None:
            from paths import DATA_DIR as folder
        self.folder = folder
        self.idfile = os.path.join(folder, "chat-identity.json")
        self.port = int(port or os.environ.get("CHAT_PORT") or 6883)
        self.key = None          # Ed25519PrivateKey once signed in
        self.pub = ""
        self.nick = ""
        self.lock = threading.RLock()
        self.cond = threading.Condition(self.lock)
        self.events = collections.deque(maxlen=3000)
        self.seq = 0
        self.joined = set()
        self.history = collections.defaultdict(lambda: collections.deque(maxlen=KEEP_PER_CHAN))
        self.seen = collections.OrderedDict()
        self.presence = collections.defaultdict(dict)   # ch -> pub -> (nick, ts)
        self.heard = {}   # friend pub -> when a private message from them last arrived
        self.hiddenp = set()  # people who set their account to private
        self.codebook = {}  # short friend code -> (pub, xpub, nick), from everyone's "here" (private accounts too)
        self.xpubs = {}   # pub -> their public encryption key, from their "here" (so you can add anyone online)
        self.fr_try = {}  # friend address -> (next try, gap)
        self.conns = {}          # Conn -> None
        self.dialing = set()     # addresses being dialled now
        self.known = {}          # "ip:port" -> {"chans": set, "last": t, "fail": n, "src": str}
        self.running = False
        self.dht = None
        self.dht_note = ""
        self.listen_ok = False
        self.node_id = os.urandom(8).hex()
        self.xkey = None         # X25519 key for private messages
        self.xpub = ""
        self.settings = self._load_json("chat-settings.json", {"mode": "tor"})
        self.mode = self.settings.get("mode") if self.settings.get("mode") in ("tor", "direct") else "tor"
        self.tor = None          # the Tor process we started
        self.tor_note = ""
        self.socks = None
        self.meet_note = ""
        self.onion = ""          # our own onion address, host:port
        self.friends = self._load_json("chat-friends.json", {})   # pub -> {nick, xpub, addr}
        self.dms = collections.defaultdict(list)                 # other pub -> [{...}]
        self.requests = {}                                         # pub -> {nick, xpub} of people who wrote but aren't friends
        self._adds = set()                                         # friend-add notices already shown
        self.profiles = {}                                         # pub -> public profile someone shares
        self.files = {}                                            # transfer id -> file you're sending or getting
        self._load_history()

    # ---------- account ----------
    def available(self):
        return Ed25519PrivateKey is not None

    def account(self):
        try:
            with open(self.idfile) as f:
                d = json.load(f)
            return {"nick": d["nick"], "pub": d["pub"]}
        except Exception:
            return None

    def _kdf(self, password, salt):
        return hashlib.scrypt(password.encode(), salt=salt, n=2 ** 14, r=8, p=1, dklen=32)

    def create(self, nick, password, remember=False):
        if not self.available():
            raise ChatError("The chat needs the 'cryptography' package: run start-kha-portal.bat again, or python -m pip install cryptography")
        if self.account():
            raise ChatError("There's already an account on this computer. Sign in, or delete chat-identity.json to start over.")
        if not NICK_RE.match(nick or ""):
            raise ChatError("Nicks are 2 to 24 letters, numbers, - or _")
        if len(password or "") < 6:
            raise ChatError("Use a password of at least 6 characters")
        key, xkey = Ed25519PrivateKey.generate(), X25519PrivateKey.generate()
        self._save_identity(nick, key, xkey, password)
        if remember:
            self._remember_save(key.private_bytes_raw() + xkey.private_bytes_raw(), key.public_key().public_bytes_raw().hex())
        self._unlock(key, nick, key.public_key().public_bytes_raw().hex(), xkey)

    def quick_start(self, nick):
        """First launch: just a name. The keys are locked with a random password and kept signed in on this computer
        (Windows locks them to your Windows account, a Mac to your keychain). Set your own password later to move computers."""
        import secrets
        pw = secrets.token_urlsafe(18)
        self.create(nick, pw, remember=False)
        ok = self._remember_save(self.key.private_bytes_raw() + self.xkey.private_bytes_raw(), self.pub)
        return {"password": "" if ok else pw}

    def set_password(self, old, new):
        """Change the password (or set one after a quick start). Needs to be signed in."""
        if not self.key:
            raise ChatError("Sign in first")
        if len(new or "") < 6:
            raise ChatError("Use a password of at least 6 characters")
        self._save_identity(self.nick, self.key, self.xkey, new)

    def _save_identity(self, nick, key, xkey, password):
        pub = key.public_key().public_bytes_raw().hex()
        xpub = xkey.public_key().public_bytes_raw().hex()
        salt, nonce = os.urandom(16), os.urandom(12)
        box = AESGCM(self._kdf(password, salt)).encrypt(nonce, key.private_bytes_raw() + xkey.private_bytes_raw(), pub.encode())
        d = {"v": 2, "nick": nick, "pub": pub, "xpub": xpub, "salt": salt.hex(), "nonce": nonce.hex(), "box": box.hex()}
        tmp = self.idfile + ".tmp"
        with open(tmp, "w") as f:
            json.dump(d, f, indent=1)
        os.replace(tmp, self.idfile)
        try:
            os.chmod(self.idfile, 0o600)
        except OSError:
            pass

    def login(self, password, remember=False):
        if not self.available():
            raise ChatError("The chat needs the 'cryptography' package: run start-kha-portal.bat again")
        try:
            with open(self.idfile) as f:
                d = json.load(f)
        except FileNotFoundError:
            raise ChatError("No account on this computer yet. Make one first.")
        try:
            seed = AESGCM(self._kdf(password or "", bytes.fromhex(d["salt"]))).decrypt(bytes.fromhex(d["nonce"]), bytes.fromhex(d["box"]), d["pub"].encode())
        except Exception:
            raise ChatError("Wrong password")
        key = Ed25519PrivateKey.from_private_bytes(seed[:32])
        if len(seed) >= 64:
            xkey = X25519PrivateKey.from_private_bytes(seed[32:64])
        else:  # an account made before private messages: add a key for them
            xkey = X25519PrivateKey.generate()
            self._save_identity(d["nick"], key, xkey, password)
        if remember:
            self._remember_save(key.private_bytes_raw() + xkey.private_bytes_raw(), d["pub"])
        else:
            self._remember_clear()
        self._unlock(key, d["nick"], d["pub"], xkey)

    # ---------- staying signed in ----------
    def _remember_file(self):
        return os.path.join(self.folder, "chat-remember.bin")

    def _remember_save(self, seed, pub):
        """Keep the unlocked keys so the portal signs you in by itself. Windows locks them to your Windows account,
        a Mac keeps them in your keychain; elsewhere they sit in a file only you can read."""
        try:
            if sys.platform == "win32":
                data = b"W" + _dpapi(seed, True)
            elif sys.platform == "darwin":
                subprocess.run(["security", "add-generic-password", "-U", "-a", pub, "-s", REMEMBER_SVC, "-w", seed.hex()],
                               check=True, capture_output=True, timeout=20)
                data = b"K"
            else:
                data = b"F" + seed
            tmp = self._remember_file() + ".tmp"
            with open(tmp, "wb") as f:
                f.write(data)
            try:
                os.chmod(tmp, 0o600)
            except OSError:
                pass
            os.replace(tmp, self._remember_file())
            return True
        except Exception as e:
            self._event({"type": "sys", "text": f"Couldn't keep you signed in on this computer ({e.__class__.__name__}). You'll be asked for your password next time."})
            return False

    def _remember_load(self, pub):
        try:
            with open(self._remember_file(), "rb") as f:
                data = f.read()
        except OSError:
            return None
        try:
            if data[:1] == b"W" and sys.platform == "win32":
                return _dpapi(data[1:], False)
            if data[:1] == b"K" and sys.platform == "darwin":
                r = subprocess.run(["security", "find-generic-password", "-a", pub, "-s", REMEMBER_SVC, "-w"], capture_output=True, text=True, timeout=20)
                return bytes.fromhex(r.stdout.strip()) if r.returncode == 0 else None
            if data[:1] == b"F":
                return data[1:]
        except Exception:
            return None
        return None

    def _remember_clear(self):
        acct = self.account()
        try:
            os.remove(self._remember_file())
        except OSError:
            pass
        if sys.platform == "darwin" and acct:
            try:
                subprocess.run(["security", "delete-generic-password", "-a", acct["pub"], "-s", REMEMBER_SVC], capture_output=True, timeout=20)
            except Exception:
                pass

    def remembered(self):
        return os.path.exists(self._remember_file())

    def auto_login(self):
        """Sign in by itself if you ticked 'Keep me signed in'."""
        acct = self.account()
        if not acct or self.key or not self.available() or not self.remembered():
            return False
        seed = self._remember_load(acct["pub"])
        if not seed or len(seed) < 64:
            return False
        try:
            key = Ed25519PrivateKey.from_private_bytes(seed[:32])
            if key.public_key().public_bytes_raw().hex() != acct["pub"]:
                return False
            self._unlock(key, acct["nick"], acct["pub"], X25519PrivateKey.from_private_bytes(seed[32:64]))
            return True
        except Exception:
            return False

    def logout(self):
        self._remember_clear()
        with self.lock:
            for ch in list(self.joined):
                self.part(ch)
            self.key, self.pub, self.nick, self.xkey, self.xpub = None, "", "", None, ""
            self.dms.clear()
            self.requests.clear()
        self._event({"type": "sys", "text": "Signed out of the portal chat"})

    def _unlock(self, key, nick, pub, xkey):
        with self.lock:
            self.key, self.nick, self.pub = key, nick, pub
            self.xkey, self.xpub = xkey, xkey.public_key().public_bytes_raw().hex()
            for p in list(self.history[DM]):  # private messages that arrived while we were away
                self._open_dm(p["m"], False)
        self.start()
        self.join(LOBBY, quiet=True)
        with self.lock:
            ready = [c for c in self.conns if c.ready]
        for c in ready:
            self._who(c)
        self._profile_send()
        self._event({"type": "sys", "text": f"Signed in as {nick}#{short(pub)}"})

    def status(self):
        with self.lock:
            peers = [c for c in self.conns if c.ready]
            users = {ch: sorted({(n, p[:4]) for p, (n, t) in self.presence[ch].items() if time.time() - t < 200}) for ch in self.joined}
            seen = dict(self.heard)
            for ch in self.presence:
                for p, (n, t) in self.presence[ch].items():
                    seen[p] = max(seen.get(p, 0), t)
            for p, f in self.profiles.items():
                seen[p] = max(seen.get(p, 0), f.get("seen", 0))
            for c in peers:
                if getattr(c, "pub", None):
                    seen[c.pub] = time.time()
            friends = [{"pub": p, "nick": f.get("nick", "?"), "tag": p[:4], "online": time.time() - seen.get(p, 0) < 200,
                        "direct": any(getattr(c, "pub", None) == p for c in peers),
                        "unread": sum(1 for m in self.dms.get(p, []) if not m["mine"] and not m.get("read"))} for p, f in self.friends.items()]
            reqs = [{"pub": p, "nick": r["nick"], "tag": p[:4]} for p, r in self.requests.items() if p not in self.friends]
            here = {}
            for ch in self.presence:
                for p, (n, t) in self.presence[ch].items():
                    if time.time() - t < 200 and (p not in here or here[p] < t):
                        here[p] = t
            names = {p: n for ch in self.presence for p, (n, t) in self.presence[ch].items()}
            pubs = {p for p in here} | {p for p, f in self.profiles.items() if f.get("on") and time.time() - f["seen"] < 200}
            online = sorted(({"pub": p, "nick": (self.profiles.get(p) or {}).get("nick") or names.get(p, "?"), "tag": p[:4],
                              "now": (self.profiles.get(p) or {}).get("now", "") if (self.profiles.get(p) or {}).get("on") else "",
                              "public": bool((self.profiles.get(p) or {}).get("on")), "canAdd": bool(self.xpubs.get(p) or (self.profiles.get(p) or {}).get("x")),
                              "asked": p in self.requests}
                             for p in pubs if p != self.pub and p not in self.friends and p not in self.hiddenp), key=lambda x: x["nick"].lower())[:300]
            return {"available": self.available(), "account": self.account(), "signedIn": bool(self.key), "nick": self.nick,
                    "tag": short(self.pub) if self.pub else "", "port": self.port, "listening": self.listen_ok,
                    "mode": self.mode, "tor": self.tor_note, "address": self.onion if self.mode == "tor" else "",
                    "code": self.friend_code() if self.key else "", "codeLong": self.friend_code_long() if self.key else "", "friends": friends, "requests": reqs, "online": online,
                    "public": bool(self.settings.get("public")), "hidden": bool(self.settings.get("hidden")), "remembered": self.remembered(),
                    "peers": len(peers), "known": len(self.known), "dht": self.dht_note if self.mode == "direct" else "", "meet": self.meet_note if self.meet_on() else "off",
                    "joined": sorted(self.joined), "users": {ch: [f"{n}#{t}" for n, t in u] for ch, u in users.items()}, "seq": self.seq}

    # ---------- channels ----------
    def join(self, ch, quiet=False):
        ch = self._chan(ch)
        if not self.key:
            raise ChatError("Sign in to the portal chat first")
        with self.lock:
            new = ch not in self.joined
            self.joined.add(ch)
        if new:
            self._broadcast_chans()
            self._here(ch)
            self._dht_announce(ch)
            if not quiet:
                self._event({"type": "sys", "ch": ch, "text": f"Joined {ch} on the portal network"})
        with self.lock:
            return [m for m in self.history[ch]][-100:]

    def part(self, ch):
        ch = self._chan(ch)
        with self.lock:
            if ch == LOBBY or ch not in self.joined:
                return
            self.joined.discard(ch)
        self._broadcast_chans()

    def say(self, ch, text, kind="say"):
        ch = self._chan(ch)
        text = (text or "").replace("\r", " ").replace("\n", " ").strip()
        if not self.key:
            raise ChatError("Sign in to the portal chat first")
        if not text:
            return
        if len(text) > MAX_TEXT:
            raise ChatError(f"Messages can be up to {MAX_TEXT} characters")
        if ch not in self.joined:
            self.join(ch, quiet=True)
        body = {"v": PROTO, "t": "msg", "ch": ch, "nick": self.nick, "pub": self.pub, "ts": now_ms(), "text": text, "kind": "me" if kind == "me" else "say", "n": os.urandom(4).hex()}
        self._accept({"t": "msg", "m": body, "sig": self._sign(body)}, None)

    def peer(self, addr):
        addr = (addr or "").strip()
        if addr.endswith(".onion"):
            addr += f":{VIRT_PORT}"
        host, _, port = addr.rpartition(":")
        host = host.strip("[]").lower()
        if not host or not port.isdigit():
            raise ChatError("Give a portal address, like abc…xyz.onion or 203.0.113.5:6883")
        if host.endswith(".onion") and self.mode != "tor":
            raise ChatError("That's a private (Tor) address. Switch the chat to private mode to reach it.")
        with self.lock:
            self.known.setdefault(f"{host}:{int(port)}", {"chans": set(), "last": 0, "fail": 0, "src": "manual"})
        threading.Thread(target=self._dial, args=(host, int(port)), daemon=True).start()

    def wait_events(self, since, timeout=20):
        end = time.time() + timeout
        with self.cond:
            while self.seq <= since and time.time() < end:
                self.cond.wait(max(0.1, end - time.time()))
            return [e for e in self.events if e["seq"] > since], self.seq

    # ---------- friends and private messages ----------
    def friend_code(self):
        return short_code(self.pub) if self.pub else ""

    def friend_code_long(self):
        """The old full code (works even when nobody else is online to look the short one up)."""
        return ":".join([self.nick, self.pub, self.xpub] + ([self.onion] if self.mode == "tor" and self.onion else []))

    def _wanted_found(self, c):
        try:
            self.add_friend(c)
        except ChatError:
            pass

    def add_friend(self, code, nick=None):
        raw = (code or "").strip()
        short_addr = ""
        sc = re.sub(r"[\s-]", "", raw).upper().replace("0", "O").replace("1", "I").replace("8", "B")
        if CODE_RE.match(sc):
            hit = self.codebook.get(sc[:5] + "-" + sc[5:])
            if not hit:
                with self.lock:
                    want = self.settings.setdefault("wanted", {})
                    want[sc[:5] + "-" + sc[5:]] = int(time.time())
                    self._save_json("chat-settings.json", self.settings)
                raise ChatError("They aren't online right now. Your portal will keep looking and adds them as soon as they come online.")
            code = hit[0]
            short_addr = hit[3] if len(hit) > 3 else ""
            with self.lock:
                if hit[0] not in self.xpubs:
                    self.xpubs[hit[0]] = hit[1]
                (self.settings.get("wanted") or {}).pop(sc[:5] + "-" + sc[5:], None)
                self._save_json("chat-settings.json", self.settings)
            if not nick and NICK_RE.match(hit[2] or ""):
                nick = hit[2]
        parts = (code or "").strip().split(":")
        if parts and parts[0] == "kha1":
            parts = parts[1:]   # codes from older portals
        if len(parts) >= 3 and re.fullmatch(r"[0-9a-f]{64}", parts[1]) and re.fullmatch(r"[0-9a-f]{64}", parts[2]):
            fnick, pub, xpub, addr = parts[0], parts[1], parts[2], ":".join(parts[3:])
        elif len(parts) == 1 and (code or "").strip() in self.requests:
            pub = code.strip(); r = self.requests[pub]; fnick, xpub, addr = r["nick"], r["xpub"], r.get("addr", "")
        elif len(parts) == 1 and (code or "").strip() in self.profiles and self.profiles[code.strip()].get("x"):
            pub = code.strip(); r = self.profiles[pub]; fnick, xpub, addr = r["nick"], r["x"], r.get("a", "")
        elif len(parts) == 1 and (code or "").strip() in self.xpubs:
            pub = code.strip(); xpub, addr = self.xpubs[pub], ""
            fnick = next((n for ch in self.presence for p, (n, t) in self.presence[ch].items() if p == pub), "friend")
        else:
            raise ChatError("That isn't a friend code. It looks like K7Q2M-X9PDA.")
        if not re.fullmatch(r"[0-9a-f]{64}", pub) or not re.fullmatch(r"[0-9a-f]{64}", xpub):
            raise ChatError("That friend code is damaged. Ask for it again.")
        if pub == self.pub:
            raise ChatError("That's your own code")
        addr = addr or short_addr
        fnick = nick if nick and NICK_RE.match(nick) else fnick if NICK_RE.match(fnick or "") else "friend"
        with self.lock:
            self.friends[pub] = {"nick": fnick, "xpub": xpub, "addr": addr if ONION_RE.match(addr or "") else ""}
            self.requests.pop(pub, None)
            self._save_json("chat-friends.json", self.friends)
        if self.friends[pub]["addr"]:
            self.peer(self.friends[pub]["addr"])
        if self.key:  # tell them, privately, that you added them (their portal plays the friend sound)
            try:
                self._send_dm(pub, {"add": 1})
            except Exception:
                pass
        return pub

    def remove_friend(self, pub):
        with self.lock:
            self.friends.pop(pub, None)
            self._save_json("chat-friends.json", self.friends)

    def _share_clean(self, sh):
        """Something to watch or listen to, sent to a friend: a title page in the portal, or a playable item."""
        if not isinstance(sh, dict):
            return None
        if sh.get("kind") == "title":
            go = str(sh.get("go") or "")
            if not re.fullmatch(r"networks:/item/[a-z]{2,12}/[A-Za-z0-9:._%-]{1,120}", go):
                return None
            po = sh.get("poster") if isinstance(sh.get("poster"), str) and re.match(r"^https://", sh.get("poster") or "") and len(sh["poster"]) < 500 else ""
            return {"kind": "title", "go": go, "name": str(sh.get("name") or "")[:150], "poster": po, "year": str(sh.get("year") or "")[:12], "type": str(sh.get("type") or "")[:12]}
        if sh.get("kind") == "media":
            c = self._party_clean({"op": "invite", "item": sh.get("item")})
            return {"kind": "media", "item": c["item"]} if c and c.get("item") else None
        return None

    def dm(self, pub, text, url="", share=None):
        if not self.key:
            raise ChatError("Sign in to the portal chat first")
        f = self.friends.get(pub)
        if not f:
            raise ChatError("Add them as a friend first")
        text = (text or "").replace("\r", " ").strip()[:MAX_TEXT * 4]
        url = (url or "").strip()
        if url and not re.match(r"^https?://", url):
            url = ""
        sh = self._share_clean(share) if share else None
        if share and not sh:
            raise ChatError("That can't be sent to a friend")
        if not text and not url and not sh:
            return
        self._send_dm(pub, {"text": text, "url": url[:2000], **({"share": sh} if sh else {})})

    @staticmethod
    def _party_clean(p):
        """Watch-party messages carry what is playing and where, nothing else."""
        if not isinstance(p, dict):
            return None
        op = p.get("op")
        if op not in ("invite", "join", "play", "pause", "seek", "leave"):
            return None
        out = {"op": op, "id": str(p.get("id", ""))[:40], "t": max(0.0, min(float(p.get("t") or 0), 10 ** 6)) if isinstance(p.get("t"), (int, float)) else 0.0}
        it = p.get("item")
        if op == "invite" and isinstance(it, dict):
            ok = lambda u: isinstance(u, str) and (re.match(r"^https?://", u) or re.fullmatch(r"/api/torrent/[0-9a-f]{40}/\d{1,4}", u)) and len(u) < 2000
            item = {k: str(it.get(k, ""))[:300] for k in ("type", "name", "id", "kind", "logo", "show") if it.get(k)}
            item["url"] = it.get("url") if ok(it.get("url")) else ""
            if isinstance(it.get("streams"), list):
                item["streams"] = [{"src": s.get("src"), "play": s.get("src")} for s in it["streams"][:6] if isinstance(s, dict) and ok(s.get("src"))]
            if not item["url"] and not item.get("streams"):
                return None
            out["item"] = item
        return out

    def party(self, pub, p):
        if not self.key:
            raise ChatError("Sign in to the portal chat first")
        if pub not in self.friends:
            raise ChatError("Watch parties are for friends")
        c = self._party_clean(p)
        if not c:
            raise ChatError("That can't be shared in a watch party")
        self._send_dm(pub, {"party": c})

    def _send_dm(self, pub, fields):
        f = self.friends[pub]
        extra = {"a": self.onion} if self.mode == "tor" and self.onion and ONION_RE.match(self.onion) else {}
        inner = canon({**fields, "to": pub, "from_x": self.xpub, **extra})
        keys = [self._seal(f["xpub"], inner), self._seal(self.xpub, inner)]
        body = {"v": PROTO, "t": "dm", "ch": DM, "nick": self.nick, "pub": self.pub, "ts": now_ms(), "keys": keys}
        self._accept({"t": "dm", "m": body, "sig": self._sign(body)}, None)

    def dm_log(self, pub):
        with self.lock:
            for m in self.dms.get(pub, []):
                m["read"] = True
            return list(self.dms.get(pub, []))[-200:]

    def _seal(self, xpub_hex, data):
        eph = X25519PrivateKey.generate()
        shared = eph.exchange(X25519PublicKey.from_public_bytes(bytes.fromhex(xpub_hex)))
        epub = eph.public_key().public_bytes_raw()
        k = hashlib.sha256(b"kha-dm-v1" + shared + epub + bytes.fromhex(xpub_hex)).digest()
        n = os.urandom(12)
        return {"to": hashlib.sha256(bytes.fromhex(xpub_hex)).hexdigest()[:16], "e": epub.hex(), "n": n.hex(), "b": AESGCM(k).encrypt(n, data, None).hex()}

    def _open_dm(self, m, notify=True):
        """Try to read a private message. Returns True if it was for us (or from us)."""
        if not self.xkey:
            return False
        mine = hashlib.sha256(bytes.fromhex(self.xpub)).hexdigest()[:16]
        for k in m.get("keys", []):
            if k.get("to") != mine:
                continue
            try:
                shared = self.xkey.exchange(X25519PublicKey.from_public_bytes(bytes.fromhex(k["e"])))
                key = hashlib.sha256(b"kha-dm-v1" + shared + bytes.fromhex(k["e"]) + bytes.fromhex(self.xpub)).digest()
                d = json.loads(AESGCM(key).decrypt(bytes.fromhex(k["n"]), bytes.fromhex(k["b"]), None))
            except Exception:
                continue
            sent = m["pub"] == self.pub
            other = d.get("to") if sent else m["pub"]
            if not isinstance(other, str) or not re.fullmatch(r"[0-9a-f]{64}", other):
                return False
            where = d.get("a") if isinstance(d.get("a"), str) and ONION_RE.match(d.get("a") or "") else ""
            if not sent and other not in self.friends:
                if re.fullmatch(r"[0-9a-f]{64}", d.get("from_x") or ""):
                    self.requests[other] = {"nick": m["nick"], "xpub": d["from_x"], "addr": where}
            if not sent and other in self.friends:
                self.heard[other] = max(self.heard.get(other, 0), time.time() if now_ms() - m["ts"] < 300_000 else 0)
                f = self.friends[other]
                if where and f.get("addr") != where and self.mode == "tor":
                    f["addr"] = where  # where their portal lives now, so we can reach them directly
                    self.known.setdefault(where, {"chans": set(), "last": 0, "fail": 0, "src": "friend"})
                    self._save_json("chat-friends.json", self.friends)
            if d.get("party"):  # watch-party sync, not a message; only from friends
                c = self._party_clean(d.get("party"))
                if c and not sent and notify and other in self.friends:
                    self._event({"type": "party", "pub": other, "nick": m["nick"], "tag": m["pub"][:4], "ts": m["ts"], "party": c})
                return True
            if d.get("file") or d.get("facc") or d.get("fdone"):  # file transfer handshakes, only between friends
                if not sent and notify and other in self.friends:
                    self._file_dm(other, d)
                return True
            if d.get("add"):  # a friend-add notice, not a message
                if not sent and notify and m["ts"] not in self._adds:
                    self._adds.add(m["ts"])
                    self._event({"type": "friend_add", "pub": other, "nick": m["nick"], "tag": m["pub"][:4], "ts": m["ts"], "friend": other in self.friends})
                return True
            item = {"pub": other, "nick": m["nick"], "tag": m["pub"][:4], "ts": m["ts"], "text": str(d.get("text", ""))[:MAX_TEXT * 4],
                    "url": d.get("url") if isinstance(d.get("url"), str) and re.match(r"^https?://", d.get("url") or "") else "", "mine": sent}
            sh = self._share_clean(d.get("share")) if d.get("share") else None
            if sh:
                item["share"] = sh
            lst = self.dms[other]
            if any(x["ts"] == item["ts"] and x["text"] == item["text"] and x["mine"] == sent for x in lst):
                return True
            lst.append(item)
            lst.sort(key=lambda x: x["ts"])
            del lst[:-500]
            if notify:
                self._event({"type": "dm", **item, "friend": other in self.friends})
            return True
        return False

    # ---------- public profiles ----------
    @staticmethod
    def _recent_clean(recent):
        out = []
        for r in recent if isinstance(recent, list) else []:
            if not isinstance(r, dict) or r.get("k") not in PROFILE_KINDS:
                continue
            n = str(r.get("n") or "").replace("\n", " ").strip()[:80]
            u = r.get("u") if isinstance(r.get("u"), str) and re.match(r"^https://", r.get("u") or "") and len(r["u"]) <= 300 else ""
            if n:
                out.append({"k": r["k"], "n": n, "u": u})
            if len(out) >= 12:
                break
        return out

    def set_hidden(self, hidden):
        """Private account: you don't show under Online now, and people can only add you with your friend code."""
        self.settings["hidden"] = bool(hidden)
        self._save_json("chat-settings.json", self.settings)
        for ch in list(self.joined):
            self._here(ch)

    def set_profile(self, public, recent=None, now=""):
        """Public: people see you as online and can open your profile (what you watched and listened to lately). Off by default."""
        self.settings["public"] = bool(public)
        if recent is not None:
            self.settings["recent"] = self._recent_clean(recent)
        self.settings["now"] = str(now or "")[:80]
        self._save_json("chat-settings.json", self.settings)
        self._profile_send()

    def _profile_send(self):
        if not self.key:
            return
        on = bool(self.settings.get("public"))
        body = {"v": PROTO, "t": "prof", "ch": LOBBY, "nick": self.nick, "pub": self.pub, "ts": now_ms(), "on": 1 if on else 0}
        if on:
            body.update(x=self.xpub, a=self.onion if self.mode == "tor" and self.onion else "", now=self.settings.get("now", ""), r=list(self.settings.get("recent") or []))
            while len(canon(body)) > 3800 and body["r"]:
                body["r"].pop()
        self._accept({"t": "prof", "m": body, "sig": self._sign(body)}, None)

    def profile(self, pub):
        with self.lock:
            f = self.profiles.get(pub)
            if pub == self.pub:
                f = {"nick": self.nick, "on": 1 if self.settings.get("public") else 0, "r": self.settings.get("recent") or [], "now": self.settings.get("now", ""), "seen": time.time()}
            if not f or not f.get("on"):
                return {"pub": pub, "public": False, "friend": pub in self.friends}
            return {"pub": pub, "nick": f["nick"], "tag": pub[:4], "public": True, "online": time.time() - f["seen"] < 200,
                    "now": f.get("now", ""), "recent": f.get("r", []), "friend": pub in self.friends, "me": pub == self.pub, "canAdd": bool(f.get("x"))}

    # ---------- sending files to friends ----------
    def _who(self, conn):
        """Tell a portal we're connected to which account we are, so files for us can come straight down this link."""
        if not self.key or not conn.peer_id:
            return
        body = {"t": "who", "pub": self.pub, "nick": self.nick, "to": conn.peer_id, "ts": now_ms()}
        conn.send((json.dumps({"t": "who", "m": body, "sig": self._sign(body)}) + "\n").encode())

    def _file_ev(self, f, **extra):
        self._event({"type": "file", "id": f["id"], "pub": f["pub"], "nick": self.friends.get(f["pub"], {}).get("nick", "?"), "name": f["name"], "size": f["size"],
                     "done": f.get("done", 0), "state": f["state"], "dir": f["dir"], "error": f.get("error", ""), **extra})

    def files_list(self):
        with self.lock:
            return [{k: f.get(k) for k in ("id", "pub", "name", "size", "done", "state", "dir", "error")} | {"nick": self.friends.get(f["pub"], {}).get("nick", "?")}
                    for f in sorted(self.files.values(), key=lambda f: -f["t"])][:50]

    def send_file(self, pub, path, name):
        if not self.key:
            raise ChatError("Sign in to the portal chat first")
        if pub not in self.friends:
            raise ChatError("Files go to friends only")
        size = os.path.getsize(path)
        if size > FILE_MAX:
            raise ChatError("Files can be up to 2 GB")
        h = hashlib.sha256()
        with open(path, "rb") as fh:
            for b in iter(lambda: fh.read(1 << 20), b""):
                h.update(b)
        fid, key = os.urandom(8).hex(), AESGCM.generate_key(256)
        name = re.sub(r'[\\/:*?"<>|\x00-\x1f]', "_", os.path.basename(name or "file"))[:180] or "file"
        f = {"id": fid, "pub": pub, "name": name, "size": size, "sha": h.hexdigest(), "key": key, "path": path, "state": "offered", "dir": "out", "done": 0, "t": time.time()}
        with self.lock:
            self.files[fid] = f
        self._send_dm(pub, {"file": {"id": fid, "name": name, "size": size, "sha": f["sha"], "k": key.hex()}})
        self._file_ev(f)
        return fid

    def answer_file(self, fid, ok):
        f = self.files.get(fid)
        if not f or f["dir"] != "in" or f["state"] != "offered":
            raise ChatError("That file offer has gone")
        if ok:
            os.makedirs(_downloads(), exist_ok=True)
            f["path"] = os.path.join(_downloads(), f["id"] + ".part")
            f["fh"] = open(f["path"], "wb")
            f["h"] = hashlib.sha256()
            f["state"], f["next"] = "waiting", 0
        else:
            f["state"] = "declined"
        self._send_dm(f["pub"], {"facc": {"id": fid, "ok": 1 if ok else 0}})
        addr = self.friends.get(f["pub"], {}).get("addr")
        if ok and addr:
            self.peer(addr)
        self._file_ev(f)

    def cancel_file(self, fid):
        f = self.files.get(fid)
        if f and f["state"] in ("offered", "waiting", "sending", "receiving"):
            self._file_fail(f, "Cancelled", tell=True)

    def _file_fail(self, f, why, tell=False):
        f["state"], f["error"] = "failed", why
        fh = f.pop("fh", None)
        if fh:
            fh.close()
            try:
                os.remove(f["path"])
            except OSError:
                pass
        if tell:
            try:
                self._send_dm(f["pub"], {"fdone": {"id": f["id"], "ok": 0, "why": why[:80]}})
            except Exception:
                pass
        self._file_ev(f)

    def _conn_for(self, pub):
        with self.lock:
            return next((c for c in self.conns if c.ready and c.pub == pub), None)

    def _file_push(self, f):
        """Send the file straight to the friend's portal over a direct link, encrypted with a key only the two of you have."""
        pub, end = f["pub"], time.time() + 120
        f["state"] = "connecting"
        self._file_ev(f)
        c = self._conn_for(pub)
        while not c and time.time() < end and f["state"] == "connecting":
            addr = self.friends.get(pub, {}).get("addr")
            if addr:
                self.peer(addr)
            for _ in range(20):
                time.sleep(0.5)
                c = self._conn_for(pub)
                if c:
                    break
        if not c:
            if f["state"] == "connecting":
                self._file_fail(f, "Couldn't reach them directly. Both of you need the portal open; in private mode, add each other with friend codes so your portals know each other's address.", tell=True)
            return
        f["state"] = "sending"
        aes, i, last = AESGCM(f["key"]), 0, 0
        try:
            with open(f["path"], "rb") as fh:
                while f["state"] == "sending":
                    b = fh.read(FILE_CHUNK)
                    if not b:
                        break
                    n = os.urandom(12)
                    ct = aes.encrypt(n, b, f"{f['id']}:{i}".encode())
                    c.send((json.dumps({"t": "fc", "id": f["id"], "i": i, "n": n.hex(), "b": base64.b64encode(ct).decode()}) + "\n").encode())
                    if c not in self.conns:
                        raise OSError("link closed")
                    i += 1
                    f["done"] += len(b)
                    if time.time() - last > 0.5:
                        last = time.time()
                        self._file_ev(f)
            if f["state"] == "sending":
                c.send((json.dumps({"t": "fe", "id": f["id"], "i": i}) + "\n").encode())
                f["state"] = "checking"
                self._file_ev(f)
        except OSError:
            self._file_fail(f, "The link to them dropped. Try sending it again.")

    def _file_chunk(self, conn, d):
        f = self.files.get(d.get("id") if isinstance(d.get("id"), str) else "")
        if not f or f["dir"] != "in" or f["pub"] != conn.pub or f["state"] not in ("waiting", "receiving"):
            return False
        if d.get("t") == "fe":
            fh = f.pop("fh", None)
            if fh:
                fh.close()
            if f["done"] != f["size"] or f["h"].hexdigest() != f["sha"]:
                self._file_fail(f, "The file arrived damaged. Ask them to send it again.", tell=True)
                return True
            dest, k = os.path.join(_downloads(), f["name"]), 1
            while os.path.exists(dest):
                stem, ext = os.path.splitext(f["name"])
                dest, k = os.path.join(_downloads(), f"{stem} ({k}){ext}"), k + 1
            os.replace(f["path"], dest)
            f["path"], f["state"] = dest, "done"
            self._send_dm(f["pub"], {"fdone": {"id": f["id"], "ok": 1}})
            self._file_ev(f, path=dest)
            return True
        try:
            if d.get("i") != f["next"]:
                raise ValueError("out of order")
            b = AESGCM(f["key"]).decrypt(bytes.fromhex(d["n"]), base64.b64decode(d["b"]), f"{f['id']}:{f['next']}".encode())
        except Exception:
            self._file_fail(f, "The file arrived damaged. Ask them to send it again.", tell=True)
            return True
        if f["done"] + len(b) > f["size"]:
            self._file_fail(f, "They sent more than they said. Stopped.", tell=True)
            return True
        f["fh"].write(b)
        f["h"].update(b)
        f["done"] += len(b)
        f["next"] += 1
        if f["state"] != "receiving" or time.time() - f.get("ev", 0) > 0.5:
            f["state"], f["ev"] = "receiving", time.time()
            self._file_ev(f)
        return True

    def _file_dm(self, other, d):
        o, a, e = d.get("file"), d.get("facc"), d.get("fdone")
        if isinstance(o, dict):
            fid = str(o.get("id", ""))
            if not re.fullmatch(r"[0-9a-f]{16}", fid) or fid in self.files or not re.fullmatch(r"[0-9a-f]{64}", str(o.get("k", ""))) \
                    or not re.fullmatch(r"[0-9a-f]{64}", str(o.get("sha", ""))) or not isinstance(o.get("size"), int) or not 0 <= o["size"] <= FILE_MAX:
                return
            name = re.sub(r'[\\/:*?"<>|\x00-\x1f]', "_", os.path.basename(str(o.get("name") or "file")))[:180].strip(". ") or "file"
            f = {"id": fid, "pub": other, "name": name, "size": o["size"], "sha": o["sha"], "key": bytes.fromhex(o["k"]), "state": "offered", "dir": "in", "done": 0, "t": time.time()}
            self.files[fid] = f
            self._file_ev(f)
        elif isinstance(a, dict):
            f = self.files.get(str(a.get("id", "")))
            if f and f["dir"] == "out" and f["pub"] == other and f["state"] == "offered":
                if a.get("ok"):
                    threading.Thread(target=self._file_push, args=(f,), daemon=True).start()
                else:
                    f["state"] = "declined"
                    self._file_ev(f)
        elif isinstance(e, dict):
            f = self.files.get(str(e.get("id", "")))
            if f and f["pub"] == other and f["state"] not in ("done", "failed", "declined"):
                if e.get("ok") and f["dir"] == "out":
                    f["state"], f["done"] = "done", f["size"]
                    self._file_ev(f)
                elif not e.get("ok"):
                    self._file_fail(f, "They cancelled" if str(e.get("why", "")) == "Cancelled" else str(e.get("why") or "It didn't arrive")[:200])

    def set_mode(self, mode):
        if mode not in ("tor", "direct"):
            raise ChatError("Mode is tor or direct")
        self.settings["mode"] = mode
        self._save_json("chat-settings.json", self.settings)
        if self.running:
            return "Restart the portal to switch modes"
        self.mode = mode
        return ""

    def _load_json(self, name, dflt):
        try:
            with open(os.path.join(self.folder, name)) as f:
                return json.load(f)
        except Exception:
            return dflt

    def _save_json(self, name, d):
        tmp = os.path.join(self.folder, name + ".tmp")
        with open(tmp, "w") as f:
            json.dump(d, f, indent=1)
        os.replace(tmp, os.path.join(self.folder, name))

    # ---------- internals ----------
    def _chan(self, ch):
        ch = (ch or "").strip().lower()
        if not ch.startswith("#"):
            ch = "#" + ch
        if not CHAN_RE.match(ch):
            raise ChatError("Channel names are # then letters, numbers and dashes")
        return ch

    def _sign(self, body):
        return self.key.sign(canon(body)).hex()

    def _verify(self, body, sig):
        try:
            Ed25519PublicKey.from_public_bytes(bytes.fromhex(body["pub"])).verify(bytes.fromhex(sig), canon(body))
            return True
        except (InvalidSignature, ValueError, KeyError, TypeError):
            return False

    def _event(self, e):
        with self.cond:
            self.seq += 1
            e["seq"] = self.seq
            self.events.append(e)
            self.cond.notify_all()

    def _valid(self, m):
        if not isinstance(m, dict) or m.get("v") != PROTO or m.get("t") not in ("msg", "here", "dm", "prof"):
            return False
        if m["t"] == "prof":
            r = m.get("r", [])
            if m.get("ch") != LOBBY or m.get("on") not in (0, 1) or not isinstance(r, list) or len(r) > 12:
                return False
            if any(not isinstance(x, dict) or x.get("k") not in PROFILE_KINDS or not isinstance(x.get("n"), str) or not isinstance(x.get("u", ""), str) for x in r):
                return False
            if m.get("x") is not None and not re.fullmatch(r"[0-9a-f]{64}", str(m.get("x"))):
                return False
            if m.get("a") and not ONION_RE.match(str(m.get("a"))):
                return False
            if not isinstance(m.get("now", ""), str) or len(m.get("now", "")) > 80:
                return False
        if m["t"] == "dm":
            ks = m.get("keys")
            if m.get("ch") != DM or not isinstance(ks, list) or not 1 <= len(ks) <= 4:
                return False
            for k in ks:
                if not isinstance(k, dict) or not all(isinstance(k.get(x), str) for x in ("to", "e", "n", "b")) or len(k["b"]) > 6000:
                    return False
        elif not isinstance(m.get("ch"), str) or not CHAN_RE.match(m["ch"]):
            return False
        if not isinstance(m.get("nick"), str) or not NICK_RE.match(m["nick"]):
            return False
        if not isinstance(m.get("pub"), str) or len(m["pub"]) != 64:
            return False
        if not isinstance(m.get("ts"), int):
            return False
        if m["t"] == "msg" and (not isinstance(m.get("text"), str) or not m["text"].strip() or len(m["text"]) > MAX_TEXT):
            return False
        return len(canon(m)) < (16384 if m["t"] == "dm" else 4096)

    def _accept(self, pkt, src):
        """A signed packet from a peer (or from us). Check it, keep it, pass it on."""
        m, sig = pkt.get("m"), pkt.get("sig")
        if not self._valid(m) or not isinstance(sig, str):
            return False
        mid = hashlib.sha256(canon(m)).hexdigest()[:24]
        age = now_ms() - m["ts"]
        if age < -10 * 60_000 or age > 24 * 3600_000:
            return False
        with self.lock:
            if mid in self.seen:
                return True
            self.seen[mid] = 1  # claim it now, so two peers delivering it at once don't show it twice
        if not self._verify(m, sig):
            with self.lock:
                self.seen.pop(mid, None)
            return False
        with self.lock:
            if len(self.seen) > 50000:
                self.seen.popitem(last=False)
            ch = m["ch"]
            if m["t"] != "dm":
                self.presence[ch][m["pub"]] = (m["nick"], time.time() if age < 300_000 else time.time() - age / 1000)
                if m["t"] == "here":
                    if m.get("h"):
                        self.hiddenp.add(m["pub"])
                        self.xpubs.pop(m["pub"], None)
                    else:
                        self.hiddenp.discard(m["pub"])
                if m["t"] == "here" and re.fullmatch(r"[0-9a-f]{64}", str(m.get("x") or "")):
                    a = str(m.get("a") or "")
                    a = a if ONION_RE.match(a) and self.mode == "tor" and a != self.onion else ""
                    self.codebook[short_code(m["pub"])] = (m["pub"], m["x"], m.get("nick") or "friend", a)
                    if a:
                        self.known.setdefault(a, {"chans": set(), "last": 0, "fail": 0, "src": "here"})
                        f = self.friends.get(m["pub"])
                        if f is not None and f.get("addr") != a:
                            f["addr"] = a
                            self._save_json("chat-friends.json", self.friends)
                    if len(self.codebook) > 20000:
                        self.codebook.pop(next(iter(self.codebook)))
                    want = self.settings.get("wanted") or {}
                    if short_code(m["pub"]) in want and m["pub"] not in self.friends:
                        threading.Thread(target=self._wanted_found, args=(short_code(m["pub"]),), daemon=True).start()
                if m["t"] == "here" and not m.get("h") and re.fullmatch(r"[0-9a-f]{64}", str(m.get("x") or "")):
                    self.xpubs[m["pub"]] = m["x"]
                    if len(self.xpubs) > 5000:
                        self.xpubs.pop(next(iter(self.xpubs)))
            if m["t"] in ("msg", "dm"):
                self.history[ch].append({"m": m, "sig": sig})
            if m["t"] == "prof":
                old = self.profiles.get(m["pub"])
                if not old or old["ts"] <= m["ts"]:
                    self.profiles[m["pub"]] = {"nick": m["nick"], "on": m["on"], "x": m.get("x"), "a": m.get("a") or "", "r": self._recent_clean(m.get("r")),
                                               "now": m.get("now", ""), "ts": m["ts"], "seen": time.time() if age < 300_000 else time.time() - age / 1000, "pkt": pkt}
        if m["t"] == "dm":
            with self.lock:
                self._open_dm(m)
        if m["t"] == "msg" and ch in self.joined:
            self._event({"type": "msg", "ch": ch, "nick": m["nick"], "tag": short(m["pub"]), "pub": m["pub"], "ts": m["ts"], "text": m["text"],
                         "kind": m.get("kind", "say"), "mine": m["pub"] == self.pub, "old": age > 120_000})
        if age < (24 * 3600_000 if ch == DM else 600_000 if m["t"] == "prof" else 2 * 3600_000):  # pass on recent things only
            line = (json.dumps({"t": "pkt", "p": pkt}) + "\n").encode()
            with self.lock:
                targets = [c for c in self.conns if c is not src and c.ready and (ch in c.chans or ch in (LOBBY, DM))]
            for c in targets:
                c.send(line)
        return True

    def _here(self, ch):
        if not self.key:
            return
        body = {"v": PROTO, "t": "here", "ch": ch, "nick": self.nick, "pub": self.pub, "ts": now_ms()}
        if self.settings.get("hidden"):
            body["h"] = 1  # private account: leave me out of Online now (the key still lets a friend code find me)
        elif self.mode == "tor" and self.onion and ONION_RE.match(self.onion):
            body["a"] = self.onion  # so people who add me can reach me straight away
        body["x"] = self.xpub
        self._accept({"t": "here", "m": body, "sig": self._sign(body)}, None)

    def _broadcast_chans(self):
        line = (json.dumps({"t": "chans", "chans": sorted(self.joined)}) + "\n").encode()
        with self.lock:
            targets = [c for c in self.conns if c.ready]
        for c in targets:
            c.send(line)

    def _hello(self):
        h = {"t": "hello", "v": PROTO, "app": "kha-infotec-portal", "node": self.node_id, "chans": sorted(self.joined)}
        if self.mode == "tor":
            if self.onion:
                h["addr"] = self.onion  # our onion address, never an IP
        else:
            h["port"] = self.port
        return (json.dumps(h) + "\n").encode()

    # ---------- network ----------
    def start(self):
        if self.running:
            return
        self.running = True
        for a in self._seeds():
            self.known.setdefault(a, {"chans": set(), "last": 0, "fail": 0, "src": "seed"})
        for f in self.friends.values():
            if f.get("addr"):
                self.known.setdefault(f["addr"], {"chans": set(), "last": 0, "fail": 0, "src": "friend"})
        if self.mode == "tor":
            threading.Thread(target=self._tor_start, daemon=True).start()
            threading.Thread(target=self._maintain, daemon=True).start()
            threading.Thread(target=self._meet_loop, daemon=True).start()
            return
        threading.Thread(target=self._listen, daemon=True).start()
        threading.Thread(target=self._lan, daemon=True).start()
        threading.Thread(target=self._maintain, daemon=True).start()
        if lt:
            threading.Thread(target=self._dht_loop, daemon=True).start()
        else:
            self.dht_note = "libtorrent not installed: finding people over the internet is off (LAN and /connect still work)"

    def meet_on(self):
        return self.mode == "tor" and not os.environ.get("KHA_NO_MEET") and self.settings.get("meet", True)

    def _meet_loop(self):
        """Find other portals: post our onion address to a public board (through Tor) and read everyone else's.
        Only onion addresses ever go there, never an IP. A private account reads but doesn't post."""
        last_post = 0
        rounds = 0
        self.meet_note = ""
        while self.running:
            time.sleep(8)
            if not (self.meet_on() and self.socks and self.key):
                continue
            try:
                if self.onion and ONION_RE.match(self.onion) and not self.settings.get("hidden") and time.time() - last_post > 600:
                    tor_https(self.socks, MEET_HOST, "/" + MEET_TOPIC, "POST", self.onion.encode())
                    last_post = time.time()
                data = tor_https(self.socks, MEET_HOST, f"/{MEET_TOPIC}/json?poll=1&since=2h")
                found = []
                for line in data.splitlines()[-400:]:
                    try:
                        m = json.loads(line)
                    except ValueError:
                        continue
                    a = str(m.get("message", "")).strip()
                    if ONION_RE.match(a) and a != self.onion:
                        found.append(a)
                with self.lock:
                    for a in list(dict.fromkeys(reversed(found)))[:80]:   # newest first
                        k = self.known.setdefault(a, {"chans": set(), "last": 0, "fail": 0, "src": "meet"})
                        if k.get("src") == "meet" and k["fail"] >= 5 and time.time() - k.get("last", 0) > 1800:
                            k["fail"] = 3   # give a once-dead address another chance later
                self.meet_note = f"{len(set(found))} portals on the board"
            except Exception as e:
                self.meet_note = f"board unreachable ({e})"
            rounds += 1
            for _ in range(5 if rounds < 12 else 15):   # every 40 seconds for the first few minutes, then every two
                if not self.running:
                    return
                time.sleep(8)

    def _seeds(self):
        try:
            with open(os.path.join(self.folder, "chat-seeds.txt")) as f:
                out = [l.strip() for l in f if l.strip() and not l.startswith("#")]
        except OSError:
            return []
        return [a for a in out if ONION_RE.match(a) or (self.mode == "direct" and IP_RE.match(a))][:200]

    def _tor_start(self):
        exe = find_tor()
        if not exe:
            self.tor_note = ("Private mode needs Tor, which comes built into the KHA INFOTECH PORTAL app. This copy doesn't have it: "
                             "download the latest app (Help → Check for updates), or switch the chat to direct mode.")
            self._event({"type": "sys", "text": self.tor_note})
            return
        if sys.platform != "win32":   # the built-in Tor: make sure it can run (a zip can drop the run flag; macOS quarantines downloads)
            try:
                os.chmod(exe, os.stat(exe).st_mode | 0o111)
                if sys.platform == "darwin":
                    subprocess.run(["xattr", "-dr", "com.apple.quarantine", os.path.dirname(exe)], capture_output=True, timeout=10)
            except Exception:
                pass
        base = os.path.join(self.folder, "chat-tor")
        os.makedirs(os.path.join(base, "onion"), exist_ok=True)
        try:
            os.chmod(os.path.join(base, "onion"), 0o700)
        except OSError:
            pass
        socks = int(os.environ.get("CHAT_SOCKS_PORT") or 9450)
        torrc = os.path.join(base, "torrc")
        with open(torrc, "w") as f:
            f.write(f"DataDirectory {base}\nSocksPort 127.0.0.1:{socks}\nHiddenServiceDir {os.path.join(base, 'onion')}\n"
                    f"HiddenServicePort {VIRT_PORT} 127.0.0.1:{self.port}\nAvoidDiskWrites 1\nLog notice stdout\n")
        self.tor_note = "starting Tor…"
        try:
            flags = 0x08000000 if sys.platform == "win32" else 0  # no extra black window
            self.tor = subprocess.Popen([exe, "-f", torrc], cwd=os.path.dirname(exe), stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                        text=True, creationflags=flags)
        except OSError as e:
            self.tor_note = f"Couldn't start Tor ({e})"
            return
        import atexit
        atexit.register(lambda: self.tor and self.tor.poll() is None and self.tor.terminate())
        threading.Thread(target=self._listen, kwargs={"host": "127.0.0.1"}, daemon=True).start()
        for line in self.tor.stdout:
            m = re.search(r"Bootstrapped (\d+)%", line)
            if m:
                self.tor_note = f"connecting to Tor… {m.group(1)}%"
                if m.group(1) == "100":
                    break
        else:
            self.tor_note = "Tor stopped. Restart the portal to try again."
            return
        threading.Thread(target=lambda: [None for _ in self.tor.stdout], daemon=True).start()  # keep draining its log
        try:
            with open(os.path.join(base, "onion", "hostname")) as f:
                self.onion = f.read().strip() + f":{VIRT_PORT}"
        except OSError:
            self.onion = ""
        self.socks = ("127.0.0.1", socks)
        self.tor_note = "private: connected through Tor"
        self._event({"type": "sys", "text": "Connected to the portal network through Tor. Nobody you chat with can see your IP address."})

    def _listen(self, host="0.0.0.0"):
        try:
            srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            srv.bind((host, self.port))
            srv.listen(16)
            self.listen_ok = True
        except OSError as e:
            self._event({"type": "sys", "text": f"Couldn't open chat port {self.port} ({e}). Others can't reach you, but you can still reach them."})
            return
        while self.running:
            try:
                s, addr = srv.accept()
            except OSError:
                continue
            if not self._room_for(addr[0]):
                s.close()
                continue
            Conn(self, s, addr[0], inbound=True).start()

    def _room_for(self, ip):
        with self.lock:
            if len(self.conns) >= MAX_CONN:
                return False
            if self.mode == "direct" and ip not in ("127.0.0.1", "::1") and sum(1 for c in self.conns if c.ip == ip) >= 3:
                return False
        return True

    def _dial(self, host, port):
        addr = f"{host}:{port}"
        with self.lock:
            if addr in self.dialing or any(c.addr == addr for c in self.conns) or not self._room_for("x" if self.mode == "tor" else host):
                return
            self.dialing.add(addr)   # one try at a time per address: Tor circuits are slow and dear
        try:
            self._dial2(host, port, addr)
        finally:
            with self.lock:
                self.dialing.discard(addr)

    def _dial2(self, host, port, addr):
        try:
            if self.mode == "tor":
                if not self.socks:
                    return  # Tor isn't up yet; never fall back to a direct connection
                if host + ":" + str(port) == self.onion:
                    return
                s = socks_connect(host, port, self.socks, timeout=60)
            else:
                if host.endswith(".onion"):
                    return  # needs Tor
                s = socket.create_connection((host, port), timeout=8)
        except OSError:
            with self.lock:
                k = self.known.get(addr)
                if k:
                    k["fail"] += 1
            return
        c = Conn(self, s, host, inbound=False)
        c.addr = addr
        c.start()

    def _maintain(self):
        tick = 0
        while self.running:
            time.sleep(5)
            tick += 1
            if not self.key:
                continue
            with self.lock:
                for ch in list(self.presence):
                    for p, (n, t) in list(self.presence[ch].items()):
                        if time.time() - t > 600:
                            del self.presence[ch][p]
                live = {c.addr for c in self.conns}
                want = []
                for ch in self.joined:
                    have = sum(1 for c in self.conns if c.ready and ch in c.chans)
                    if have < WANT_PER_CHAN:
                        cands = [a for a, k in self.known.items() if a not in live and ch in k["chans"] and k["fail"] < 5]
                        cands += [a for a, k in self.known.items() if a not in live and k["fail"] < 5 and a not in cands]
                        want += cands[: WANT_PER_CHAN - have]
            want += self._friends_due()
            for a in dict.fromkeys(want):
                h, _, p = a.rpartition(":")
                threading.Thread(target=self._dial, args=(h, int(p)), daemon=True).start()
            if tick % 12 == 0:  # every minute
                for ch in list(self.joined):
                    self._here(ch)
                if self.settings.get("public"):
                    self._profile_send()
                with self.lock:
                    for p, f in list(self.profiles.items()):
                        if time.time() - f["seen"] > 900:
                            del self.profiles[p]
                with self.lock:
                    ready = [c for c in self.conns if c.ready]
                    pex = [a for a, k in self.known.items() if k["fail"] < 3 and (ONION_RE.match(a) or self.mode == "direct")][-40:]
                line = (json.dumps({"t": "pex", "peers": pex}) + "\n").encode()
                for c in ready:
                    c.send(line)
                self._save_history()
            if tick % 120 == 0:  # every 10 minutes
                for ch in list(self.joined):
                    self._dht_announce(ch)

    def _friends_due(self):
        """Friends' portals we aren't linked to: try again every 20 seconds at first, backing off to every 2 minutes."""
        out, t = [], time.time()
        with self.lock:
            linked_pubs = {getattr(c, "pub", None) for c in self.conns if c.ready}
            live = {c.addr for c in self.conns}
            for pub, f in self.friends.items():
                a = f.get("addr") or ""
                if not a or pub in linked_pubs or a in live:
                    if a:
                        self.fr_try.pop(a, None)
                    continue
                if a.endswith(".onion"):
                    a += f":{VIRT_PORT}"
                nxt, gap = self.fr_try.get(a, (0, 10))
                if t < nxt:
                    continue
                gap = min(gap * 2, 120)
                self.fr_try[a] = (t + gap, gap)
                self.known.setdefault(a, {"chans": set(), "last": 0, "fail": 0, "src": "friend"})["fail"] = 0
                out.append(a)
        return out

    def _lan(self):
        try:
            rx = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            rx.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            if hasattr(socket, "SO_REUSEPORT"):
                try:
                    rx.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEPORT, 1)
                except OSError:
                    pass
            rx.bind(("", LAN_PORT))
            rx.settimeout(30)
        except OSError:
            rx = None
        tx = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        tx.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
        last = 0
        while self.running:
            if self.key and time.time() - last > 30:
                last = time.time()
                try:
                    tx.sendto(json.dumps({"kha": PROTO, "node": self.node_id, "port": self.port}).encode(), ("255.255.255.255", LAN_PORT))
                except OSError:
                    pass
            if not rx:
                time.sleep(5)
                continue
            try:
                data, (ip, _) = rx.recvfrom(512)
                d = json.loads(data)
            except (OSError, ValueError):
                continue
            if d.get("kha") != PROTO or d.get("node") == self.node_id or not isinstance(d.get("port"), int) or not _private(ip):
                continue
            a = f"{ip}:{d['port']}"
            with self.lock:
                fresh = a not in self.known
                self.known.setdefault(a, {"chans": set(), "last": 0, "fail": 0, "src": "lan"})
            if fresh and self.key:
                threading.Thread(target=self._dial, args=(ip, d["port"]), daemon=True).start()

    def _dht_loop(self):
        try:
            self.dht = lt.session({
                "listen_interfaces": f"0.0.0.0:{self.port + 1}", "enable_dht": True, "enable_lsd": False,
                "enable_upnp": True, "enable_natpmp": True,
                "alert_mask": lt.alert_category.dht_operation | lt.alert_category.port_mapping,
                "dht_bootstrap_nodes": "dht.libtorrent.org:25401,router.bittorrent.com:6881,router.utorrent.com:6881,dht.transmissionbt.com:6881",
            })
            try:
                self.dht.add_port_mapping(lt.portmap_protocol.tcp, self.port, self.port)
            except Exception:
                pass
            self.dht_note = "finding people over the BitTorrent DHT"
        except Exception as e:
            self.dht_note = f"DHT off ({e})"
            return
        for ch in list(self.joined):
            self._dht_announce(ch)
        while self.running:
            self.dht.wait_for_alert(2000)
            for a in self.dht.pop_alerts():
                if isinstance(a, lt.dht_get_peers_reply_alert):
                    with self.lock:
                        chs = [ch for ch in self.joined if chan_key(ch) == bytes(a.info_hash.to_bytes())]
                        for ep in a.peers():
                            host, port = ep[0], ep[1]
                            k = self.known.setdefault(f"{host}:{port}", {"chans": set(), "last": 0, "fail": 0, "src": "dht"})
                            k["chans"].update(chs)
                elif isinstance(a, lt.portmap_alert):
                    self.dht_note = "finding people over the BitTorrent DHT; your router opened the chat port"
            if random.random() < 0.02:
                for ch in list(self.joined):
                    try:
                        self.dht.dht_get_peers(lt.sha1_hash(chan_key(ch)))
                    except Exception:
                        pass

    def _dht_announce(self, ch):
        if not self.dht:
            return
        try:
            h = lt.sha1_hash(chan_key(ch))
            self.dht.dht_announce(h, self.port, 0)
            self.dht.dht_get_peers(h)
        except Exception:
            pass

    def _sync(self, conn, chans):
        with self.lock:
            pkts = [p for ch in chans if ch in self.history for p in list(self.history[ch])[-60:]]
            pkts += [f["pkt"] for f in self.profiles.values() if f.get("on") and now_ms() - f["ts"] < 300_000][:200]
        for p in pkts:
            conn.send((json.dumps({"t": "pkt", "p": p}) + "\n").encode())

    # ---------- history on disk ----------
    def _load_history(self):
        try:
            with open(os.path.join(self.folder, HISTORY_FILE)) as f:
                d = json.load(f)
            for ch, pkts in d.items():
                for p in pkts[-KEEP_PER_CHAN:]:
                    self.history[ch].append(p)
                    self.seen[hashlib.sha256(canon(p["m"])).hexdigest()[:24]] = 1
        except Exception:
            pass

    def _save_history(self):
        with self.lock:
            d = {ch: list(q)[-KEEP_PER_CHAN:] for ch, q in self.history.items() if q}
        try:
            tmp = os.path.join(self.folder, HISTORY_FILE + ".tmp")
            with open(tmp, "w") as f:
                json.dump(d, f)
            os.replace(tmp, os.path.join(self.folder, HISTORY_FILE))
        except OSError:
            pass


class Conn:
    def __init__(self, node, sock, ip, inbound):
        self.node, self.s, self.ip, self.inbound = node, sock, ip, inbound
        self.addr = None
        self.chans = set()
        self.ready = False
        self.peer_id = None
        self.pub = None          # the account on the other end, once it has said so (signed)
        self.wlock = threading.Lock()
        self.budget, self.budget_t = 800.0, time.time()

    def start(self):
        with self.node.lock:
            self.node.conns[self] = None
        threading.Thread(target=self._run, daemon=True).start()

    def send(self, data):
        try:
            with self.wlock:
                self.s.sendall(data)
        except OSError:
            self.close()

    def close(self):
        with self.node.lock:
            self.node.conns.pop(self, None)
        try:
            self.s.close()
        except OSError:
            pass

    def _run(self):
        n = self.node
        try:
            self.s.settimeout(240)
            self.send(n._hello())
            buf = b""
            while True:
                chunk = self.s.recv(8192)
                if not chunk:
                    break
                buf += chunk
                if len(buf) > MAX_LINE and b"\n" not in buf:
                    break
                while b"\n" in buf:
                    line, buf = buf.split(b"\n", 1)
                    if line.strip() and not self._handle(line):
                        return
        except (OSError, ValueError):
            pass
        finally:
            self.close()

    def _handle(self, line):
        n = self.node
        try:
            d = json.loads(line)
        except ValueError:
            return False
        if not isinstance(d, dict):
            return False
        kind = d.get("t")
        if kind in ("fc", "fe") and self.ready and self.pub and self.pub in n.friends:
            if n._file_chunk(self, d):
                return True  # a file a friend is sending us: not counted against the chat rate limit
        t = time.time()
        # about 3 packets a second, bursts of 60. A new link gets a bigger allowance, because the other portal
        # catches us up on recent messages (up to a few hundred) as soon as it connects.
        if self.budget < 60.0:
            self.budget = min(60.0, self.budget + (t - self.budget_t) * 3)
        self.budget_t = t
        self.budget -= 1
        if self.budget < 0:
            if self.budget < -300:
                return False  # a real flood: drop the link
            return True  # over the limit: skip this one, but keep the link (dropping it cut friends off for good)
        if kind == "hello":
            if d.get("app") != "kha-infotec-portal" or d.get("v") != PROTO or d.get("node") == n.node_id or not isinstance(d.get("node"), str):
                return False  # someone else's protocol, or ourselves
            with n.lock:
                if any(c is not self and c.peer_id == d["node"] for c in n.conns):
                    return False  # already connected to that node
                self.peer_id = d["node"]
            port, oaddr = d.get("port"), d.get("addr")
            if n.mode == "tor" and isinstance(oaddr, str) and ONION_RE.match(oaddr):
                self.addr = oaddr
            elif n.mode == "direct" and isinstance(port, int) and 0 < port < 65536:
                self.addr = f"{self.ip}:{port}"
            if self.addr:
                with n.lock:
                    k = n.known.setdefault(self.addr, {"chans": set(), "last": 0, "fail": 0, "src": "peer"})
                    k["last"], k["fail"] = time.time(), 0
            self._set_chans(d.get("chans"))
            self.ready = True
            n._sync(self, (self.chans & n.joined) | {DM})
            for ch in list(n.joined):  # say we're here, so friends see us online straight away
                n._here(ch)
            n._who(self)
        elif not self.ready:
            return False
        elif kind == "chans":
            before = set(self.chans)
            self._set_chans(d.get("chans"))
            n._sync(self, (self.chans - before) & n.joined)
        elif kind == "who" and isinstance(d.get("m"), dict) and isinstance(d.get("sig"), str):
            m = d["m"]
            if m.get("to") == n.node_id and isinstance(m.get("ts"), int) and abs(now_ms() - m["ts"]) < 600_000 \
                    and isinstance(m.get("pub"), str) and re.fullmatch(r"[0-9a-f]{64}", m["pub"]) and n._verify(m, d["sig"]):
                self.pub = m["pub"]
                f = n.friends.get(self.pub)
                if f is not None and n.mode == "tor" and self.addr and ONION_RE.match(self.addr) and f.get("addr") != self.addr:
                    with n.lock:
                        f["addr"] = self.addr  # remember where a friend's portal lives, for next time
                        n._save_json("chat-friends.json", n.friends)
        elif kind == "pkt" and isinstance(d.get("p"), dict):
            n._accept(d["p"], self)
        elif kind == "pex" and isinstance(d.get("peers"), list):
            with n.lock:
                for a in d["peers"][:60]:
                    if not isinstance(a, str) or len(a) > 80:
                        continue
                    if n.mode == "tor":
                        if not ONION_RE.match(a):
                            continue  # in private mode we only keep onion addresses
                    else:
                        h, p = a.rsplit(":", 1)
                        if not IP_RE.match(a) or not p.isdigit() or (_private(h) and not _private(self.ip)):
                            continue
                    n.known.setdefault(a, {"chans": set(), "last": 0, "fail": 0, "src": "pex"})
                    if len(n.known) > 2000:
                        break
        return True

    def _set_chans(self, chans):
        if isinstance(chans, list):
            self.chans = {c for c in chans[:64] if isinstance(c, str) and CHAN_RE.match(c)}
            if self.addr:
                with self.node.lock:
                    k = self.node.known.get(self.addr)
                    if k:
                        k["chans"] = set(self.chans)
