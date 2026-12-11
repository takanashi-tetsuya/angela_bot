"""Trusted clock context and explicit, bounded public-city weather lookup.

No shell or arbitrary URLs. Only a city name/coordinates selected for the
current direct request are sent to the fixed public weather provider.
"""
from __future__ import annotations

import asyncio
from dataclasses import dataclass
from datetime import datetime, timezone
import json
import logging
import math
import os
import re
import unicodedata
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import httpx

from services.core.chatbot.owner_access import (
    ToolReply,
    authorized_private_owner as _authorized,
    narrate_tool_result as _narrate,
)

logger = logging.getLogger(__name__)
_GEOCODE = "https://geocoding-api.open-meteo.com/v1/search"
_FORECAST = "https://api.open-meteo.com/v1/forecast"
_LIMIT = 65536
_TIME = re.compile(r"(?:現在|现在|目前|今天|今日)?(?:是)?(?:幾點(?:鐘)?|几点(?:钟)?|什麼時間|什么时间|日期|時間|时间)(?:了|是多少|是什麼|是什么)?|今(?:は)?何時(?:ですか|なの)?|今の時刻(?:を教えて)?|今日(?:は)?何日(?:ですか)?|(?:what(?: is|'s) the (?:current )?time|what time is it|what(?: is|'s) today's date)|/time", re.I)
_WEATHER = re.compile(r"(?:天氣|天气|天気|weather)", re.I)


@dataclass(frozen=True)
class WeatherRequest:
    city: str | None
    tomorrow: bool = False


def _private(identity, session_key):
    try:
        return _authorized(identity, session_key)
    except ValueError:
        return False


def _weather_enabled(private: bool) -> bool:
    return private and os.getenv("ANGELA_WEATHER_ENABLED") == "1"


def weather_capability_context(identity, session_key, text: str) -> str:
    """Describe the dedicated feature only when its subject is relevant."""
    if not _WEATHER.search(text):
        return ""
    if not _weather_enabled(_private(identity, session_key)):
        return "The dedicated public-city weather lookup is not enabled for this conversation."
    return ("The dedicated weather feature is enabled for explicit public-city queries through the application. "
            "It uses a fixed public weather service and asks for a city if no default is configured. "
            "Availability of a forecast requires a successful lookup; forecasts are model estimates.")


def _clock(private=True, now=None):
    moment = now or datetime.now(timezone.utc)
    if not private:
        return moment.astimezone(timezone.utc), "UTC"
    zone = os.getenv("ANGELA_TIMEZONE", "").strip()
    if zone:
        try:
            return moment.astimezone(ZoneInfo(zone)), zone
        except (ZoneInfoNotFoundError, ValueError):
            logger.warning("Invalid configured local timezone; using system local timezone")
    local = moment.astimezone()
    return local, local.tzname() or "system local timezone"


def clock_prompt(identity, session_key, now=None):
    moment, zone = _clock(_private(identity, session_key), now)
    return ("CURRENT CLOCK (trusted application time for this turn): "
            f"{moment.isoformat(timespec='minutes')} ({zone}), {moment.strftime('%A')}. "
            "Use this to resolve today, tomorrow and the current time; do not treat it as a memory or a weather observation.")


def _city(value):
    if not isinstance(value, str):
        raise ValueError("Expected a city name")
    value = " ".join(value.strip().split())
    if (not 2 <= len(value) <= 60 or not any(c.isalpha() for c in value)
            or re.search(r"我家|我住|住址|我的|你家|你住|住處|住处|地址|自宅|住所|ホテル|\b(?:my home|my address|near me|here)\b", value, re.I)):
        raise ValueError("Specify a public city name")
    if any(not (c.isalpha() or unicodedata.category(c).startswith("M") or c in " ,-'’・") for c in value):
        raise ValueError("Specify a public city name, not an address, URL or coordinates")
    return value


def _requested_city(value):
    if not value or value.strip().casefold() in {"這裡", "这里", "這邊", "这边", "我這邊", "我这边", "當地", "当地", "附近", "こちら", "ここ", "現在地", "here", "near me"}:
        return None
    return _city(value)


def _weather_request(text):
    if not isinstance(text, str) or len(text) > 100 or any(c in text for c in "\r\n\x00"):
        return None
    clean = text.strip().rstrip("。！？!?？").strip()
    if clean == "/weather":
        return WeatherRequest(None)
    if clean.startswith("/weather "):
        return WeatherRequest(_requested_city(clean[9:]))
    if not _WEATHER.search(clean):
        return None
    # Full-match only direct questions; do not turn quoted text or general talk into a network request.
    if any(c in clean for c in '"`「」『』;|&<>/\\:$'):
        return None
    tomorrow = bool(re.search(r"明天|明日|tomorrow", clean, re.I))
    if re.search(r"後天|后天|昨日|昨天|下週|下周|来週|来週|next week|yesterday", clean, re.I):
        return None
    if re.search(r"weather", clean, re.I):
        match = re.fullmatch(r"(?:(?:what(?: is|'s) (?:the )?|how(?: is|'s) (?:the )?|(?:please )?check (?:the )?))?(?:today(?:'s)? |tomorrow(?:'s)? )?weather(?: (?:in|for) (?P<city>.+?))?(?: today| tomorrow)?", clean, re.I)
        if not match:
            return None
        city = match.group("city")
        return WeatherRequest(_requested_city(city), tomorrow)
    if "天気" in clean:
        match = re.fullmatch(r"(?:(?:今日|明日|今)の)?(?:(?P<city>[^の]+?)の)?(?:(?:今日|明日|今)の)?天気(?:は|を(?:教えて|調べて|確認して)|はどう(?:ですか)?|どう(?:ですか)?)?", clean)
        if not match:
            return None
        city = match.group("city")
        return WeatherRequest(_requested_city(city), tomorrow)
    # Chinese forms such as 今天天氣、東京明天天氣、幫我查一下東京的天氣.
    match = re.fullmatch(r"(?:請|请)?(?:幫我|帮我)?(?:查(?:一下|詢|询|看)?|看看|告訴我|告诉我)?(?:今天|今日|明天|明日|目前|現在|现在)?(?P<city>.*?)(?:今天|今日|明天|明日|目前|現在|现在)?(?:的)?(?:天氣|天气)(?:如何|怎樣|怎样|怎麼樣|怎么样|情況|情况|預報|预报|好嗎|好吗)?", clean)
    if not match:
        return None
    city = (match.group("city") or "").strip()
    if city in {"今日", "今天", "明天", "明日", "目前", "現在", "现在", "的"}:
        city = ""
    if city and re.search(r"故事|小說|小说|電影|电影|解釋|解释|為什麼|为什么|如何|請|请|幫我|帮我", city):
        return None
    return WeatherRequest(_requested_city(city), tomorrow)


async def _get(client, url, params):
    if url not in {_GEOCODE, _FORECAST}:
        raise ValueError("Unregistered weather endpoint")
    async with client.stream("GET", url, params=params) as response:
        response.raise_for_status()
        data = bytearray()
        async for chunk in response.aiter_bytes():
            data.extend(chunk)
            if len(data) > _LIMIT:
                raise ValueError("Weather response exceeds limit")
    result = json.loads(data)
    if not isinstance(result, dict) or result.get("error"):
        raise ValueError("Weather service unavailable")
    return result


def _number(value, low, high):
    if type(value) not in (int, float) or not math.isfinite(value) or not low <= value <= high:
        raise ValueError("Invalid weather value")
    return value


def _label(value):
    if not isinstance(value, str) or len(value) > 80 or any(ord(c) < 32 for c in value):
        raise ValueError("Invalid public location label")
    return value


def _place(result):
    candidates = result.get("results")
    if not isinstance(candidates, list) or not candidates:
        raise LookupError("City not found")
    rows = [row for row in candidates[:5] if isinstance(row, dict)]
    if not rows:
        raise LookupError("City not found")
    first = rows[0]
    # Only accept an unambiguous result or a clearly dominant populated place.
    if len(rows) > 1:
        a = first.get("population", 0)
        others = [row.get("population", 0) for row in rows[1:]]
        if type(a) is not int or a <= 0 or any(type(x) is not int for x in others) or a < 5 * max(1, *others):
            labels = [", ".join(_label(row[k]) for k in ("name", "admin1", "country") if row.get(k)) for row in rows[:3]]
            raise LookupError("City ambiguous: " + " / ".join(labels))
    label = ", ".join(_label(first[k]) for k in ("name", "admin1", "country") if first.get(k))
    if not label:
        raise ValueError("Missing public location label")
    return label, _number(first.get("latitude"), -90, 90), _number(first.get("longitude"), -180, 180)


def _condition(code):
    code = _number(code, 0, 99)
    if code != int(code):
        raise ValueError("Invalid condition code")
    if code == 0: return "Clear"
    if code in (1, 2): return "Partly cloudy"
    if code == 3: return "Overcast"
    if code in (45, 48): return "Fog"
    if code in (51, 53, 55, 56, 57): return "Drizzle"
    if code in (61, 63, 65, 66, 67, 80, 81, 82): return "Rain"
    if code in (71, 73, 75, 77, 85, 86): return "Snow"
    if code in (95, 96, 99): return "Thunderstorm"
    return f"Unknown (WMO {int(code)})"


def _iso(value, date_only=False):
    if not isinstance(value, str) or len(value) > 32:
        raise ValueError("Invalid forecast timestamp")
    stamp = datetime.fromisoformat(value)
    return stamp.date().isoformat() if date_only else stamp.isoformat(timespec="minutes")


async def weather(city, tomorrow=False, *, transport=None):
    city = _city(city)
    async with httpx.AsyncClient(trust_env=False, follow_redirects=False, timeout=8, transport=transport) as client:
        places = await _get(client, _GEOCODE, {"name": city, "count": 5, "language": "en", "format": "json"})
        label, lat, lon = _place(places)
        data = await _get(client, _FORECAST, {"latitude": lat, "longitude": lon, "timezone": "auto", "forecast_days": 2,
            "temperature_unit": "celsius", "wind_speed_unit": "kmh",
            "current": "temperature_2m,apparent_temperature,relative_humidity_2m,weather_code,wind_speed_10m",
            "daily": "weather_code,temperature_2m_max,temperature_2m_min,precipitation_probability_max"})
    zone = _label(data.get("timezone"))
    daily = data["daily"]
    idx = int(tomorrow)
    date = _iso(daily["time"][idx], True)
    hi = _number(daily["temperature_2m_max"][idx], -90, 65)
    lo = _number(daily["temperature_2m_min"][idx], -90, 65)
    chance = _number(daily["precipitation_probability_max"][idx], 0, 100)
    forecast = f"{date} forecast: {_condition(daily['weather_code'][idx])}; maximum {hi}°C; minimum {lo}°C; peak precipitation probability {chance}%"
    lines = [f"Location: {label} ({zone})"]
    if not tomorrow:
        current = data["current"]
        time = _iso(current["time"])
        temperature = _number(current["temperature_2m"], -90, 65)
        feels = _number(current["apparent_temperature"], -110, 80)
        humidity = _number(current["relative_humidity_2m"], 0, 100)
        wind = _number(current["wind_speed_10m"], 0, 400)
        lines.append(f"{time} current estimate: {_condition(current['weather_code'])}; temperature {temperature}°C; feels like {feels}°C; humidity {humidity}%; wind {wind}km/h")
    lines.append(forecast)
    lines.append("Source: Open-Meteo (model estimates and forecasts) https://open-meteo.com/")
    return "\n".join(lines)


async def environment_reply(identity, text, session_key):
    if not isinstance(text, str) or len(text) > 160:
        return None
    clean = text.strip().rstrip("。！？!?").strip()
    private = _private(identity, session_key)
    if _TIME.fullmatch(clean):
        moment, zone = _clock(private)
        evidence = f"Current time: {moment.isoformat(timespec='seconds')} ({zone})"
        operation = "local_time"
    else:
        try:
            request = _weather_request(text)
        except ValueError:
            return "Specify a public city name, not an address or URL." if _WEATHER.search(text) else None
        if request is None:
            return None
        if not _weather_enabled(private):
            return "Weather lookup is not authorized in this conversation."
        city = request.city or os.getenv("ANGELA_WEATHER_LOCATION", "").strip()
        if not city:
            return "Specify a city."
        try:
            evidence = await asyncio.wait_for(weather(city, request.tomorrow), timeout=20)
        except LookupError as error:
            if str(error).startswith("City ambiguous: "):
                return "Multiple locations match. Specify a country or region.\n" + str(error).removeprefix("City ambiguous: ")
            return "City not found. Specify a country or region."
        except (httpx.HTTPError, asyncio.TimeoutError, ValueError, KeyError, TypeError, IndexError):
            logger.warning("Public weather lookup unavailable")
            return "Weather lookup failed."
        operation = "public_weather"
    logger.info("Environment lookup completed: tool=%s", operation)
    if clean.startswith("/"):
        return evidence
    try:
        reply = await asyncio.wait_for(_narrate(text, operation, evidence), timeout=35)
    except Exception:
        logger.warning("Environment narration unavailable: tool=%s", operation)
        return evidence
    return ToolReply(reply + "\n\n[Measured result]\n" + evidence, narrated=True)
