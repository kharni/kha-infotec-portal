"""Local weather for the top bar, from Open-Meteo (free, no key, no account).

Your place is one you pick (or the city in your computer's time zone): nothing looks you up by your IP address.
Only the place's rounded coordinates are sent. Results are cached for 15 minutes.
"""
import json
import threading
import time
import urllib.parse
import urllib.request

UA = "KHA-Infotech-Portal weather"
FORECAST = "https://api.open-meteo.com/v1/forecast"
GEOCODE = "https://geocoding-api.open-meteo.com/v1/search"
_cache = {}
_lock = threading.Lock()


def _get(url, timeout=10):
    req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read(2_000_000))


def _cached(key, ttl, fn):
    with _lock:
        hit = _cache.get(key)
        if hit and time.time() - hit[0] < ttl:
            return hit[1]
    val = fn()
    with _lock:
        if len(_cache) > 200:
            _cache.clear()
        _cache[key] = (time.time(), val)
    return val


def places(q):
    """Places matching a name, for the place picker."""
    q = (q or "").strip()[:80]
    if len(q) < 2:
        return {"places": []}

    def go():
        d = _get(GEOCODE + "?" + urllib.parse.urlencode({"name": q, "count": 8, "language": "en", "format": "json"}))
        out = []
        for p in d.get("results") or []:
            try:
                out.append({"name": str(p.get("name", ""))[:80], "admin": str(p.get("admin1") or "")[:80], "country": str(p.get("country") or "")[:60],
                            "cc": str(p.get("country_code") or "")[:4], "lat": round(float(p["latitude"]), 3), "lon": round(float(p["longitude"]), 3)})
            except (KeyError, TypeError, ValueError):
                pass
        return {"places": out}
    return _cached(("p", q.lower()), 86400, go)


def forecast(lat, lon):
    """Now, the next 24 hours and the next 7 days for one place. Units are metric; the page converts."""
    lat, lon = round(float(lat), 2), round(float(lon), 2)
    if not (-90 <= lat <= 90 and -180 <= lon <= 180):
        raise ValueError("That place is off the map")

    def go():
        d = _get(FORECAST + "?" + urllib.parse.urlencode({
            "latitude": lat, "longitude": lon, "timezone": "auto", "forecast_days": 7,
            "current": "temperature_2m,apparent_temperature,relative_humidity_2m,weather_code,is_day,wind_speed_10m,wind_direction_10m,precipitation",
            "hourly": "temperature_2m,weather_code,precipitation_probability,is_day",
            "daily": "weather_code,temperature_2m_max,temperature_2m_min,precipitation_probability_max,uv_index_max,sunrise,sunset",
        }))
        c, h, dl = d.get("current") or {}, d.get("hourly") or {}, d.get("daily") or {}
        now = c.get("time") or ""
        times = h.get("time") or []
        start = next((i for i, t in enumerate(times) if t >= now[:13]), 0)
        hours = [{"t": times[i], "temp": h["temperature_2m"][i], "code": h["weather_code"][i],
                  "rain": (h.get("precipitation_probability") or [None] * len(times))[i], "day": h["is_day"][i]}
                 for i in range(start, min(start + 24, len(times)))]
        days = [{"date": dl["time"][i], "code": dl["weather_code"][i], "max": dl["temperature_2m_max"][i], "min": dl["temperature_2m_min"][i],
                 "rain": (dl.get("precipitation_probability_max") or [None] * 7)[i], "uv": (dl.get("uv_index_max") or [None] * 7)[i],
                 "sunrise": (dl.get("sunrise") or [""] * 7)[i], "sunset": (dl.get("sunset") or [""] * 7)[i]}
                for i in range(len(dl.get("time") or []))]
        return {"now": {"time": now, "temp": c.get("temperature_2m"), "feels": c.get("apparent_temperature"), "humidity": c.get("relative_humidity_2m"),
                        "code": c.get("weather_code"), "day": c.get("is_day"), "wind": c.get("wind_speed_10m"), "wind_dir": c.get("wind_direction_10m"),
                        "precip": c.get("precipitation")},
                "hours": hours, "days": days, "tz": d.get("timezone", ""), "fetched": int(time.time())}
    return _cached(("f", lat, lon), 900, go)
