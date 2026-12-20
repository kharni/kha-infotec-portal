"""KHA INFOTECH PORTAL as a desktop app: starts the portal and shows it in its own window.

Packaged with PyInstaller for Windows and macOS (see kha-portal.spec and the GitHub
release workflow). Without pywebview it opens your normal web browser instead.
"""
try:
    import certs  # noqa: F401  (HTTPS certificates on Macs; must come before anything that connects)
except Exception:
    pass
import os
import sys
import threading
import time
import urllib.request

PORT = int(os.environ.get("KHA_PORT") or 8787)
URL = f"http://localhost:{PORT}/"
MAIN = None  # the portal's main window


def _info(port=None):
    """What portal answers on the port, or None if nothing does."""
    try:
        import json
        with urllib.request.urlopen(f"http://127.0.0.1:{port or PORT}/api/app", timeout=2) as r:
            return json.loads(r.read() or b"{}") if r.status == 200 else None
    except Exception:
        return None


def _up():
    return _info() is not None


def _free(port):
    import socket
    s = socket.socket()
    try:
        if sys.platform != "win32":  # same as the portal's own server, so a just-closed copy doesn't count
            s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        s.bind(("127.0.0.1", port))
        return True
    except OSError:
        return False
    finally:
        s.close()


def _claim_port():
    """A different version of the portal already on our port (an old copy left running) would show its old
    screens in this window, without the window buttons. Ask it to quit; if it won't, use the next free port."""
    global PORT, URL
    try:
        from version import __version__ as mine
    except Exception:
        return
    info = _info()
    if info is None or info.get("version") == mine:
        return
    print(f"An older portal ({info.get('version')}) is running on port {PORT}. Asking it to close.", file=sys.stderr)
    try:
        req = urllib.request.Request(f"http://127.0.0.1:{PORT}/api/app/quit", data=b"{}", method="POST",
                                     headers={"Content-Type": "application/json", "Origin": f"http://localhost:{PORT}"})
        urllib.request.urlopen(req, timeout=3).read()
    except Exception:
        pass
    for _ in range(40):
        if _info() is None and _free(PORT):
            return
        time.sleep(0.15)
    for p in range(PORT + 1, PORT + 30):
        if _info(p) is None and _free(p):
            print(f"It's still running, so this one uses port {p}. Close the old copy in Task Manager / Activity Monitor.", file=sys.stderr)
            PORT, URL = p, f"http://localhost:{p}/"
            return


def _start_url():
    """The portal's address with this version in it, so the window can never show screens an older version left in its cache."""
    try:
        from version import __version__ as v
    except Exception:
        v = str(int(time.time()))
    return f"{URL}?v={v}"


def _serve():
    import server
    try:
        server.main(["--port", str(PORT)] + [a for a in sys.argv[1:] if a.startswith("--")])
    except SystemExit as e:
        print(e, file=sys.stderr)


def _set_on_top(on):
    """Keep the window above others. On Windows this goes straight to the window (pywebview's own setter changes it
    from the wrong thread there, which freezes the window)."""
    if sys.platform == "win32":
        import ctypes
        hwnd = MAIN.native.Handle.ToInt64()
        sw = ctypes.windll.user32.SetWindowPos
        sw.argtypes = [ctypes.c_void_p, ctypes.c_void_p, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_uint]
        sw(ctypes.c_void_p(hwnd), ctypes.c_void_p(-1 if on else -2), 0, 0, 0, 0, 0x0001 | 0x0002 | 0x0010)  # TOPMOST/NOTOPMOST, no move, no size, no activate
    else:
        MAIN.on_top = on


class Api:
    """Called from the portal page (window.pywebview.api). Only the portal's own window gets it."""

    _snd = None

    def startup_sound(self):
        return self.play("startup")

    def play(self, name):
        """Play one of the portal's own sounds natively, so the web view's autoplay rules can't silence it."""
        if name not in ("startup", "message", "friendadd"):
            return False
        try:
            from paths import APP_DIR
            base = os.path.join(APP_DIR, "static", name)
            if sys.platform == "win32":
                import winsound
                winsound.PlaySound(base + ".wav", winsound.SND_FILENAME | winsound.SND_ASYNC | winsound.SND_NODEFAULT)
            elif sys.platform == "darwin":
                import subprocess
                proc = subprocess.Popen(["afplay", base + ".mp3"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                if name == "startup":
                    Api._snd = proc
            else:
                return False
            return True
        except Exception as e:
            print(f"{name} sound: {e}", file=sys.stderr)
            return False

    def stop_sound(self):
        try:
            if sys.platform == "win32":
                import winsound
                winsound.PlaySound(None, 0)
            elif Api._snd and Api._snd.poll() is None:
                Api._snd.terminate()
        except Exception:
            pass
        return True

    # The portal draws its own title bar, so the main window has no Windows or Mac frame.
    def pick_folder(self, start=""):
        """The system's folder picker (for where torrent downloads go). Returns the folder, or "" if cancelled."""
        if not MAIN:
            return ""
        try:
            import webview
            kind = getattr(webview, "FileDialog", None)
            kind = kind.FOLDER if kind else webview.FOLDER_DIALOG
            r = MAIN.create_file_dialog(kind, directory=start if start and os.path.isdir(start) else "")
            return (r[0] if isinstance(r, (list, tuple)) and r else r) or ""
        except Exception:
            return ""

    def win_frameless(self):
        return bool(MAIN and getattr(MAIN, "frameless", False))

    def win_min(self):
        MAIN and MAIN.minimize()
        return True

    def win_max(self):
        if not MAIN:
            return False
        Api._maxed = not getattr(Api, "_maxed", False)
        MAIN.maximize() if Api._maxed else MAIN.restore()
        if not Api._maxed:
            try:  # coming back from maximised: never to a sliver of a window
                if (MAIN.width or 0) < 900 or (MAIN.height or 0) < 600:
                    MAIN.resize(1280, 800)
            except Exception:
                pass
        return Api._maxed

    def win_mini(self, on, x=0, y=0, w=0, h=0):
        """The mini player: a small window that stays on top while the rest of the portal is tucked away."""
        if not MAIN:
            return False
        try:
            if on and getattr(Api, "_maxed", False):
                MAIN.restore()
                Api._maxed = False
            _set_on_top(bool(on))
            MAIN.resize(max(300, int(w)), max(110, int(h)))
            MAIN.move(int(x), int(y))
        except Exception as e:
            print(f"mini player: {e}", file=sys.stderr)
            return False
        return True

    def win_full(self):
        MAIN and MAIN.toggle_fullscreen()
        return True

    def win_close(self):
        MAIN and MAIN.destroy()
        return True

    def win_drag(self):
        """Windows: hand the drag to Windows itself (like holding a normal title bar), so the window follows the
        mouse smoothly, snaps to screen edges and never gets left behind or stuck to the pointer."""
        if sys.platform != "win32" or not MAIN or getattr(Api, "_maxed", False):
            return False
        try:
            import ctypes
            from ctypes import wintypes
            u = ctypes.windll.user32
            if not (u.GetAsyncKeyState(0x01) & 0x8000):  # the button was already let go
                return True
            form = MAIN.native
            hwnd = form.Handle.ToInt64()
            pt = wintypes.POINT()
            u.GetCursorPos(ctypes.byref(pt))
            lp = ((pt.y & 0xFFFF) << 16) | (pt.x & 0xFFFF)
            u.PostMessageW.argtypes = [ctypes.c_void_p, ctypes.c_uint, ctypes.c_size_t, ctypes.c_ssize_t]

            def go():
                u.ReleaseCapture()
                u.PostMessageW(ctypes.c_void_p(hwnd), 0x00A1, 2, lp)  # WM_NCLBUTTONDOWN on HTCAPTION
            from System import Action
            form.BeginInvoke(Action(go))  # on the window's own thread, which owns the mouse capture
            return True
        except Exception as e:
            print(f"window drag: {e}", file=sys.stderr)
            return False

    def win_move(self, x, y):
        """Move the window, for dragging the mini player."""
        try:
            MAIN and MAIN.move(int(x), int(y))
        except Exception:
            return False
        return True

    def win_geom(self, x, y, w, h):
        """Move and resize together, for dragging the window's edges. Small sizes turn the portal into the mini player."""
        if not MAIN:
            return False
        try:
            w, h = max(320, int(w)), max(120, int(h))
            MAIN.move(int(x), int(y))
            MAIN.resize(w, h)
        except Exception:
            return False
        return True

    # The full browser in the Browse panel (see webpane.py)
    def web_show(self, url, x, y, w, h, dpr=1):
        try:
            import webpane
            return webpane.show(MAIN, url, x, y, w, h, dpr, _shield, ShieldApi())
        except Exception as e:
            print(f"web pane: {e}", file=sys.stderr)
            return False

    def web_place(self, x, y, w, h, dpr=1):
        try:
            import webpane
            return webpane.place(x, y, w, h, dpr)
        except Exception:
            return False

    def web_hide(self):
        try:
            import webpane
            return webpane.hide()
        except Exception:
            return False

    def web_cmd(self, op):
        try:
            import webpane
            return webpane.cmd(str(op))
        except Exception:
            return False

    def open(self, url):
        """Open a real web page in its own portal window, for sites that refuse to show inside the portal."""
        import urllib.parse
        import webview
        u = urllib.parse.urlparse(str(url or ""))
        if u.scheme not in ("http", "https") or not u.netloc:
            return False
        w = webview.create_window(f"{u.netloc} - KHA INFOTECH PORTAL", u.geturl(), width=1280, height=820, background_color="#021018", js_api=ShieldApi())
        _shield(w)
        return True


class ShieldApi:
    """All a web page in its own portal window can call: report what the shield stopped (host names only)."""

    def shield_hit(self, hosts):
        try:
            import shield
            shield.record([h for h in (hosts or []) if isinstance(h, str) and shield.is_blocked(h)], "window")
        except Exception:
            pass
        return True


def _shield(w):
    """Hide ads and stop tracker requests in a page window, each time a page loads in it."""
    try:
        import shield
        if shield.OFF:
            return
        js = shield.inject_js()
        def on_loaded(*_):
            try:
                w.evaluate_js(js)
            except Exception:
                pass
        w.events.loaded += on_loaded
    except Exception as e:
        print(f"shield: {e}", file=sys.stderr)


def _unblock():
    """Windows marks files from a downloaded zip as 'from the internet', and .NET then refuses to load the
    window's DLL (Python.Runtime.dll). Clear that mark on our own files before the window starts."""
    if sys.platform != "win32" or not getattr(sys, "frozen", False):
        return
    roots = {os.path.dirname(sys.executable), getattr(sys, "_MEIPASS", "")}
    for root in filter(None, roots):
        for d, _, files in os.walk(root):
            for f in files:
                if f.lower().endswith((".dll", ".exe", ".pyd")):
                    try:
                        os.remove(os.path.join(d, f) + ":Zone.Identifier")
                    except OSError:
                        pass


def _browser():
    import webbrowser
    webbrowser.open(URL)
    while True:  # keep the portal running until this program is closed
        time.sleep(3600)


def main():
    _unblock()
    _claim_port()
    if not _up():  # not already running
        threading.Thread(target=_serve, daemon=True).start()
        for _ in range(100):
            if _up():
                break
            time.sleep(0.15)
    try:
        import webview
    except Exception:
        webview = None
    if webview is None or os.environ.get("KHA_BROWSER"):
        _browser()
    try:  # links in page windows stay in the portal instead of jumping to another browser
        webview.settings["OPEN_EXTERNAL_LINKS_IN_BROWSER"] = False
    except Exception:
        pass
    global MAIN
    opts = dict(width=1440, height=900, min_size=(300, 110), background_color="#021018", js_api=Api())
    try:  # no system title bar: the portal's own bar has the window buttons (KHA_FRAME=1 brings the system one back)
        MAIN = webview.create_window("KHA INFOTECH PORTAL", _start_url(), frameless=not os.environ.get("KHA_FRAME"), easy_drag=False, shadow=True, **opts)
    except TypeError:  # older pywebview
        MAIN = webview.create_window("KHA INFOTECH PORTAL", _start_url(), frameless=not os.environ.get("KHA_FRAME"), easy_drag=False, **opts)
    try:
        webview.start(private_mode=False)
    except Exception as e:  # the window couldn't start: keep the portal usable in the web browser
        print(f"The portal window couldn't start ({e}). Opening it in your web browser instead.", file=sys.stderr)
        _browser()
    try:
        import server
        server.stop_children()
    except Exception:
        pass
    os._exit(0)  # window closed: stop the portal too


def _log_to_file():
    """A packaged app has no console: keep what it prints in app.log in the portal's data folder."""
    if not getattr(sys, "frozen", False):
        return
    try:
        from paths import DATA_DIR
        os.makedirs(DATA_DIR, exist_ok=True)
        f = open(os.path.join(DATA_DIR, "app.log"), "a", buffering=1, encoding="utf-8")
        f.write(f"\n--- started {time.strftime('%Y-%m-%d %H:%M:%S')} on {sys.platform} ---\n")
        sys.stdout = sys.stderr = f
    except Exception:
        pass


if __name__ == "__main__":
    _log_to_file()
    try:
        main()
    except Exception:
        import traceback
        traceback.print_exc()
        raise
