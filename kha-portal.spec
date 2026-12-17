# PyInstaller build for KHA INFOTECH PORTAL.  pyinstaller kha-portal.spec
# Windows: dist/KHA INFOTECH PORTAL/KHA INFOTECH PORTAL.exe   macOS: dist/KHA INFOTECH PORTAL.app
import sys
from PyInstaller.utils.hooks import collect_submodules

name = "KHA INFOTECH PORTAL"
hidden = ["server", "auth", "media", "torrent", "p2pchat", "providers", "reader", "kickchat", "locations", "trends", "ytfeed", "paths", "version", "news", "listen", "shield", "ghub", "weather", "binge", "webpane", "ask", "anthropic", "segno", "cast", "updater"]
for opt in ("libtorrent", "cryptography", "webview", "pychromecast", "zeroconf", "ifaddr", "casttube", "google.protobuf", "anthropic", "httpx2", "httpx"):
    try:
        __import__(opt)
        hidden += collect_submodules(opt) if opt != "libtorrent" else ["libtorrent"]
    except Exception:
        pass

import os
datas = [("static", "static")]
if os.path.isdir("tor"):  # Tor built in (release builds fetch it with tools/fetch_tor.py)
    datas.append(("tor", "tor"))
a = Analysis(["app.py"], pathex=["."], datas=datas, hiddenimports=hidden,
             excludes=["tkinter", "matplotlib", "numpy", "PIL"], noarchive=False)
pyz = PYZ(a.pure)
icon = "assets/icon.ico" if sys.platform == "win32" else "assets/icon.icns"
import os
icon = icon if os.path.exists(icon) else None
exe = EXE(pyz, a.scripts, [], exclude_binaries=True, name=name, console=False, icon=icon)
coll = COLLECT(exe, a.binaries, a.datas, name=name)
if sys.platform == "darwin":
    app = BUNDLE(coll, name=name + ".app", icon=icon, bundle_identifier="com.kha.infotecportal",
                 info_plist={"CFBundleShortVersionString": __import__("version").__version__, "NSHighResolutionCapable": True,
                             "NSAppTransportSecurity": {"NSAllowsLocalNetworking": True},
                             "NSLocalNetworkUsageDescription": "KHA INFOTECH PORTAL looks for TVs and speakers on your home network when you press Cast, and talks to friends in portal chat.",
                             "NSBonjourServices": ["_googlecast._tcp"]})
