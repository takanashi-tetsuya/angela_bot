"""Weather from Open-Meteo (no key needed)."""
from __future__ import annotations

import httpx

from angela.domain import ToolResult

from .base import Tool, ToolContext, as_json, params

_GEO = "https://geocoding-api.open-meteo.com/v1/search"
_FORECAST = "https://api.open-meteo.com/v1/forecast"
_CODES = {0: "clear", 1: "mainly clear", 2: "partly cloudy", 3: "overcast", 45: "fog", 48: "rime fog",
          51: "light drizzle", 53: "drizzle", 55: "dense drizzle", 61: "light rain", 63: "rain", 65: "heavy rain",
          66: "freezing rain", 67: "heavy freezing rain", 71: "light snow", 73: "snow", 75: "heavy snow",
          77: "snow grains", 80: "rain showers", 81: "rain showers", 82: "violent rain showers",
          85: "snow showers", 86: "heavy snow showers", 95: "thunderstorm", 96: "thunderstorm with hail",
          99: "thunderstorm with heavy hail"}


async def forecast(location: str, days: int = 3, *, transport: httpx.AsyncBaseTransport | None = None) -> dict:
    async with httpx.AsyncClient(transport=transport, timeout=10.0) as client:
        geo = await client.get(_GEO, params={"name": location, "count": 1, "format": "json"})
        geo.raise_for_status()
        places = geo.json().get("results") or []
        if not places:
            raise ValueError(f"place not found: {location}")
        place = places[0]
        response = await client.get(_FORECAST, params={
            "latitude": place["latitude"], "longitude": place["longitude"], "timezone": "auto",
            "forecast_days": max(1, min(days, 7)),
            "current": "temperature_2m,apparent_temperature,weather_code,wind_speed_10m,relative_humidity_2m",
            "daily": "weather_code,temperature_2m_max,temperature_2m_min,precipitation_probability_max",
        })
        response.raise_for_status()
        data = response.json()
    current = data.get("current", {})
    daily = data.get("daily", {})
    return {
        "place": ", ".join(str(part) for part in (place.get("name"), place.get("admin1"), place.get("country")) if part),
        "now": {"time": current.get("time"), "weather": _CODES.get(current.get("weather_code"), "unknown"),
                "temperature_c": current.get("temperature_2m"), "feels_like_c": current.get("apparent_temperature"),
                "humidity": current.get("relative_humidity_2m"), "wind_kmh": current.get("wind_speed_10m")},
        "days": [{"date": date, "weather": _CODES.get(code, "unknown"), "min_c": low, "max_c": high, "rain_chance": rain}
                 for date, code, low, high, rain in zip(
                     daily.get("time", []), daily.get("weather_code", []), daily.get("temperature_2m_min", []),
                     daily.get("temperature_2m_max", []), daily.get("precipitation_probability_max", []), strict=False)],
    }


def weather_tools(default_location: str) -> list[Tool]:
    async def handler(args: dict, _: ToolContext) -> ToolResult:
        location = str(args.get("location") or default_location).strip()
        if not location:
            return ToolResult("error: no location given and no default location configured; ask the owner")
        return ToolResult(as_json(await forecast(location, int(args.get("days") or 3))))

    hint = f" Defaults to {default_location}." if default_location else ""
    return [Tool("get_weather", "Current weather and a short forecast for a place." + hint,
                 params({"location": {"type": "string", "description": "City or place name."},
                         "days": {"type": "integer", "minimum": 1, "maximum": 7}}, required=[]), handler)]
