"""Release builds only: download the official Tor Expert Bundle into ./tor so the app ships with Tor built in.

Usage: python tools/fetch_tor.py windows-x86_64 | macos-aarch64 | macos-x86_64
Checks the download against the SHA-256 list Tor publishes next to it. If anything fails, the build
goes on without Tor (the chat then falls back to Tor Browser's Tor, as before).
"""
import hashlib
import io
import json
import os
import re
import shutil
import stat
import sys
import tarfile
import urllib.request

plat = sys.argv[1]
UA = {"User-Agent": "KHA-Infotech-Portal-build"}


def get(url):
    with urllib.request.urlopen(urllib.request.Request(url, headers=UA), timeout=60) as r:
        return r.read()


def main():
    d = json.loads(get("https://aus1.torproject.org/torbrowser/update_3/release/downloads.json"))
    ver = d["version"]
    base = f"https://dist.torproject.org/torbrowser/{ver}/"
    name = f"tor-expert-bundle-{plat}-{ver}.tar.gz"
    blob = get(base + name)
    sums = get(base + "sha256sums-signed-build.txt").decode()
    want = next((l.split()[0] for l in sums.splitlines() if l.strip().endswith(name)), None)
    got = hashlib.sha256(blob).hexdigest()
    if want != got:
        raise SystemExit(f"checksum mismatch for {name}: {got} != {want}")
    shutil.rmtree("tor", ignore_errors=True)
    with tarfile.open(fileobj=io.BytesIO(blob)) as t:
        for m in t.getmembers():
            if not m.isfile() or not m.name.startswith("tor/") or ".." in m.name:
                continue
            out = os.path.join("tor", os.path.relpath(m.name, "tor"))
            os.makedirs(os.path.dirname(out), exist_ok=True)
            with t.extractfile(m) as src, open(out, "wb") as dst:
                shutil.copyfileobj(src, dst)
            os.chmod(out, os.stat(out).st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    with open(os.path.join("tor", "VERSION.txt"), "w") as f:
        f.write(f"Tor Expert Bundle {ver} ({plat}) from {base}{name}\n")
    print("Tor", ver, "bundled:", sorted(os.listdir("tor")))


try:
    main()
except Exception as e:
    print(f"::warning::Tor wasn't bundled ({e}). The chat will look for Tor Browser instead.")
    shutil.rmtree("tor", ignore_errors=True)
