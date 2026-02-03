import requests

def get_openweather(api_key: str, lat: float, lon: float) -> dict:
    if not api_key:
        return {"ok": False, "error": "OWM_API_KEY missing"}

    url = "https://api.openweathermap.org/data/3.0/onecall"
    params = {
        "lat": lat, "lon": lon,
        "appid": api_key,
        "units": "metric",
        "exclude": "minutely,daily,alerts"
    }
    r = requests.get(url, params=params, timeout=8)
    r.raise_for_status()
    j = r.json()

    cur = j.get("current", {})
    hourly = (j.get("hourly") or [])[:12]

    # 다음 2시간 강수확률(pop) 중 최대값 사용
    pops = [h.get("pop", 0.0) for h in hourly[:2] if isinstance(h, dict)]
    precip_prob = max(pops) if pops else 0.0

    return {
        "ok": True,
        "temp": cur.get("temp"),
        "feels_like": cur.get("feels_like"),
        "humidity": cur.get("humidity"),
        "wind": cur.get("wind_speed"),
        "precip_prob": float(precip_prob),
        "raw": j
    }