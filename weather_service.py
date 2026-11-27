"""기상청 단기예보 조회서비스를 이용한 GPS 위치 날씨 조회.

기상청 서비스 이용신청이 승인된 뒤 공공데이터포털 서비스키를 사용합니다.
WEATHER_SERVICE_KEY가 없으면 기존 BUS_SERVICE_KEY를 재사용합니다.
"""
from datetime import datetime, timedelta, timezone
import math
import os
from threading import Lock
import time
from urllib.parse import unquote
import xml.etree.ElementTree as ET

import requests
from dotenv import load_dotenv

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
load_dotenv(os.path.join(BASE_DIR, ".env"))

KST = timezone(timedelta(hours=9))
API_BASE = "https://apis.data.go.kr/1360000/VilageFcstInfoService_2.0"
WEATHER_SERVICE_KEY = os.getenv("WEATHER_SERVICE_KEY") or os.getenv("BUS_SERVICE_KEY")
TIMEOUT_SECONDS = 7
CACHE_SECONDS = 600
RAIN_PTY = {1, 4, 5}
SNOW_PTY = {2, 3, 6, 7}
WEATHER_META = {
    "clear": {"label": "강수 없음", "icon": "☀️"},
    "rain": {"label": "비 예상", "icon": "🌧️"},
    "snow": {"label": "눈 예상", "icon": "❄️"},
}
_cache = {}
_cache_lock = Lock()


def latlon_to_grid(latitude, longitude):
    """위·경도를 기상청 동네예보 격자(nx, ny)로 변환합니다."""
    earth_radius = 6371.00877
    grid_km = 5.0
    standard_lat1 = math.radians(30.0)
    standard_lat2 = math.radians(60.0)
    origin_lon = math.radians(126.0)
    origin_lat = math.radians(38.0)
    origin_x, origin_y = 43, 136

    lat = math.radians(float(latitude))
    lon = math.radians(float(longitude))
    sn = math.log(math.cos(standard_lat1) / math.cos(standard_lat2)) / math.log(
        math.tan(math.pi / 4 + standard_lat2 / 2) / math.tan(math.pi / 4 + standard_lat1 / 2)
    )
    sf = (math.tan(math.pi / 4 + standard_lat1 / 2) ** sn) * math.cos(standard_lat1) / sn
    ro = earth_radius / grid_km * sf / (math.tan(math.pi / 4 + origin_lat / 2) ** sn)
    ra = earth_radius / grid_km * sf / (math.tan(math.pi / 4 + lat / 2) ** sn)
    theta = lon - origin_lon
    if theta > math.pi:
        theta -= 2 * math.pi
    if theta < -math.pi:
        theta += 2 * math.pi
    theta *= sn
    nx = int(math.floor(ra * math.sin(theta) + origin_x + 0.5))
    ny = int(math.floor(ro - ra * math.cos(theta) + origin_y + 0.5))
    return nx, ny


def _fallback(weather, reason):
    key = weather if weather in WEATHER_META else "clear"
    return {
        "weather": key,
        **WEATHER_META[key],
        "temperature_c": None,
        "precipitation_probability_pct": None,
        "source": "fallback",
        "note": f"기상청 날씨 조회 실패: {reason}. 기존 날씨 설정({WEATHER_META[key]['label']})을 사용했습니다.",
    }


def _request_items(endpoint, params):
    if not WEATHER_SERVICE_KEY:
        raise RuntimeError(".env에서 WEATHER_SERVICE_KEY 또는 BUS_SERVICE_KEY를 찾지 못했습니다.")
    query = {
        "serviceKey": unquote(WEATHER_SERVICE_KEY),
        "pageNo": 1,
        "numOfRows": 1000,
        "dataType": "JSON",
        **params,
    }
    response = requests.get(f"{API_BASE}/{endpoint}", params=query, timeout=TIMEOUT_SECONDS)
    response.raise_for_status()
    try:
        payload = response.json()
        root = payload.get("response", {})
        header = root.get("header", {})
        result_code = str(header.get("resultCode", "00"))
        if result_code != "00":
            raise RuntimeError(str(header.get("resultMsg", "기상청 API 오류")))
        items = root.get("body", {}).get("items", {}).get("item", [])
        if isinstance(items, dict):
            items = [items]
        return items or []
    except ValueError:
        # data.go.kr may return XML on gateway-side errors despite dataType=JSON.
        try:
            root = ET.fromstring(response.text)
            code = root.findtext(".//header/resultCode", default="00")
            message = root.findtext(".//header/resultMsg", default="기상청 API 응답 오류")
            if code != "00":
                raise RuntimeError(message)
            return [
                {child.tag: child.text for child in item}
                for item in root.findall(".//body/items/item")
            ]
        except ET.ParseError as exc:
            raise RuntimeError("기상청 응답을 해석하지 못했습니다.") from exc


def _latest_nowcast_time(now):
    """초단기실황의 10분 단위 최신 발표시각을 조회 지연을 감안해 선택합니다."""
    candidate = now - timedelta(minutes=15)
    minute = (candidate.minute // 10) * 10
    return candidate.replace(minute=minute, second=0, microsecond=0)


def _latest_vilage_base(now):
    """단기예보 발표시각(02,05,...,23시) 중 이용 가능한 최신 시각을 찾습니다."""
    available_before = now - timedelta(minutes=15)
    for day_offset in range(0, 2):
        day = available_before.date() - timedelta(days=day_offset)
        for hour in (23, 20, 17, 14, 11, 8, 5, 2):
            issued = datetime(day.year, day.month, day.day, hour, tzinfo=KST)
            if issued <= available_before:
                return issued
    yesterday = now.date() - timedelta(days=1)
    return datetime(yesterday.year, yesterday.month, yesterday.day, 23, tzinfo=KST)


def _category_map(items, value_key):
    result = {}
    for item in items:
        category = str(item.get("category", "")).upper()
        try:
            value = item.get(value_key)
            if value is not None:
                result[category] = str(value).strip()
        except AttributeError:
            continue
    return result


def _number(value):
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _amount_is_positive(value):
    if value is None:
        return False
    text = str(value).strip()
    if text in ("", "강수없음", "적설없음", "0", "0.0"):
        return False
    number = _number(text)
    return number is not None and number > 0 or (number is None and ("미만" in text or "~" in text or "이상" in text))


def get_weather_context(latitude, longitude, fallback_weather="clear"):
    """GPS 위치의 최신 실황과 앞으로 약 3시간 단기예보를 조회합니다."""
    try:
        lat, lon = float(latitude), float(longitude)
        if not (-90 <= lat <= 90 and -180 <= lon <= 180):
            raise ValueError("위치 좌표가 유효하지 않습니다.")
    except (TypeError, ValueError) as exc:
        return _fallback(fallback_weather, str(exc))

    cache_key = (round(lat, 3), round(lon, 3))
    now_epoch = time.time()
    with _cache_lock:
        cached = _cache.get(cache_key)
        if cached and now_epoch - cached[0] < CACHE_SECONDS:
            return dict(cached[1])

    if not WEATHER_SERVICE_KEY:
        return _fallback(fallback_weather, "기상청 API 인증키가 설정되지 않았습니다.")

    try:
        now = datetime.now(KST)
        nx, ny = latlon_to_grid(lat, lon)
        nowcast_base = _latest_nowcast_time(now)
        now_items = _request_items(
            "getUltraSrtNcst",
            {"base_date": nowcast_base.strftime("%Y%m%d"), "base_time": nowcast_base.strftime("%H%M"), "nx": nx, "ny": ny},
        )
        observed = _category_map(now_items, "obsrValue")

        forecast_base = _latest_vilage_base(now)
        forecast_items = _request_items(
            "getVilageFcst",
            {"base_date": forecast_base.strftime("%Y%m%d"), "base_time": forecast_base.strftime("%H%M"), "nx": nx, "ny": ny},
        )

        cutoff = now.replace(minute=0, second=0, microsecond=0) + timedelta(hours=3)
        forecast_by_time = {}
        for item in forecast_items:
            try:
                valid_time = datetime.strptime(
                    str(item.get("fcstDate", "")) + str(item.get("fcstTime", "")), "%Y%m%d%H%M"
                ).replace(tzinfo=KST)
            except (TypeError, ValueError):
                continue
            if now < valid_time <= cutoff:
                forecast_by_time.setdefault(valid_time, {})[str(item.get("category", "")).upper()] = str(item.get("fcstValue", "")).strip()

        forecast_rows = [forecast_by_time[t] for t in sorted(forecast_by_time)]
        current_pty = int(_number(observed.get("PTY")) or 0)
        forecast_ptys = [int(_number(row.get("PTY")) or 0) for row in forecast_rows]
        all_ptys = [current_pty] + forecast_ptys
        snow_expected = any(pty in SNOW_PTY for pty in all_ptys) or any(
            _amount_is_positive(row.get("SNO")) for row in forecast_rows
        )
        rain_expected = any(pty in RAIN_PTY for pty in all_ptys) or any(
            _amount_is_positive(row.get("PCP")) for row in forecast_rows
        )
        # A precipitation chance is used when the forecast type indicates rain/snow even if amount is reported as none.
        probability_values = [_number(row.get("POP")) for row in forecast_rows]
        max_probability = max((v for v in probability_values if v is not None), default=None)
        if max_probability is not None and max_probability >= 50 and any(pty in RAIN_PTY | SNOW_PTY for pty in forecast_ptys):
            rain_expected = rain_expected or any(pty in RAIN_PTY for pty in forecast_ptys)
            snow_expected = snow_expected or any(pty in SNOW_PTY for pty in forecast_ptys)

        weather = "snow" if snow_expected else "rain" if rain_expected else "clear"
        result = {
            "weather": weather,
            **WEATHER_META[weather],
            "temperature_c": round(_number(observed.get("T1H")), 1) if _number(observed.get("T1H")) is not None else None,
            "precipitation_probability_pct": round(max_probability) if max_probability is not None else None,
            "grid": {"nx": nx, "ny": ny},
            "source": "기상청",
            "note": "기상청 초단기실황과 단기예보를 기준으로 도보시간을 보정했습니다.",
        }
        with _cache_lock:
            _cache[cache_key] = (now_epoch, dict(result))
        return result
    except Exception as exc:
        return _fallback(fallback_weather, str(exc)[:180])
