import csv
import io
import json
import os
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Optional

from fastapi import FastAPI, HTTPException, Response
from fastapi.responses import FileResponse, StreamingResponse
from pydantic import BaseModel

import llm_cafe
from auto_route import get_automatic_route
from bus_feature import compute_effective_speeds, get_bus_feature
from route_data import get_arrival_items, get_valid_bus_seconds, get_walking_route, normalize_ars_id
from weather_service import get_weather_context

KST = timezone(timedelta(hours=9))

app = FastAPI(title="문오이 지도 - 초개인화 보행 코칭 & AI 장소 추천")

BASE_DIR = Path(__file__).resolve().parent
PROFILE_PATH = BASE_DIR / "profile.json"
LOGS_PATH = BASE_DIR / "experiment_logs.json"

DEFAULT_PROFILE = {
    "walk": 4.5,
    "run": 8.0,
    "sprint": 12.0,
    "max_sprint_min": 2.0,
    "luggage": "none",
    "measured": [],
    "body": {},
}

MANUAL_WEATHER_META = {
    "clear": {"label": "맑음(수동)", "icon": "☀️"},
    "rain": {"label": "비(수동)", "icon": "🌧️"},
    "snow": {"label": "눈(수동)", "icon": "❄️"},
}


class ChatRequest(BaseModel):
    query: str
    area: str = "대전 유성구 궁동/어은동"
    radius: str = "1km"
    start_lat: Optional[float] = None
    start_lon: Optional[float] = None


class SpeedProfile(BaseModel):
    walk: float = 0.0
    run: float = 0.0
    sprint: float = 0.0
    max_sprint_min: float = 2.0
    luggage: str = "none"
    measured: list = []
    body: Optional[dict] = None


class BusRouteRequest(BaseModel):
    start_lat: float
    start_lon: float
    cafe_lat: float
    cafe_lon: float
    walk_speed: Optional[float] = None
    run_speed: Optional[float] = None
    sprint_speed: Optional[float] = None
    weather: str = "clear"
    luggage: Optional[str] = None
    max_sprint_min: Optional[float] = None
    use_live_weather: bool = True


class WalkingRouteRequest(BaseModel):
    start_lat: float
    start_lon: float
    destination_lat: float
    destination_lon: float
    walk_speed: Optional[float] = None
    weather: str = "clear"
    luggage: Optional[str] = None


class ExperimentLogRequest(BaseModel):
    route_label: str
    distance_m: int
    crosswalk_count: int = 0
    predicted_sec: int
    baseline_sec: int
    actual_sec: int
    weather: str = "clear"
    luggage: str = "none"


def resolve_html(filename: str) -> Path:
    for candidate in (BASE_DIR / filename, BASE_DIR / "static" / filename):
        if candidate.exists():
            return candidate
    raise HTTPException(status_code=404, detail=f"{filename} 파일을 찾을 수 없습니다.")


@app.get("/favicon.ico")
def favicon():
    return Response(status_code=204)


@app.get("/")
def serve_home():
    return FileResponse(resolve_html("index.html"))


@app.get("/bus-route")
def serve_bus_route():
    return FileResponse(resolve_html("bus_route_screen.html"))


@app.get("/api/profile")
def get_profile():
    if PROFILE_PATH.exists():
        try:
            saved = json.loads(PROFILE_PATH.read_text(encoding="utf-8"))
            if isinstance(saved, dict):
                return {**DEFAULT_PROFILE, **saved}
        except json.JSONDecodeError:
            pass
    return DEFAULT_PROFILE


@app.post("/api/profile")
def save_profile(profile: SpeedProfile):
    luggage_val = profile.luggage if profile.luggage in ("none", "light", "heavy") else "none"
    body_clean = {}
    if isinstance(profile.body, dict):
        for k in ("h", "f"):
            try:
                v = float(profile.body[k])
                if v > 0:
                    body_clean[k] = round(v, 1)
            except (KeyError, TypeError, ValueError):
                pass
    elif PROFILE_PATH.exists():
        try:
            existing = json.loads(PROFILE_PATH.read_text(encoding="utf-8"))
            if isinstance(existing.get("body"), dict):
                body_clean = existing["body"]
        except (json.JSONDecodeError, OSError):
            pass

    data = {
        "walk": round(max(0.0, min(40.0, float(profile.walk))), 2),
        "run": round(max(0.0, min(40.0, float(profile.run))), 2),
        "sprint": round(max(0.0, min(40.0, float(profile.sprint))), 2),
        "max_sprint_min": round(max(0.5, min(10.0, float(profile.max_sprint_min))), 1),
        "luggage": luggage_val,
        "measured": [m for m in profile.measured if m in ("walk", "run", "sprint")],
        "body": body_clean,
    }
    PROFILE_PATH.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    return {"ok": True, "profile": data}


@app.post("/api/recommend")
def api_recommend(req: ChatRequest):
    if (req.start_lat is None) != (req.start_lon is None):
        raise HTTPException(status_code=400, detail="현재 위치 위도와 경도를 모두 보내야 합니다.")
    return llm_cafe.recommend_cafes(
        user_query=req.query,
        area=req.area,
        radius=req.radius,
        start_lat=req.start_lat,
        start_lon=req.start_lon,
    )


@app.post("/api/walking-route")
def api_walking_route(req: WalkingRouteRequest):
    try:
        speed_ctx = compute_effective_speeds(
            walk_kmh=req.walk_speed,
            weather=req.weather,
            luggage=req.luggage,
        )
        result = get_walking_route(
            start_lat=req.start_lat,
            start_lon=req.start_lon,
            destination_lat=req.destination_lat,
            destination_lon=req.destination_lon,
            walking_speed_kmh=speed_ctx["effective_walk_speed_kmh"],
        )
        return {
            **result,
            "weather": speed_ctx["weather"],
            "weather_label": speed_ctx["weather_label"],
            "luggage": speed_ctx["luggage"],
            "luggage_label": speed_ctx["luggage_label"],
            "effective_walk_speed_kmh": speed_ctx["effective_walk_speed_kmh"],
        }
    except ValueError as err:
        raise HTTPException(status_code=400, detail=str(err))
    except Exception as err:
        raise HTTPException(status_code=502, detail=str(err))


@app.post("/api/bus-route")
def api_bus_route(req: BusRouteRequest):
    try:
        return get_bus_feature(
            start_lat=req.start_lat,
            start_lon=req.start_lon,
            cafe_lat=req.cafe_lat,
            cafe_lon=req.cafe_lon,
            walking_speed_kmh=req.walk_speed,
            run_speed_kmh=req.run_speed,
            sprint_speed_kmh=req.sprint_speed,
            weather=req.weather,
            luggage=req.luggage,
            max_sprint_min=req.max_sprint_min,
        )
    except ValueError as err:
        raise HTTPException(status_code=400, detail=str(err))
    except Exception as err:
        raise HTTPException(status_code=502, detail=str(err))


@app.get("/api/bus-arrival-live")
def api_bus_arrival_live(
    ars_id: str,
    route_cd: Optional[str] = None,
    route_no: Optional[str] = None,
):
    """정류소 ARS 번호와 노선으로 대전 실시간 버스 도착 잔여시간(초)만 경량 조회합니다."""
    norm_ars = normalize_ars_id(ars_id)
    if not norm_ars:
        raise HTTPException(status_code=400, detail="유효한 정류소 ARS 번호가 필요합니다.")

    try:
        items = get_arrival_items(norm_ars)
    except Exception as err:
        raise HTTPException(status_code=502, detail=str(err))

    target_cd = str(route_cd or "").strip()
    target_no = str(route_no or "").strip().split("→")[0].replace("번", "").strip()

    matched_secs = []
    matched_no = None
    for item in items:
        item_cd = str(item.get("route_cd", "")).strip()
        item_no = str(item.get("route_no", "")).strip()
        if target_cd and target_cd != "transfer":
            if item_cd != target_cd:
                continue
        elif target_no:
            if item_no != target_no:
                continue
        if item_no and not matched_no:
            matched_no = item_no
        sec = get_valid_bus_seconds(item)
        if sec is not None:
            matched_secs.append(sec)

    matched_secs.sort()
    return {
        "ok": True,
        "ars_id": norm_ars,
        "route_cd": target_cd or None,
        "route_no": matched_no or target_no or None,
        "bus_sec": matched_secs[0] if matched_secs else None,
        "next_bus_sec": matched_secs[1] if len(matched_secs) > 1 else None,
        "updated_at": datetime.now(KST).isoformat(timespec="seconds"),
    }


@app.post("/api/auto-route")
def api_auto_route(req: BusRouteRequest):
    """자동 모드일 때는 기상청 실황·예보를, 수동 선택 시에는 지정 날씨를 반영해 경로를 비교합니다."""
    try:
        if req.use_live_weather:
            weather_context = get_weather_context(
                req.start_lat, req.start_lon, fallback_weather=req.weather
            )
        else:
            key = req.weather if req.weather in MANUAL_WEATHER_META else "clear"
            weather_context = {
                "weather": key,
                **MANUAL_WEATHER_META[key],
                "temperature_c": None,
                "precipitation_probability_pct": None,
                "source": "manual",
                "note": "수동 선택한 날씨 조건을 적용했습니다.",
            }

        result = get_automatic_route(
            start_lat=req.start_lat,
            start_lon=req.start_lon,
            destination_lat=req.cafe_lat,
            destination_lon=req.cafe_lon,
            walk_speed_kmh=req.walk_speed,
            run_speed_kmh=req.run_speed,
            sprint_speed_kmh=req.sprint_speed,
            weather=weather_context["weather"],
            luggage=req.luggage,
            max_sprint_min=req.max_sprint_min,
        )
        result["weather_context"] = weather_context
        return result
    except ValueError as err:
        raise HTTPException(status_code=400, detail=str(err))
    except Exception as err:
        raise HTTPException(status_code=502, detail=str(err))


def _load_logs() -> list:
    if not LOGS_PATH.exists():
        return []
    try:
        data = json.loads(LOGS_PATH.read_text(encoding="utf-8"))
        if not isinstance(data, list):
            return []
        changed = False
        for item in data:
            if isinstance(item, dict) and not item.get("id"):
                item["id"] = uuid.uuid4().hex[:8]
                changed = True
        if changed:
            _save_logs(data)
        return data
    except (json.JSONDecodeError, OSError):
        return []


def _save_logs(logs: list) -> None:
    LOGS_PATH.write_text(json.dumps(logs[:100], ensure_ascii=False, indent=2), encoding="utf-8")


def _compute_log_summary(logs: list) -> dict:
    if not logs:
        return {"count": 0, "custom_mae": 0.0, "baseline_mae": 0.0, "custom_mse": 0.0, "baseline_mse": 0.0}
    n = len(logs)
    custom_abs = sum(abs(x["predicted_sec"] - x["actual_sec"]) for x in logs)
    base_abs = sum(abs(x["baseline_sec"] - x["actual_sec"]) for x in logs)
    custom_sq = sum((x["predicted_sec"] - x["actual_sec"]) ** 2 for x in logs)
    base_sq = sum((x["baseline_sec"] - x["actual_sec"]) ** 2 for x in logs)
    return {
        "count": n,
        "custom_mae": round(custom_abs / n, 1),
        "baseline_mae": round(base_abs / n, 1),
        "custom_mse": round(custom_sq / n, 1),
        "baseline_mse": round(base_sq / n, 1),
    }


@app.get("/api/logs")
def get_experiment_logs():
    logs = _load_logs()
    return {"logs": logs, "summary": _compute_log_summary(logs)}


@app.post("/api/logs")
def add_experiment_log(req: ExperimentLogRequest):
    logs = _load_logs()
    entry = {
        "id": uuid.uuid4().hex[:8],
        "timestamp": datetime.now(KST).strftime("%m/%d %H:%M"),
        "route_label": req.route_label.strip() or "실측 구간",
        "distance_m": max(1, int(req.distance_m)),
        "crosswalk_count": max(0, int(req.crosswalk_count)),
        "predicted_sec": max(1, int(req.predicted_sec)),
        "baseline_sec": max(1, int(req.baseline_sec)),
        "actual_sec": max(1, int(req.actual_sec)),
        "weather": req.weather,
        "luggage": req.luggage,
    }
    logs.insert(0, entry)
    _save_logs(logs)
    return {"ok": True, "logs": logs[:100], "summary": _compute_log_summary(logs[:100])}


@app.delete("/api/logs/{log_id}")
def delete_experiment_log(log_id: str):
    logs = [item for item in _load_logs() if item.get("id") != log_id]
    _save_logs(logs)
    return {"ok": True, "logs": logs, "summary": _compute_log_summary(logs)}


@app.delete("/api/logs")
def clear_experiment_logs():
    _save_logs([])
    return {"ok": True, "logs": [], "summary": _compute_log_summary([])}


@app.get("/api/logs/export")
def export_experiment_logs_csv():
    """최종 보고서·엑셀 분석용 실측 로그 CSV(UTF-8 BOM)를 다운로드합니다."""
    logs = _load_logs()
    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow([
        "시각", "구간명", "거리(m)", "횡단보도(개)", "날씨", "짐",
        "실측(초)", "문오이예측(초)", "기존지도예측(초)", "문오이오차(초)", "기존오차(초)",
    ])
    for item in logs:
        c_err = abs(item["predicted_sec"] - item["actual_sec"])
        b_err = abs(item["baseline_sec"] - item["actual_sec"])
        writer.writerow([
            item.get("timestamp", ""),
            item.get("route_label", ""),
            item.get("distance_m", 0),
            item.get("crosswalk_count", 0),
            item.get("weather", "clear"),
            item.get("luggage", "none"),
            item.get("actual_sec", 0),
            item.get("predicted_sec", 0),
            item.get("baseline_sec", 0),
            c_err,
            b_err,
        ])
    csv_bytes = ("\ufeff" + buf.getvalue()).encode("utf-8")
    return StreamingResponse(
        io.BytesIO(csv_bytes),
        media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": "attachment; filename=experiment_logs.csv"},
    )


if __name__ == "__main__":
    import uvicorn
    host = os.getenv("HOST", "127.0.0.1")
    port = int(os.getenv("PORT", "8000"))
    uvicorn.run(app, host=host, port=port)