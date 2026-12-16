"""Where KHA INFOTEC PORTAL keeps things.

APP_DIR holds the program (code and the static web page). DATA_DIR holds everything
that's yours: keys, accounts, chat identity, friends, caches. Run from the source
folder, both are that folder, as before. In the packaged app, DATA_DIR is your user
folder, so an update can replace the program without touching your data:
  Windows  %APPDATA%\\KHA INFOTEC PORTAL
  macOS    ~/Library/Application Support/KHA INFOTEC PORTAL
  Linux    ~/.local/share/kha-infotec-portal
KHA_DATA=/some/folder overrides it.
"""
import os
import sys

APP_NAME = "KHA INFOTEC PORTAL"
FROZEN = bool(getattr(sys, "frozen", False))
APP_DIR = getattr(sys, "_MEIPASS", None) or os.path.dirname(os.path.abspath(__file__))


def _data_dir():
    if os.environ.get("KHA_DATA"):
        return os.environ["KHA_DATA"]
    if not FROZEN:
        return APP_DIR
    home = os.path.expanduser("~")
    if sys.platform == "win32":
        return os.path.join(os.environ.get("APPDATA") or os.path.join(home, "AppData", "Roaming"), APP_NAME)
    if sys.platform == "darwin":
        return os.path.join(home, "Library", "Application Support", APP_NAME)
    return os.path.join(os.environ.get("XDG_DATA_HOME") or os.path.join(home, ".local", "share"), "kha-infotec-portal")


DATA_DIR = _data_dir()
os.makedirs(DATA_DIR, exist_ok=True)


def data(*parts):
    return os.path.join(DATA_DIR, *parts)
