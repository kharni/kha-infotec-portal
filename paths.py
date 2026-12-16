"""Where KHA INFOTECH PORTAL keeps things (the folder keeps its first name, INFOTEC, so updating keeps your data).

APP_DIR holds the program (code and the static web page). DATA_DIR holds everything
that's yours: keys, accounts, chat identity, friends, caches. Run from the source
folder, both are that folder, as before. In the packaged app, DATA_DIR is your user
folder, so an update can replace the program without touching your data:
  Windows  %APPDATA%\\KHA INFOTEC PORTAL
  macOS    ~/Library/Application Support/KHA INFOTEC PORTAL
  Linux    ~/.local/share/kha-infotec-portal
KHA_DATA=/some/folder overrides it.

Portable mode: put an empty file called portable.txt next to the app (next to the .exe, or next to
the .app on a Mac). Everything is then kept in a "KHA Data" folder beside it, so the whole portal,
with your data, runs from a USB stick and leaves nothing on the computer.
"""
import os
import sys

APP_NAME = "KHA INFOTEC PORTAL"
FROZEN = bool(getattr(sys, "frozen", False))
APP_DIR = getattr(sys, "_MEIPASS", None) or os.path.dirname(os.path.abspath(__file__))


def _beside_app():
    exe = os.path.dirname(os.path.abspath(sys.executable)) if FROZEN else APP_DIR
    if FROZEN and sys.platform == "darwin" and ".app/Contents/MacOS" in exe:
        exe = os.path.dirname(exe.split(".app/Contents/MacOS")[0] + ".app")
    return exe


PORTABLE = os.path.exists(os.path.join(_beside_app(), "portable.txt"))


def _user_dir():
    home = os.path.expanduser("~")
    if sys.platform == "win32":
        return os.path.join(os.environ.get("APPDATA") or os.path.join(home, "AppData", "Roaming"), APP_NAME)
    if sys.platform == "darwin":
        return os.path.join(home, "Library", "Application Support", APP_NAME)
    return os.path.join(os.environ.get("XDG_DATA_HOME") or os.path.join(home, ".local", "share"), "kha-infotec-portal")


def _data_dir():
    if os.environ.get("KHA_DATA"):
        return os.environ["KHA_DATA"]
    if PORTABLE:
        d = os.path.join(_beside_app(), "KHA Data")
        if FROZEN and not os.path.exists(d) and os.path.isdir(_user_dir()):   # first portable start: bring your data along
            import shutil
            try:
                shutil.copytree(_user_dir(), d, ignore=shutil.ignore_patterns("torrent-cache", "*.log"))
            except Exception:
                pass
        return d
    if not FROZEN:
        return APP_DIR
    return _user_dir()


DATA_DIR = _data_dir()
os.makedirs(DATA_DIR, exist_ok=True)


def data(*parts):
    return os.path.join(DATA_DIR, *parts)


def set_portable(on):
    """Turn portable mode on or off for next start. Returns the folder it now uses (after a restart)."""
    f = os.path.join(_beside_app(), "portable.txt")
    if on:
        with open(f, "w") as fh:
            fh.write("KHA INFOTECH PORTAL keeps its data in the KHA Data folder next to this file. Delete this file to go back.\n")
        return os.path.join(_beside_app(), "KHA Data")
    if os.path.exists(f):
        os.remove(f)
    return _user_dir() if FROZEN else APP_DIR
