import json
import math
from pathlib import Path

from route_data import get_route_data

BASE_DIR = Path(__file__).resolve().parent
PROFILE_PATH = BASE_DIR / "profile.json"

BASE_BOARDING_BUFFER_SEC = 20
CROSSWALK_SIGNAL_WAIT_SEC = 15
MAX_RUN_MIN = 4.0
MAX_RUN_DISTANCE_M = 700
DEFAULT_MAX_SPRINT_MIN = 2.0

WEATHER_SPEED_FACTORS = {
    "clear": {"label": "맑음", "walk": 1.00, "run": 1.00, "sprint": 1.00},
    "rain":  {"label": "비",   "walk": 0.90, "run": 0.85, "sprint": 0.80},
    "snow":  {"label": "눈",   "walk": 0.80, "run": 0.70, "sprint": 0.60},
}

# 프론트엔드(index.html) LUGGAGE_CONFIG와 완전히 동일한 계수
LUGGAGE_SPEED_FACTORS = {
    "none":  {"label": "짐 없음",   "walk": 1.00, "run": 1.00, "sprint": 1.00},
    "light": {"label": "가벼운 짐", "walk": 0.95, "run": 0.92, "sprint": 0.90},
    "heavy": {"label": "무거운 짐", "walk": 0.90, "run": 0.85, "sprint": 0.75},
}


def load_speeds():
    """profile.json에서 저장된 걸음/뛰기/질주 속도와 안전 옵션을 읽습니다."""
    walk_kmh = 4.5
    run_kmh = 8.0
    sprint_kmh = 12.0
    max_sprint_min = DEFAULT_MAX_SPRINT_MIN
    luggage = "none"

    if PROFILE_PATH.exists():
        try:
            profile = json.loads(PROFILE_PATH.read_text(encoding="utf-8"))
            w = float(profile.get("walk", 0))
            r = float(profile.get("run", 0))
            s = float(profile.get("sprint", 0))
            m = float(profile.get("max_sprint_min", DEFAULT_MAX_SPRINT_MIN))
            if math.isfinite(w) and w > 0:
                walk_kmh = w
            if math.isfinite(r) and r > 0:
                run_kmh = r
            if math.isfinite(s) and s > 0:
                sprint_kmh = s
            if math.isfinite(m) and 0.5 <= m <= 10.0:
                max_sprint_min = m
            if profile.get("luggage") in LUGGAGE_SPEED_FACTORS:
                luggage = profile["luggage"]
        except (ValueError, TypeError, json.JSONDecodeError):
            pass

    return walk_kmh, run_kmh, sprint_kmh, max_sprint_min, luggage


def compute_effective_speeds(
    walk_kmh=None,
    run_kmh=None,
    sprint_kmh=None,
    weather="clear",
    luggage=None,
    max_sprint_min=None,
):
    """기본 속도·날씨·짐·전력질주 한계를 정규화하고 실효 속도를 계산합니다."""
    saved_walk, saved_run, saved_sprint, saved_max_sprint, saved_luggage = load_speeds()
    base_walk = float(walk_kmh) if walk_kmh and float(walk_kmh) > 0 else saved_walk
    base_run = float(run_kmh) if run_kmh and float(run_kmh) > 0 else saved_run
    base_sprint = float(sprint_kmh) if sprint_kmh and float(sprint_kmh) > 0 else saved_sprint

    weather_key = str(weather or "clear").strip().lower()
    if weather_key not in WEATHER_SPEED_FACTORS:
        weather_key = "clear"
    w_info = WEATHER_SPEED_FACTORS[weather_key]

    luggage_key = str(luggage or saved_luggage or "none").strip().lower()
    if luggage_key not in LUGGAGE_SPEED_FACTORS:
        luggage_key = "none"
    l_info = LUGGAGE_SPEED_FACTORS[luggage_key]

    try:
        limit_min = float(max_sprint_min) if max_sprint_min is not None else saved_max_sprint
        if not math.isfinite(limit_min) or limit_min <= 0:
            limit_min = DEFAULT_MAX_SPRINT_MIN
    except (TypeError, ValueError):
        limit_min = saved_max_sprint
    limit_min = max(0.5, min(10.0, round(limit_min, 1)))

    eff_walk = max(0.5, round(base_walk * w_info["walk"] * l_info["walk"], 2))
    eff_run = max(0.5, round(base_run * w_info["run"] * l_info["run"], 2))
    eff_sprint = max(0.5, round(base_sprint * w_info["sprint"] * l_info["sprint"], 2))

    return {
        "weather": weather_key,
        "weather_label": w_info["label"],
        "luggage": luggage_key,
        "luggage_label": l_info["label"],
        "max_sprint_min": limit_min,
        "max_sprint_sec": int(round(limit_min * 60)),
        "walk_speed_kmh": round(base_walk, 2),
        "run_speed_kmh": round(base_run, 2),
        "sprint_speed_kmh": round(base_sprint, 2),
        "effective_walk_speed_kmh": eff_walk,
        "effective_run_speed_kmh": eff_run,
        "effective_sprint_speed_kmh": eff_sprint,
    }


def _build_env_caution(weather_key: str, luggage_key: str) -> str:
    if weather_key == "snow" and luggage_key == "heavy":
        return " 눈길에 무거운 짐까지 있어 평소보다 천천히 걸어가야 할 거예요. 빙판길 낙상에 각별히 주의하세요!"
    if weather_key == "rain" and luggage_key == "heavy":
        return " 비가 오고 무거운 짐이 있어 평소보다 천천히 걸어가야 할 거예요. 빗길 미끄럼에 주의하세요."
    if weather_key == "snow":
        return " 눈이 와서 평소보다 천천히 걸어가야 할 거예요. 빙판길 낙상에 주의하세요!"
    if weather_key == "rain":
        return " 비가 오니까 평소보다 천천히 걸어가야 할 거예요. 빗길 미끄럼에 주의하세요."
    if luggage_key == "heavy":
        return " 무거운 짐이 있어 이동 속도가 줄어들어요. 무리하지 말고 이동하세요."
    if luggage_key == "light":
        return " 가벼운 짐을 감안해 이동 속도를 소폭 보정했습니다."
    return ""


def evaluate_coaching(
    distance_m,
    bus_sec,
    crosswalk_count,
    speed_ctx,
    destination_walk_distance_m=0,
    destination_walk_crosswalk_count=None,
    next_bus_sec=None,
    has_bus_route=True,
):
    """탑승 정류장 거리·버스 도착시간·날씨/짐/안전장치를 바탕으로 코칭 결과를 계산합니다."""
    distance_m = int(distance_m or 0)
    crosswalks = int(crosswalk_count or 0)
    signal_buffer_sec = BASE_BOARDING_BUFFER_SEC + (crosswalks * CROSSWALK_SIGNAL_WAIT_SEC)

    eff_walk_kmh = speed_ctx["effective_walk_speed_kmh"]
    eff_run_kmh = speed_ctx["effective_run_speed_kmh"]
    eff_sprint_kmh = speed_ctx["effective_sprint_speed_kmh"]
    weather_key = speed_ctx["weather"]
    luggage_key = speed_ctx["luggage"]
    limit_min = speed_ctx["max_sprint_min"]
    max_sprint_sec = speed_ctx["max_sprint_sec"]
    max_run_sec = int(round(MAX_RUN_MIN * 60))

    pure_walk_sec = math.ceil(distance_m / (eff_walk_kmh / 3.6)) if distance_m > 0 else 0
    pure_run_sec = math.ceil(distance_m / (eff_run_kmh / 3.6)) if distance_m > 0 else 0
    pure_sprint_sec = math.ceil(distance_m / (eff_sprint_kmh / 3.6)) if distance_m > 0 else 0

    walk_time_sec = pure_walk_sec + signal_buffer_sec
    run_time_sec = pure_run_sec + signal_buffer_sec
    sprint_time_sec = pure_sprint_sec + signal_buffer_sec

    last_walk_m = int(destination_walk_distance_m or 0)
    last_cw = int(destination_walk_crosswalk_count or 0)
    last_walk_time_sec = (
        math.ceil(last_walk_m / (eff_walk_kmh / 3.6)) + (last_cw * CROSSWALK_SIGNAL_WAIT_SEC)
        if last_walk_m > 0
        else 0
    )
    total_walk_time_sec = walk_time_sec + last_walk_time_sec

    safety_blocked_reason = ""
    env_caution = _build_env_caution(weather_key, luggage_key)

    if not has_bus_route:
        can_catch_bus = False
        coaching_status = "no_direct"
        coaching_title = "직행 버스 노선이 없습니다. 자동 경로 안내에서 환승 또는 도보 경로를 확인하세요."
    elif bus_sec is None:
        can_catch_bus = None
        coaching_status = "unknown"
        coaching_title = f"실시간 버스 도착정보가 없어 기본 도보 기준으로 안내합니다.{env_caution}"
    elif walk_time_sec <= bus_sec:
        can_catch_bus = True
        coaching_status = "relaxed"
        coaching_title = f"여유 있습니다! 평소 걷는 속도를 유지하세요.{env_caution}"
    elif run_time_sec <= bus_sec:
        if distance_m > MAX_RUN_DISTANCE_M or pure_run_sec > max_run_sec:
            can_catch_bus = False
            coaching_status = "planb"
            safety_blocked_reason = f"구보 안전 한계({MAX_RUN_DISTANCE_M}m / {MAX_RUN_MIN:g}분) 초과"
            coaching_title = (
                f"정류장까지 {distance_m}m로 장거리 구보가 필요해 안전을 위해 다음 버스로 안내합니다.{env_caution}"
            )
        else:
            can_catch_bus = True
            coaching_status = "urgent"
            coaching_title = f"가볍게 뛰셔야 합니다! 본인의 뛰는 속도로 전환하세요!{env_caution}"
    elif sprint_time_sec <= bus_sec:
        if weather_key == "snow":
            can_catch_bus = False
            coaching_status = "planb"
            safety_blocked_reason = "눈길·빙판 전력질주 낙상 방지"
            coaching_title = "눈길에는 전력질주가 매우 위험합니다! 미끄럼 방지를 위해 다음 버스를 이용하세요."
        elif luggage_key == "heavy":
            can_catch_bus = False
            coaching_status = "planb"
            safety_blocked_reason = "무거운 짐 휴대 시 전력질주 제한"
            coaching_title = "무거운 짐을 든 상태의 전력질주는 부상 위험이 큽니다! 다음 버스를 이용하세요."
        elif pure_sprint_sec > max_sprint_sec:
            can_catch_bus = False
            coaching_status = "planb"
            need_min = round(pure_sprint_sec / 60, 1)
            safety_blocked_reason = f"전력질주 허용 한계({limit_min:g}분) 초과"
            coaching_title = (
                f"전력질주가 {need_min}분 필요해 설정 한계({limit_min:g}분)를 초과합니다! "
                "무리하지 말고 다음 버스를 이용하세요."
            )
        else:
            can_catch_bus = True
            coaching_status = "sprint"
            coaching_title = f"지금 전력 질주 시 간신히 탑승 가능합니다!{env_caution}"
    else:
        can_catch_bus = False
        coaching_status = "planb"
        coaching_title = f"무리해서 뛰지 마세요! 다음 버스로 안내합니다.{env_caution}"

    next_bus_note = ""
    if coaching_status == "planb" and next_bus_sec is not None:
        wait_next = int(next_bus_sec) - walk_time_sec
        if wait_next >= 0:
            next_bus_note = (
                f"다음 버스는 약 {math.ceil(next_bus_sec / 60)}분 후 도착하며, "
                f"걸어가면 정류장에서 약 {math.ceil(wait_next / 60)}분 대기합니다."
            )
        else:
            next_bus_note = (
                f"다음 버스({math.ceil(next_bus_sec / 60)}분 후)도 도보로는 약 "
                f"{math.ceil(-wait_next / 60)}분 부족하니 여유 있게 이동하세요."
            )

    return {
        **speed_ctx,
        "env_caution": env_caution.strip(),
        "safety_blocked_reason": safety_blocked_reason,
        "sprint_limit_exceeded": bool(safety_blocked_reason),
        "signal_buffer_sec": signal_buffer_sec,
        "pure_walk_sec": pure_walk_sec,
        "pure_run_sec": pure_run_sec,
        "pure_sprint_sec": pure_sprint_sec,
        "walking_time_sec": walk_time_sec,
        "walking_time_min": math.ceil(walk_time_sec / 60) if walk_time_sec > 0 else 0,
        "destination_walk_time_sec": last_walk_time_sec,
        "total_walking_time_sec": total_walk_time_sec,
        "run_time_sec": run_time_sec,
        "sprint_time_sec": sprint_time_sec,
        "safety_margin_sec": signal_buffer_sec,
        "required_time_sec": run_time_sec,
        "can_catch_bus": can_catch_bus,
        "coaching_status": coaching_status,
        "coaching_title": coaching_title,
        "next_bus_note": next_bus_note,
    }


def get_bus_feature(
    start_lat,
    start_lon,
    cafe_lat,
    cafe_lon,
    walking_speed_kmh=None,
    run_speed_kmh=None,
    sprint_speed_kmh=None,
    weather="clear",
    luggage=None,
    max_sprint_min=None,
):
    """출발지·카페 좌표, 개인 3단계 속도, 날씨·짐 감속, 횡단보도 대기, 안전장치를 결합해 코칭 결과를 반환합니다."""
    coordinates = (start_lat, start_lon, cafe_lat, cafe_lon)
    try:
        start_lat, start_lon, cafe_lat, cafe_lon = tuple(float(v) for v in coordinates)
    except (TypeError, ValueError):
        raise ValueError("출발지와 카페 좌표는 숫자여야 합니다.")

    if not all(math.isfinite(v) for v in (start_lat, start_lon, cafe_lat, cafe_lon)):
        raise ValueError("좌표에 유효하지 않은 값이 포함되어 있습니다.")

    speed_ctx = compute_effective_speeds(
        walk_kmh=walking_speed_kmh,
        run_kmh=run_speed_kmh,
        sprint_kmh=sprint_speed_kmh,
        weather=weather,
        luggage=luggage,
        max_sprint_min=max_sprint_min,
    )

    route_result = get_route_data(
        start_lat=start_lat,
        start_lon=start_lon,
        cafe_lat=cafe_lat,
        cafe_lon=cafe_lon,
        run_speed_kmh=speed_ctx["effective_run_speed_kmh"],
    )

    has_bus_route = bool(route_result.get("route_cd") and route_result.get("alighting_stop"))

    coaching = evaluate_coaching(
        distance_m=route_result["distance_m"],
        bus_sec=route_result["bus_sec"],
        crosswalk_count=route_result["crosswalk_count"],
        speed_ctx=speed_ctx,
        destination_walk_distance_m=route_result.get("destination_walk_distance_m", 0),
        destination_walk_crosswalk_count=route_result.get("destination_walk_crosswalk_count"),
        next_bus_sec=route_result.get("next_bus_sec"),
        has_bus_route=has_bus_route,
    )

    return {**route_result, **coaching}
