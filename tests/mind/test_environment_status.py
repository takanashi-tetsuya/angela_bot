"""Clock context, bounded city lookup, and evidence-preserving local narration."""
import asyncio
from datetime import datetime, timezone
import os
import unittest
from unittest.mock import AsyncMock, patch

import httpx

from packages.protocol.contracts.identity import PlatformIdentity
from services.core.chatbot import environment_status as status

OWNER = PlatformIdentity("telegram", "42")
ROOM = "telegram:42:root:42"
ENV = {"ANGELA_HOST_DIAGNOSTICS": "1", "ANGELA_HOST_DIAGNOSTICS_TELEGRAM_USER_ID": "42",
       "TELEGRAM_WHITELIST_ENABLED": "true", "TELEGRAM_ALLOWED_USERS": "42", "ANGELA_TIMEZONE": "Asia/Tokyo",
       "ANGELA_WEATHER_ENABLED": "1", "ANGELA_WEATHER_LOCATION": "Tokyo, Japan"}
PLACE = {"results": [{"name": "東京", "admin1": "東京都", "country": "日本", "population": 9733276,
                     "latitude": 35.6895, "longitude": 139.6917}]}
DATA = {"timezone": "Asia/Tokyo", "current": {"time": "2026-12-07T11:00", "temperature_2m": 13.0,
        "apparent_temperature": 11.5, "relative_humidity_2m": 50, "weather_code": 2, "wind_speed_10m": 8},
        "daily": {"time": ["2026-12-07", "2026-12-08"], "temperature_2m_max": [15, 12],
                  "temperature_2m_min": [5, 4], "weather_code": [2, 61], "precipitation_probability_max": [10, 80]}}


class EnvironmentStatusTests(unittest.TestCase):
    def test_authorized_local_clock_and_public_utc_context(self):
        now = datetime(2026, 12, 7, 2, 3, tzinfo=timezone.utc)
        with patch.dict(os.environ, ENV, clear=True):
            self.assertIn("2026-12-07T11:03+09:00 (Asia/Tokyo)", status.clock_prompt(OWNER, ROOM, now))
            self.assertIn("2026-12-07T02:03+00:00 (UTC)", status.clock_prompt(OWNER, "telegram:-99:root:42", now))

    def test_explicit_natural_weather_queries(self):
        for text, expected in [("今天的天氣", status.WeatherRequest(None)), ("明天天氣", status.WeatherRequest(None, True)),
                               ("幫我查一下東京的天氣", status.WeatherRequest("東京")), ("東京明天天氣", status.WeatherRequest("東京", True)),
                               ("明日の天気を教えて", status.WeatherRequest(None, True)), ("東京の天気は？", status.WeatherRequest("東京")),
                               ("今日の東京の天気", status.WeatherRequest("東京")), ("weather in Tokyo tomorrow", status.WeatherRequest("Tokyo", True)),
                               ("/weather Tokyo, Japan", status.WeatherRequest("Tokyo, Japan")), ("我這邊的天氣", status.WeatherRequest(None))]:
            self.assertEqual(status._weather_request(text), expected, text)
        for text in ("我今天看了一部天氣的電影", "請解釋天氣", "幫我查一下後天天氣", "天氣; sudo", "天氣原因是什麼", "請翻譯「東京天氣」"):
            self.assertIsNone(status._weather_request(text), text)
        for text in ("/weather https://example.org", "/weather 123 Main Street", "/weather my address"):
            with self.assertRaises(ValueError):
                status._weather_request(text)

    def test_fixed_weather_endpoints_and_numeric_evidence(self):
        seen = []
        def handler(request):
            seen.append(request)
            if request.url.host == "geocoding-api.open-meteo.com":
                self.assertEqual(request.url.path, "/v1/search")
                self.assertEqual(request.url.params["name"], "Tokyo, Japan")
                return httpx.Response(200, json=PLACE)
            self.assertEqual(request.url.host, "api.open-meteo.com")
            self.assertEqual(request.url.path, "/v1/forecast")
            self.assertEqual(float(request.url.params["latitude"]), 35.6895)
            self.assertEqual(request.url.params["forecast_days"], "2")
            return httpx.Response(200, json=DATA)
        evidence = asyncio.run(status.weather("Tokyo, Japan", transport=httpx.MockTransport(handler)))
        self.assertEqual(len(seen), 2)
        self.assertIn("temperature 13.0°C", evidence)
        self.assertIn("peak precipitation probability 10%", evidence)
        self.assertIn("Open-Meteo", evidence)
        tomorrow = asyncio.run(status.weather("Tokyo, Japan", True, transport=httpx.MockTransport(handler)))
        self.assertIn("2026-12-08", tomorrow)
        self.assertIn("peak precipitation probability 80%", tomorrow)
        self.assertNotIn("current estimate", tomorrow)

    def test_ambiguous_city_stops_before_forecast(self):
        ambiguous = {"results": [dict(PLACE["results"][0], name="A", population=100), dict(PLACE["results"][0], name="B", population=100)]}
        called = []
        def handler(request):
            called.append(request)
            return httpx.Response(200, json=ambiguous)
        with self.assertRaises(LookupError):
            asyncio.run(status.weather("Example", transport=httpx.MockTransport(handler)))
        self.assertEqual(len(called), 1)

    def test_unauthorized_or_invalid_request_never_calls_network(self):
        with patch.dict(os.environ, ENV, clear=True), patch.object(status, "weather", new=AsyncMock()) as weather, patch.object(status, "_narrate", new=AsyncMock()) as narrate:
            self.assertIn("not authorized", asyncio.run(status.environment_reply(OWNER, "天氣如何", "telegram:-99:root:42")))
            self.assertIsNone(asyncio.run(status.environment_reply(OWNER, "我今天看了一部天氣的電影", ROOM)))
            self.assertIn("Specify a public city name", asyncio.run(status.environment_reply(OWNER, "/weather https://example.org", ROOM)))
            weather.assert_not_awaited()
            narrate.assert_not_awaited()

    def test_explicit_weather_and_time_use_model_but_preserve_evidence(self):
        with patch.dict(os.environ, ENV, clear=True), patch.object(status, "weather", new=AsyncMock(return_value="東京: 13°C")) as weather, patch.object(status, "_narrate", new=AsyncMock(return_value="今日は少し冷えるわね。")) as narrate:
            reply = asyncio.run(status.environment_reply(OWNER, "今天的天氣", ROOM))
            self.assertIn("東京: 13°C", reply)
            self.assertIn("今日は少し冷えるわね。", reply)
            weather.assert_awaited_once_with("Tokyo, Japan", False)
            narrate.assert_awaited_once_with("今天的天氣", "public_weather", "東京: 13°C")
            reply = asyncio.run(status.environment_reply(OWNER, "現在幾點了", ROOM))
            self.assertIn("Asia/Tokyo", reply)
            self.assertEqual(narrate.await_count, 2)

    def test_provider_failure_does_not_invent_weather(self):
        with patch.dict(os.environ, ENV, clear=True), patch.object(status, "weather", new=AsyncMock(side_effect=ValueError("bad response"))), patch.object(status, "_narrate", new=AsyncMock()) as narrate:
            self.assertIn("Weather lookup failed", asyncio.run(status.environment_reply(OWNER, "天氣如何", ROOM)))
            narrate.assert_not_awaited()


if __name__ == "__main__":
    unittest.main()
