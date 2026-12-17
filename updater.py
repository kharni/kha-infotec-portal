"""Download and install a new version from inside the portal: no browser, no extra windows.

The zip comes only from this app's own GitHub releases. It is saved in the portal's data folder,
unpacked, and swapped in by a tiny script that waits for the portal to close, copies the new files
over the old ones and starts the portal again. Your keys, friends and settings live in the data
folder, so they are kept.
"""
import os
import re
import shutil
import subprocess
import sys
import threading
import time
import urllib.parse
import urllib.request
import zipfile

from paths import DATA_DIR, FROZEN
from version import GITHUB_REPO, __version__

_lock = threading.Lock()
_st = {"state": "idle", "got": 0, "total": 0, "file": "", "error": "", "version": "", "cancel": False}
DIR = os.path.join(DATA_DIR, "update")
ALLOWED = ("github.com", "objects.githubusercontent.com", "release-assets.githubusercontent.com")


def status():
    with _lock:
        d = {k: _st[k] for k in ("state", "got", "total", "error", "version")}
    d["can_install"] = FROZEN and sys.platform in ("win32", "darwin")
    d["file"] = os.path.basename(_st["file"]) if _st["file"] else ""
    return d


def _ok_url(url):
    u = urllib.parse.urlsplit(url or "")
    return u.scheme == "https" and u.hostname == "github.com" and u.path.startswith(f"/{GITHUB_REPO}/releases/download/") and u.path.endswith(".zip")


class _Guard(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, hdrs, newurl):
        if urllib.parse.urlsplit(newurl).hostname not in ALLOWED or not newurl.startswith("https://"):
            raise ValueError("The download was sent somewhere unexpected, so it was stopped")
        return super().redirect_request(req, fp, code, msg, hdrs, newurl)


def start(url, version=""):
    if not _ok_url(url):
        raise ValueError("That isn't one of this app's release downloads")
    with _lock:
        if _st["state"] == "downloading":
            return status()
        _st.update(state="downloading", got=0, total=0, error="", version=str(version)[:20], cancel=False, file="")
    threading.Thread(target=_download, args=(url,), daemon=True).start()
    return status()


def cancel():
    with _lock:
        _st["cancel"] = True
    return status()


def _download(url):
    os.makedirs(DIR, exist_ok=True)
    name = re.sub(r"[^A-Za-z0-9._-]", "_", url.rsplit("/", 1)[-1])
    path = os.path.join(DIR, name)
    part = path + ".part"
    try:
        op = urllib.request.build_opener(_Guard)
        req = urllib.request.Request(url, headers={"User-Agent": f"KHA-Infotech-Portal/{__version__}"})
        with op.open(req, timeout=30) as r, open(part, "wb") as f:
            with _lock:
                _st["total"] = int(r.headers.get("Content-Length") or 0)
            while True:
                if _st["cancel"]:
                    raise InterruptedError
                b = r.read(256 * 1024)
                if not b:
                    break
                f.write(b)
                with _lock:
                    _st["got"] += len(b)
        if not zipfile.is_zipfile(part):
            raise ValueError("The download didn't finish properly. Try again.")
        os.replace(part, path)
        with _lock:
            _st.update(state="ready", file=path)
    except InterruptedError:
        with _lock:
            _st.update(state="idle", got=0, total=0)
    except Exception as e:
        with _lock:
            _st.update(state="error", error=str(e) if isinstance(e, ValueError) else f"The download stopped ({e.__class__.__name__}). Try again.")
    finally:
        try:
            os.remove(part)
        except OSError:
            pass


def reveal():
    """Show the downloaded zip in Explorer or Finder."""
    f = _st["file"]
    if not f or not os.path.exists(f):
        raise ValueError("Nothing downloaded yet")
    if sys.platform == "win32":
        subprocess.Popen(["explorer", "/select,", f])
    elif sys.platform == "darwin":
        subprocess.Popen(["open", "-R", f])
    else:
        subprocess.Popen(["xdg-open", os.path.dirname(f)])
    return {"ok": True}


def install():
    """Unpack the new version and hand over to a script that swaps it in once the portal has closed."""
    f = _st["file"]
    if _st["state"] != "ready" or not f or not os.path.exists(f):
        raise ValueError("Download the update first")
    if not FROZEN or sys.platform not in ("win32", "darwin"):
        raise ValueError("Copy the new files over your folder yourself: you're running the portal from its source files")
    new = os.path.join(DIR, "new")
    shutil.rmtree(new, ignore_errors=True)
    os.makedirs(new)
    pid = os.getpid()
    if sys.platform == "win32":
        app_dir = os.path.dirname(sys.executable)
        exe = sys.executable
        with zipfile.ZipFile(f) as z:
            z.extractall(new)
        src = next((os.path.join(new, d) for d in os.listdir(new) if os.path.isfile(os.path.join(new, d, os.path.basename(exe)))), None)
        if not src:
            raise ValueError("That download doesn't look like the Windows app")
        if not os.access(app_dir, os.W_OK):
            raise ValueError(f"The portal's folder can't be changed ({app_dir}). Move the app to a folder you own, such as Documents.")
        bat = os.path.join(DIR, "install.bat")
        with open(bat, "w", encoding="utf-8") as b:
            b.write(f'@echo off\r\n:wait\r\ntasklist /FI "PID eq {pid}" 2>nul | find "{pid}" >nul && (ping -n 2 127.0.0.1 >nul & goto wait)\r\n'
                    f'robocopy "{src}" "{app_dir}" /E /R:10 /W:1 /NFL /NDL /NJH /NJS /NP >nul\r\n'
                    f'start "" "{exe}"\r\n')
        subprocess.Popen(["cmd", "/c", bat], creationflags=0x08000000 | 0x00000200, close_fds=True)  # no window, own group
    else:
        bundle = os.path.abspath(os.path.join(os.path.dirname(sys.executable), "..", ".."))
        if not bundle.endswith(".app"):
            raise ValueError("Couldn't find the app to replace")
        if "/AppTranslocation/" in bundle:  # macOS runs a downloaded app from a hidden read-only copy until it's moved
            raise ValueError("Drag KHA INFOTECH PORTAL into your Applications folder and open it from there, then update again.")
        subprocess.run(["ditto", "-x", "-k", f, new], check=True, timeout=300)
        src = next((os.path.join(new, d) for d in os.listdir(new) if d.endswith(".app")), None)
        if not src:
            raise ValueError("That download doesn't look like the Mac app")
        if not os.access(os.path.dirname(bundle), os.W_OK):
            raise ValueError(f"The folder the app is in can't be changed ({os.path.dirname(bundle)}).")
        sh = os.path.join(DIR, "install.sh")
        q = lambda s: "'" + s.replace("'", "'\\''") + "'"
        with open(sh, "w") as b:
            b.write(f"#!/bin/sh\nwhile kill -0 {pid} 2>/dev/null; do sleep 0.5; done\n"
                    f"rm -rf {q(bundle)} && ditto {q(src)} {q(bundle)}\nxattr -dr com.apple.quarantine {q(bundle)} 2>/dev/null\nopen {q(bundle)}\n")
        os.chmod(sh, 0o755)
        subprocess.Popen(["/bin/sh", sh], start_new_session=True, close_fds=True)
    with _lock:
        _st["state"] = "installing"

    def bye():
        time.sleep(0.8)
        os._exit(0)
    threading.Thread(target=bye, daemon=True).start()
    return {"ok": True}
