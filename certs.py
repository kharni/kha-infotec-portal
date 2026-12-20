"""Make HTTPS work on every computer.

The Python inside the Mac app carries its own OpenSSL, which looks for certificates in a folder that doesn't
exist on most Macs, so every HTTPS request failed ("Python can't reach the internet") and the portal stayed on
sample data. Point it at a certificate bundle that does exist: certifi's (bundled with the app), else the one
macOS ships in /etc/ssl/cert.pem. Windows uses its own certificate store, so nothing changes there."""
import os
import ssl


def setup():
    cur = os.environ.get("SSL_CERT_FILE")
    if cur and os.path.exists(cur):
        return cur
    if os.name == "nt":
        return ""  # Windows: Python reads the Windows certificate store
    p = ssl.get_default_verify_paths()
    if (p.cafile and os.path.exists(p.cafile)) or (p.capath and os.path.isdir(p.capath) and any(os.scandir(p.capath))):
        return ""  # this Python already finds certificates
    for c in (_certifi(), "/etc/ssl/cert.pem", "/private/etc/ssl/cert.pem"):
        if c and os.path.exists(c):
            os.environ["SSL_CERT_FILE"] = c
            return c
    return ""


def _certifi():
    try:
        import certifi
        return certifi.where()
    except Exception:
        return ""


setup()
