"""The portal's ad and tracker shield.

Reader view never runs a page's scripts, and drops pictures, frames and links that point at
known ad and tracker hosts. Pages opened in their own portal window get a small script that
removes ads it can see and stops the page from loading anything from those hosts afterwards.
It counts what it stopped, on this computer only, for the privacy panel. Switch it off with
--no-shield (KHA_NO_SHIELD=1).
"""
import json
import os
import threading
import time
import urllib.parse

from paths import data as _data

# Ad networks, trackers and analytics. Hosts and every sub-host of them.
HOSTS = set("""
doubleclick.net googlesyndication.com googleadservices.com google-analytics.com googletagmanager.com googletagservices.com
adservice.google.com pagead2.googlesyndication.com analytics.google.com app-measurement.com firebaselogging.googleapis.com
connect.facebook.net facebook.com/tr pixel.facebook.com an.facebook.com graph.instagram.com
ads-twitter.com analytics.twitter.com static.ads-twitter.com ads.linkedin.com px.ads.linkedin.com snap.licdn.com
analytics.tiktok.com ads.tiktok.com business-api.tiktok.com sc-static.net tr.snapchat.com ct.pinterest.com
bat.bing.com clarity.ms c.bing.com ads.yahoo.com analytics.yahoo.com sp.analytics.yahoo.com
amazon-adsystem.com aax.amazon-adsystem.com adsystem.amazon.com assoc-amazon.com
adnxs.com adsrvr.org criteo.com criteo.net taboola.com outbrain.com outbrainimg.com revcontent.com mgid.com zergnet.com
rubiconproject.com pubmatic.com openx.net casalemedia.com indexww.com smartadserver.com adform.net teads.tv sharethrough.com
triplelift.com 3lift.com yieldmo.com media.net contextweb.com spotxchange.com spotx.tv springserve.com gumgum.com
33across.com sovrn.com lijit.com districtm.io emxdgt.com onetag-sys.com richaudience.com seedtag.com undertone.com
adroll.com quantserve.com quantcount.com scorecardresearch.com comscore.com chartbeat.com chartbeat.net parsely.com
hotjar.com hotjar.io mouseflow.com fullstory.com crazyegg.com luckyorange.com inspectlet.com smartlook.com
mixpanel.com segment.com segment.io amplitude.com heap.io heapanalytics.com kissmetrics.com optimizely.com
newrelic.com nr-data.net bugsnag.com sentry-cdn.com
moatads.com moatpixel.com doubleverify.com adsafeprotected.com iasds01.com serving-sys.com flashtalking.com
demdex.net omtrdc.net everesttech.net 2o7.net bluekai.com krxd.net exelator.com rlcdn.com tapad.com agkn.com
crwdcntrl.net mathtag.com bidswitch.net turn.com adsymptotic.com liadm.com id5-sync.com
zemanta.com addthis.com sharethis.com disqusads.com adskeeper.com propellerads.com popads.net popcash.net
exoclick.com juicyads.com trafficjunky.net adcash.com hilltopads.net
yandex.ru/metrika mc.yandex.ru an.yandex.ru top-fwz1.mail.ru
branch.io app.link adjust.com appsflyer.com kochava.com
onesignal.com pushwoosh.com pushcrew.com
cookielaw.org cdn.cookielaw.org quantcast.com consensu.org
""".split())
HOSTS = {h for h in HOSTS if "/" not in h}

FILE = _data("shield.json")
_lock = threading.Lock()
_stats = None
_dirty = False
OFF = bool(os.environ.get("KHA_NO_SHIELD"))


def is_blocked(url_or_host):
    if OFF or not url_or_host:
        return False
    h = url_or_host
    if "/" in h or ":" in h:
        try:
            h = urllib.parse.urlsplit(url_or_host if "//" in url_or_host else "//" + url_or_host).hostname or ""
        except ValueError:
            return False
    h = h.lower().rstrip(".")
    parts = h.split(".")
    return any(".".join(parts[i:]) in HOSTS for i in range(len(parts) - 1))


def _load():
    global _stats
    if _stats is None:
        try:
            with open(FILE) as f:
                _stats = json.load(f)
        except Exception:
            _stats = {}
        _stats.setdefault("total", 0)
        _stats.setdefault("days", {})
        _stats.setdefault("hosts", {})
    return _stats


def _save_soon():
    def later():
        global _dirty
        time.sleep(5)
        with _lock:
            if not _dirty:
                return
            _dirty = False
            try:
                tmp = FILE + ".tmp"
                with open(tmp, "w") as f:
                    json.dump(_stats, f)
                os.replace(tmp, FILE)
            except Exception:
                pass
    threading.Thread(target=later, daemon=True).start()


def record(hosts, where="reader"):
    """Count blocked hosts. Only host names are kept, never pages or addresses."""
    global _dirty
    hosts = [str(h).lower()[:100] for h in (hosts or []) if h][:500]
    if not hosts:
        return
    with _lock:
        s = _load()
        day = time.strftime("%Y-%m-%d")
        s["total"] += len(hosts)
        s["days"][day] = s["days"].get(day, 0) + len(hosts)
        s[where] = s.get(where, 0) + len(hosts)
        for h in hosts:
            s["hosts"][h] = s["hosts"].get(h, 0) + 1
        if len(s["hosts"]) > 600:
            s["hosts"] = dict(sorted(s["hosts"].items(), key=lambda kv: -kv[1])[:400])
        if len(s["days"]) > 120:
            for k in sorted(s["days"])[:-90]:
                s["days"].pop(k, None)
        was = _dirty
        _dirty = True
    if not was:
        _save_soon()


def summary():
    with _lock:
        s = _load()
        day = time.strftime("%Y-%m-%d")
        week = sum(v for k, v in s["days"].items() if k >= time.strftime("%Y-%m-%d", time.localtime(time.time() - 6 * 86400)))
        top = sorted(s["hosts"].items(), key=lambda kv: -kv[1])[:15]
        return {"on": not OFF, "total": s["total"], "today": s["days"].get(day, 0), "week": week, "reader": s.get("reader", 0),
                "windows": s.get("window", 0), "top": [{"host": h, "n": n} for h, n in top], "list": len(HOSTS)}


def reset():
    global _stats, _dirty
    with _lock:
        _stats = {"total": 0, "days": {}, "hosts": {}}
        _dirty = True
    _save_soon()


def inject_js():
    """For pages in their own portal window: hide ads it can see and refuse later requests to blocked hosts."""
    return "(function(H){if(window.__khaShield)return;window.__khaShield=1;" + r"""
var hit=[],t=0;function host(u){try{return new URL(u,location.href).hostname.toLowerCase()}catch(e){return ""}}
function bad(u){var h=host(u);if(!h)return false;var p=h.split(".");for(var i=0;i<p.length-1;i++){if(H[p.slice(i).join(".")])return h}return false}
function note(h){hit.push(h);clearTimeout(t);t=setTimeout(function(){try{window.pywebview&&window.pywebview.api&&window.pywebview.api.shield_hit(hit.splice(0))}catch(e){}},1500)}
var F=window.fetch;if(F)window.fetch=function(u,o){var h=bad(u&&u.url||u);if(h){note(h);return Promise.reject(new TypeError("blocked"))}return F.apply(this,arguments)};
var O=XMLHttpRequest.prototype.open;XMLHttpRequest.prototype.open=function(m,u){var h=bad(u);if(h){note(h);arguments[1]="about:blank"}return O.apply(this,arguments)};
if(navigator.sendBeacon){var B=navigator.sendBeacon.bind(navigator);navigator.sendBeacon=function(u,d){var h=bad(u);if(h){note(h);return true}return B(u,d)}}
var SEL='ins.adsbygoogle,[id^="google_ads"],[id^="div-gpt-ad"],[class*="ad-slot"],[class*="adslot"],[class^="ad-container"],[data-ad-slot],[data-google-query-id],.taboola,.OUTBRAIN,[id^="taboola"],iframe[src*="ads"],[aria-label="Advertisement"]';
function sweep(root){(root.querySelectorAll?root:document).querySelectorAll('script[src],iframe[src],img[src],link[href]').forEach(function(e){var h=bad(e.src||e.href);if(h){note(h);e.remove()}});
try{document.querySelectorAll(SEL).forEach(function(e){e.style.setProperty("display","none","important")})}catch(e){}}
new MutationObserver(function(ms){ms.forEach(function(m){m.addedNodes.forEach(function(n){if(n.nodeType!==1)return;var u=n.src||n.href;var h=u&&bad(u);if(h){note(h);n.remove();return}if(n.querySelectorAll)sweep(n)})})}).observe(document.documentElement,{childList:true,subtree:true});
sweep(document);
})(""" + json.dumps({h: 1 for h in sorted(HOSTS)}) + ");"
