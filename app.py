"""KHA INFOTEC PORTAL as a desktop app: starts the portal and shows it in its own window.

Packaged with PyInstaller for Windows and macOS (see kha-portal.spec and the GitHub
release workflow). Without pywebview it opens your normal web browser instead.
"""
import os
import sys
import threading
import time
import urllib.request

PORT = int(os.environ.get("KHA_PORT") or 8787)
URL = f"http://localhost:{PORT}/"


def _up():
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{PORT}/api/app", timeout=2) as r:
            return r.status == 200
    except Exception:
        return False


def _serve():
    import server
    try:
        server.main(["--port", str(PORT)] + [a for a in sys.argv[1:] if a.startswith("--")])
    except SystemExit as e:
        print(e, file=sys.stderr)


def main():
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
        import webbrowser
        webbrowser.open(URL)
        while True:  # keep the portal running until this program is closed
            time.sleep(3600)
    webview.create_window("KHA INFOTEC PORTAL", URL, width=1440, height=900, min_size=(900, 600), background_color="#021018")
    webview.start(private_mode=False)
    os._exit(0)  # window closed: stop the portal too


if __name__ == "__main__":
    main()
