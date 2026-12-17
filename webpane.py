"""The full browser: a real web view laid over the portal's Browse panel, so every site (YouTube included) works
the way it does in a normal browser. The portal page tells this where the panel is; the view follows the window.

Windows: the view is a borderless window owned by the portal window, so it stays above it, minimises with it, and
never shows on the taskbar. A small watcher moves it whenever the portal window moves.
Mac: the view is a child window of the portal window, which macOS moves along with it."""
import json
import sys
import threading
import time
import urllib.parse

_pane = {"w": None, "main": None, "rect": None, "dpr": 1.0, "shown": False, "url": "", "last": None, "lock": threading.Lock(),
         "ready": threading.Event(), "watch": False}


def _log(msg):
    print(f"web pane: {msg}", file=sys.stderr)


def _ok_url(url):
    u = urllib.parse.urlparse(str(url or ""))
    return u.geturl() if u.scheme in ("http", "https") and u.netloc else ""


# ---------- Windows ----------

def _win():
    import ctypes
    from ctypes import wintypes
    u = ctypes.windll.user32
    u.SetWindowPos.argtypes = [ctypes.c_void_p, ctypes.c_void_p, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_uint]
    u.ShowWindow.argtypes = [ctypes.c_void_p, ctypes.c_int]
    u.ClientToScreen.argtypes = [ctypes.c_void_p, ctypes.POINTER(wintypes.POINT)]
    u.IsIconic.argtypes = [ctypes.c_void_p]
    u.IsWindowVisible.argtypes = [ctypes.c_void_p]
    setl = getattr(u, "SetWindowLongPtrW", None) or u.SetWindowLongW
    getl = getattr(u, "GetWindowLongPtrW", None) or u.GetWindowLongW
    setl.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_ssize_t]
    setl.restype = ctypes.c_ssize_t
    getl.argtypes = [ctypes.c_void_p, ctypes.c_int]
    getl.restype = ctypes.c_ssize_t
    return u, wintypes, setl, getl


def _hwnd(w):
    key = "hw_" + ("w" if w is _pane["w"] else "m")
    if not _pane.get(key):
        _pane[key] = int(w.native.Handle.ToInt64())
    return _pane[key]


def _win_setup():
    u, _, setl, getl = _win()
    child, main = _hwnd(_pane["w"]), _hwnd(_pane["main"])
    setl(child, -8, main)                                       # GWLP_HWNDPARENT: owned by the portal window
    ex = getl(child, -20)
    setl(child, -20, (ex & ~0x00040000) | 0x00000080)  # no taskbar button (APPWINDOW off, TOOLWINDOW on)


def _win_place():
    u, wintypes, _, _ = _win()
    child, main = _hwnd(_pane["w"]), _hwnd(_pane["main"])
    r, dpr = _pane["rect"], _pane["dpr"]
    if not _pane["shown"] or not r or u.IsIconic(main) or not u.IsWindowVisible(main):
        u.ShowWindow(child, 0)  # SW_HIDE
        _pane["last"] = None
        return
    pt = wintypes.POINT(int(round(r[0] * dpr)), int(round(r[1] * dpr)))
    u.ClientToScreen(main, pt)
    geo = (pt.x, pt.y, max(1, int(round(r[2] * dpr))), max(1, int(round(r[3] * dpr))))
    if geo != _pane["last"]:
        u.SetWindowPos(child, None, *geo, 0x0004 | 0x0010 | 0x0040)  # NOZORDER, NOACTIVATE, SHOWWINDOW
        _pane["last"] = geo


def _win_watch():
    """Keep the view on the panel while the portal window is dragged, resized, minimised or restored."""
    while True:
        time.sleep(0.03)
        try:
            with _pane["lock"]:
                if _pane["w"] and _pane["ready"].is_set():
                    _win_place()
        except Exception as e:
            _log(e)
            time.sleep(1)


# ---------- Mac ----------

def _mac_call(fn):
    from PyObjCTools import AppHelper
    AppHelper.callAfter(fn)


def _mac_place():
    def go():
        try:
            child, main = _pane["w"].native, _pane["main"].native
            r = _pane["rect"]
            if not _pane["shown"] or not r or main.isMiniaturized():
                child.orderOut_(None)
                return
            if child.parentWindow() is None:
                main.addChildWindow_ordered_(child, 1)  # NSWindowAbove: moves with the portal window
            ch = main.contentView().frame().size.height
            import Foundation
            local = Foundation.NSMakeRect(r[0], ch - r[1] - r[3], max(1, r[2]), max(1, r[3]))
            child.setFrame_display_(main.convertRectToScreen_(local), True)
            child.orderFront_(None)
        except Exception as e:
            _log(e)
    _mac_call(go)


# ---------- both ----------

def _place():
    if sys.platform == "win32":
        _win_place()
    elif sys.platform == "darwin":
        _mac_place()


def _on_loaded(*_):
    w, main = _pane["w"], _pane["main"]
    try:
        url = w.get_current_url() or ""
    except Exception:
        url = ""
    try:
        title = w.evaluate_js("document.title") or ""
    except Exception:
        title = ""
    _pane["url"] = url
    try:
        main.evaluate_js(f"window.khaWebNav && window.khaWebNav({json.dumps(url)}, {json.dumps(str(title)[:300])})")
    except Exception:
        pass


def _follow():
    """Sites like YouTube change page without a full load: keep the portal's address bar in step."""
    while True:
        time.sleep(0.8)
        w = _pane["w"]
        if not w or not _pane["shown"]:
            continue
        try:
            url = w.get_current_url() or ""
        except Exception:
            continue
        if url and url != _pane["url"]:
            _on_loaded()


def _ensure(url, shield_fn=None, api=None):
    if _pane["w"]:
        return True
    import webview
    w = webview.create_window("KHA INFOTECH PORTAL web", url, frameless=True, hidden=True, focus=True, width=900, height=600,
                              background_color="#ffffff", js_api=api)
    _pane["w"] = w
    if shield_fn:
        shield_fn(w)
    w.events.loaded += _on_loaded
    for _ in range(200):  # the native window exists a moment after create_window returns
        if getattr(w, "native", None) is not None:
            break
        time.sleep(0.05)
    if getattr(w, "native", None) is None:
        _log("the view didn't start")
        return False
    if sys.platform == "win32":
        time.sleep(0.2)
        _win_setup()
        if not _pane["watch"]:
            _pane["watch"] = True
            threading.Thread(target=_win_watch, daemon=True).start()
    _pane["url"] = url
    _pane["ready"].set()
    threading.Thread(target=_follow, daemon=True).start()
    return True


def show(main, url, x, y, w, h, dpr=1.0, shield_fn=None, api=None):
    url = _ok_url(url)
    if not url or sys.platform not in ("win32", "darwin"):
        return False
    _pane["main"] = main
    with _pane["lock"]:
        _pane["rect"], _pane["dpr"] = (float(x), float(y), float(w), float(h)), float(dpr or 1)
    fresh = not _pane["w"]
    if not _ensure(url, shield_fn, api):
        return False
    if not fresh and url != _pane["url"]:
        _pane["url"] = url
        _pane["w"].load_url(url)
    with _pane["lock"]:
        _pane["shown"] = True
        _pane["last"] = None
        _place()
    return True


def place(x, y, w, h, dpr=1.0):
    with _pane["lock"]:
        _pane["rect"], _pane["dpr"] = (float(x), float(y), float(w), float(h)), float(dpr or 1)
        if _pane["w"] and _pane["ready"].is_set():
            _place()
    return True


def hide():
    with _pane["lock"]:
        _pane["shown"] = False
        if _pane["w"] and _pane["ready"].is_set():
            _place()
    return True


def cmd(op):
    w = _pane["w"]
    if not w:
        return False
    js = {"back": "history.back()", "fwd": "history.forward()", "reload": "location.reload()", "stop": "window.stop()"}.get(op)
    if not js:
        return False
    try:
        w.evaluate_js(js)
    except Exception:
        return False
    return True
