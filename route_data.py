import json
import math
import os
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone

KST = timezone(timedelta(hours=9))
from functools import lru_cache
from pathlib import Path
from urllib.parse import unquote

import requests
from dotenv import load_dotenv

BASE_DIR = Path(__file__).resolve().parent
load_dotenv(BASE_DIR / ".env")

TMAP_APP_KEY = os.getenv("TMAP_APP_KEY")
BUS_SERVICE_KEY = os.getenv("BUS_SERVICE_KEY")

ROUTE_FILE = BASE_DIR / "route_stops.json"
TMAP_CACHE_FILE = BASE_DIR / "tmap_cache.json"

TMAP_URL = "https://apis.openapi.sk.com/tmap/routes/pedestrian"
BUS_ARRIVAL_URL = "https://apis.data.go.kr/6300000/arrive/getArrInfoByUid"

NEAREST_LIMIT = 5
MAX_ARRIVAL_INFO_AGE_SECONDS = 120
CROSSWALK_TURN_TYPES = {211, 212, 213, 214, 215, 216, 217}


def _load_tmap_cache() -> dict:
    if TMAP_CACHE_FILE.exists():
        try:
            data = json.loads(TMAP_CACHE_FILE.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                return data
        except (json.JSONDecodeError, OSError):
            pass
    return {}


def _save_tmap_cache(cache: dict) -> None:
    try:
        TMAP_CACHE_FILE.write_text(json.dumps(cache, ensure_ascii=False, indent=2), encoding="utf-8")
    except OSError:
        pass


def straight_distance_m(lat1, lon1, lat2, lon2):
    """두 좌표 사이의 직선거리를 미터로 계산합니다."""
    earth_radius_m = 6_371_000
    lat1_rad = math.radians(lat1)
    lat2_rad = math.radians(lat2)
    delta_lat = math.radians(lat2 - lat1)
    delta_lon = math.radians(lon2 - lon1)

    value = (
        math.sin(delta_lat / 2) ** 2
        + math.cos(lat1_rad) * math.cos(lat2_rad) * math.sin(delta_lon / 2) ** 2
    )
    return 2 * earth_radius_m * math.asin(math.sqrt(value))


@lru_cache(maxsize=1)
def load_route_records():
    """저장된 전체 노선·경유 정류소 정보를 메모리에 1회 로드해 재사용합니다."""
    if not ROUTE_FILE.exists():
        raise FileNotFoundError(f"{ROUTE_FILE.name} 파일이 없습니다.")

    with ROUTE_FILE.open("r", encoding="utf-8") as file:
        records = json.load(file)

    if not isinstance(records, list):
        raise ValueError("route_stops.json의 최상위 자료가 목록 형식이 아닙니다.")
    return tuple(records)


def normalize_ars_id(value):
    """정류소 번호를 5자리 문자열로 정리합니다. 7자리 노드 ID(900xxxx)는 제외합니다."""
    digits = "".join(ch for ch in str(value or "") if ch.isdigit())
    if not digits or len(digits) > 5:
        return None
    return digits.zfill(5)


def build_unique_stops(route_records):
    """노선 경유정보에서 ARS 정류소 번호별 고유 정류소 목록을 만듭니다."""
    stops_by_ars = {}
    for record in route_records:
        ars_id = normalize_ars_id(record.get("BUS_STOP_ID"))
        if not ars_id:
            continue
        try:
            latitude = float(record["GPS_LATI"])
            longitude = float(record["GPS_LONG"])
        except (KeyError, TypeError, ValueError):
            continue

        if ars_id not in stops_by_ars:
            stops_by_ars[ars_id] = {
                "ars_id": ars_id,
                "name": str(record.get("BUSSTOP_NM", "")).strip() or "이름 없음",
                "latitude": latitude,
                "longitude": longitude,
            }
    return list(stops_by_ars.values())


@lru_cache(maxsize=1)
def get_cached_stops():
    """고유 정류소 목록을 1회만 생성해 캐싱합니다."""
    return tuple(build_unique_stops(load_route_records()))


def nearest_stops(stops, latitude, longitude, limit=NEAREST_LIMIT):
    """좌표에서 직선거리 기준으로 가까운 정류소 후보를 찾습니다."""
    candidates = [
        {
            **stop,
            "straight_distance_m": straight_distance_m(
                latitude, longitude, stop["latitude"], stop["longitude"]
            ),
        }
        for stop in stops
    ]
    candidates.sort(key=lambda item: item["straight_distance_m"])
    return candidates[:limit]


def find_direct_stop_pairs(route_records, start_candidates, destination_candidates):
    """같은 노선에서 출발 후보 정류소 -> 목적지 후보 정류소 순서로 지나는 조합을 찾습니다."""
    start_ids = {stop["ars_id"]: stop for stop in start_candidates}
    destination_ids = {stop["ars_id"]: stop for stop in destination_candidates}
    routes = {}

    for record in route_records:
        route_cd = str(record.get("ROUTE_CD", "")).strip()
        ars_id = normalize_ars_id(record.get("BUS_STOP_ID"))
        try:
            sequence = int(record.get("BUSSTOP_SEQ"))
        except (TypeError, ValueError):
            continue

        if not route_cd or not ars_id:
            continue

        routes.setdefault(route_cd, []).append({
            "ars_id": ars_id,
            "sequence": sequence,
        })

    pairs = []
    seen = set()

    for route_cd, route_stops in routes.items():
        route_stops.sort(key=lambda item: item["sequence"])
        for start_stop in route_stops:
            if start_stop["ars_id"] not in start_ids:
                continue
            for destination_stop in route_stops:
                if destination_stop["ars_id"] not in destination_ids:
                    continue
                if start_stop["sequence"] >= destination_stop["sequence"]:
                    continue

                key = (route_cd, start_stop["ars_id"], destination_stop["ars_id"])
                if key in seen:
                    continue
                seen.add(key)

                start_candidate = start_ids[start_stop["ars_id"]]
                destination_candidate = destination_ids[destination_stop["ars_id"]]
                pairs.append({
                    "route_cd": route_cd,
                    "start_stop": start_candidate,
                    "destination_stop": destination_candidate,
                    "start_sequence": start_stop["sequence"],
                    "destination_sequence": destination_stop["sequence"],
                    "walking_gap_m": (
                        start_candidate["straight_distance_m"]
                        + destination_candidate["straight_distance_m"]
                    ),
                })

    pairs.sort(key=lambda item: item["walking_gap_m"])
    return pairs


def get_tmap_walking_info(start_lat, start_lon, stop):
    """출발 좌표에서 목적지/정류소까지의 TMAP 도보거리, 횡단보도 수, 경로 좌표, 안내 문구를 조회(캐시 우선)합니다."""
    dest_key = stop.get("ars_id") or f"{round(float(stop['latitude']), 4)},{round(float(stop['longitude']), 4)}"
    cache_key = f"{round(float(start_lat), 4)},{round(float(start_lon), 4)}->{dest_key}"
    cache = _load_tmap_cache()
    if cache_key in cache:
        return cache[cache_key]

    if not TMAP_APP_KEY:
        raise RuntimeError(".env에서 TMAP_APP_KEY를 찾지 못했습니다.")

    response = requests.post(
        TMAP_URL,
        headers={
            "appKey": TMAP_APP_KEY,
            "Content-Type": "application/json",
            "Accept": "application/json",
        },
        params={"version": "1"},
        json={
            "startX": float(start_lon),
            "startY": float(start_lat),
            "endX": float(stop["longitude"]),
            "endY": float(stop["latitude"]),
            "startName": "출발지",
            "endName": stop.get("name", "목적지"),
            "reqCoordType": "WGS84GEO",
            "resCoordType": "WGS84GEO",
            "searchOption": "0",
        },
        timeout=15,
    )

    if response.status_code != 200:
        raise RuntimeError(f"TMAP 요청 실패: HTTP {response.status_code}")

    data = response.json()
    features = data.get("features", [])
    if not features:
        raise RuntimeError("TMAP 응답에 경로 정보가 없습니다.")

    distance = None
    crossing_count = 0
    route_coordinates = []
    instructions = []

    for feature in features:
        properties = feature.get("properties") or {}
        geometry = feature.get("geometry") or {}

        if distance is None and properties.get("totalDistance") is not None:
            try:
                distance = int(float(properties["totalDistance"]))
            except (TypeError, ValueError):
                pass

        geom_type = geometry.get("type")
        coords = geometry.get("coordinates") or []
        if geom_type == "LineString":
            route_coordinates.extend(coords)
        elif geom_type == "MultiLineString":
            for line in coords:
                route_coordinates.extend(line)

        desc = properties.get("description")
        if desc and (not instructions or instructions[-1] != desc):
            instructions.append(desc)

        try:
            turn_type = int(properties.get("turnType"))
        except (TypeError, ValueError):
            turn_type = None

        if geom_type == "Point" and turn_type in CROSSWALK_TURN_TYPES:
            crossing_count += 1

    if distance is None:
        raise RuntimeError("TMAP 응답에서 totalDistance를 찾지 못했습니다.")

    result = {
        "distance_m": distance,
        "crosswalk_count": crossing_count,
        "route_coordinates": route_coordinates,
        "instructions": instructions,
    }
    cache[cache_key] = result
    _save_tmap_cache(cache)
    return result


def get_arrival_items(ars_id):
    """정류소 ARS 번호로 대전 실시간 버스 도착정보를 요청합니다."""
    if not BUS_SERVICE_KEY:
        raise RuntimeError(".env에서 BUS_SERVICE_KEY를 찾지 못했습니다.")

    response = requests.get(
        BUS_ARRIVAL_URL,
        params={
            "serviceKey": unquote(BUS_SERVICE_KEY),
            "arsId": ars_id,
        },
        timeout=15,
    )

    if response.status_code != 200:
        raise RuntimeError(f"버스 도착정보 요청 실패: HTTP {response.status_code}")

    root = ET.fromstring(response.content)

    def local_name(tag):
        return tag.split("}")[-1]

    def text(item, field):
        for element in item.iter():
            if local_name(element.tag) == field:
                return (element.text or "").strip()
        return ""

    header_code = text(root, "headerCd")
    if header_code and header_code != "0":
        raise RuntimeError(f"버스 API 오류: {header_code} {text(root, 'headerMsg')}")

    items = [item for item in root.iter() if local_name(item.tag) == "itemList"]
    return [
        {
            "route_cd": text(item, "ROUTE_CD"),
            "route_no": text(item, "ROUTE_NO"),
            "minutes": text(item, "EXTIME_MIN"),
            "seconds": text(item, "EXTIME_SEC"),
            "offered_at": text(item, "INFO_OFFER_TM"),
        }
        for item in items
    ]

def get_valid_bus_seconds(arrival):
    """최근 120초 이내 갱신된 유효 도착 잔여시간(초)을 반환합니다."""
    try:
        seconds = int(arrival["seconds"])
        minutes = int(arrival["minutes"])
        offered_at = datetime.strptime(arrival["offered_at"], "%Y-%m-%d %H:%M:%S").replace(tzinfo=KST)
    except (TypeError, ValueError, KeyError):
        return None

    age_seconds = abs((datetime.now(KST) - offered_at).total_seconds())
    if age_seconds > MAX_ARRIVAL_INFO_AGE_SECONDS:
        return None
    if seconds < 0 or minutes != math.ceil(seconds / 60):
        return None
    return seconds

def get_route_stop_segment(route_records, route_cd, start_sequence, destination_sequence):
    """선택 노선에서 탑승 정류장부터 하차 정류장까지의 정류소 좌표를 순서대로 반환합니다."""
    items = []
    for record in route_records:
        if str(record.get("ROUTE_CD", "")).strip() != str(route_cd):
            continue
        try:
            sequence = int(record.get("BUSSTOP_SEQ"))
            latitude = float(record["GPS_LATI"])
            longitude = float(record["GPS_LONG"])
        except (KeyError, TypeError, ValueError):
            continue
        if start_sequence <= sequence <= destination_sequence:
            items.append({
                "sequence": sequence,
                "ars_id": normalize_ars_id(record.get("BUS_STOP_ID")),
                "name": str(record.get("BUSSTOP_NM", "정류소")).strip() or "정류소",
                "latitude": latitude,
                "longitude": longitude,
            })
    items.sort(key=lambda item: item["sequence"])
    return items


def get_walking_route(start_lat, start_lon, destination_lat, destination_lon, walking_speed_kmh):
    """출발지에서 선택한 목적지까지 TMAP 도보 경로를 반환합니다(실패 시 직선거리×1.25 Fallback)."""
    try:
        values = [
            float(start_lat),
            float(start_lon),
            float(destination_lat),
            float(destination_lon),
            float(walking_speed_kmh),
        ]
    except (TypeError, ValueError):
        raise ValueError("좌표와 걷기 속도는 숫자여야 합니다.")
    if not all(math.isfinite(value) for value in values) or values[4] <= 0:
        raise ValueError("좌표 또는 걷기 속도가 유효하지 않습니다.")

    destination = {
        "name": "목적지",
        "latitude": values[2],
        "longitude": values[3],
    }
    try:
        info = get_tmap_walking_info(values[0], values[1], destination)
        walking_source = "TMAP"
    except Exception:
        fallback_dist = round(straight_distance_m(values[0], values[1], values[2], values[3]) * 1.25)
        info = {
            "distance_m": fallback_dist,
            "crosswalk_count": None,
            "route_coordinates": [[values[1], values[0]], [values[3], values[2]]],
            "instructions": [],
        }
        walking_source = "STRAIGHT_FALLBACK"

    crosswalks = int(info["crosswalk_count"] or 0)
    signal_wait_sec = crosswalks * 15
    pure_walk_sec = math.ceil(info["distance_m"] / (values[4] / 3.6))
    total_walk_sec = pure_walk_sec + signal_wait_sec

    return {
        "mode": "walk",
        "distance_m": int(info["distance_m"]),
        "crosswalk_count": info["crosswalk_count"],
        "signal_buffer_sec": signal_wait_sec,
        "route_coordinates": info["route_coordinates"],
        "instructions": info["instructions"],
        "walking_time_sec": total_walk_sec,
        "walking_time_min": math.ceil(total_walk_sec / 60),
        "walking_distance_source": walking_source,
        "destination": {"latitude": values[2], "longitude": values[3]},
    }


def get_route_data(start_lat, start_lon, cafe_lat, cafe_lon, run_speed_kmh=8.0):
    """출발지~카페 직행 버스, 탑승/하차 도보 경로, 경유 정류소 및 다음 배차 정보를 반환합니다."""
    coordinates = (start_lat, start_lon, cafe_lat, cafe_lon)
    if not all(math.isfinite(float(value)) for value in coordinates):
        raise ValueError("좌표는 유효한 숫자여야 합니다.")

    route_records = load_route_records()
    stops = get_cached_stops()
    if not stops:
        raise RuntimeError("route_stops.json에서 좌표가 있는 정류소를 찾지 못했습니다.")

    start_candidates = nearest_stops(stops, start_lat, start_lon)
    destination_candidates = nearest_stops(stops, cafe_lat, cafe_lon)
    direct_pairs = find_direct_stop_pairs(route_records, start_candidates, destination_candidates)

    destination = {
        "name": "목적지",
        "latitude": float(cafe_lat),
        "longitude": float(cafe_lon),
    }

    # 직행 버스 노선이 없는 경우: 엉뚱한 하차 정류장을 연결하지 않고 명확히 반환
    if not direct_pairs:
        nearest_start = start_candidates[0]
        return {
            "distance_m": round(nearest_start["straight_distance_m"] * 1.25),
            "crosswalk_count": None,
            "bus_sec": None,
            "next_bus_sec": None,
            "route_no": None,
            "route_cd": None,
            "bus_info_updated_at": None,
            "boarding_stop": nearest_start,
            "alighting_stop": None,
            "route_coordinates": [],
            "instructions": [],
            "walking_distance_source": "NO_DIRECT_ROUTE",
            "destination": destination,
            "destination_walk_distance_m": 0,
            "destination_walk_crosswalk_count": None,
            "destination_walk_coordinates": [],
            "destination_walk_instructions": [],
            "bus_stops": [],
        }

    boarding_stops = []
    seen_ids = set()
    for pair in direct_pairs:
        stop = pair["start_stop"]
        if stop["ars_id"] not in seen_ids:
            boarding_stops.append(stop)
            seen_ids.add(stop["ars_id"])

    arrival_cache = {}
    for stop in boarding_stops:
        try:
            arrival_cache[stop["ars_id"]] = get_arrival_items(stop["ars_id"])
        except Exception:
            arrival_cache[stop["ars_id"]] = []

    run_speed_mps = max(float(run_speed_kmh), 1.0) / 3.6
    usable_options = []

    for pair in direct_pairs:
        start_stop = pair["start_stop"]
        route_cd = pair["route_cd"]
        est_run_sec = (start_stop["straight_distance_m"] * 1.25) / run_speed_mps

        for arrival in arrival_cache.get(start_stop["ars_id"], []):
            if arrival["route_cd"] != route_cd:
                continue
            bus_sec = get_valid_bus_seconds(arrival)
            if bus_sec is None:
                continue

            usable_options.append({
                "bus_sec": bus_sec,
                "catchable_priority": 0 if bus_sec >= est_run_sec else 1,
                "start_stop": start_stop,
                "destination_stop": pair["destination_stop"],
                "route_cd": route_cd,
                "route_no": arrival.get("route_no") or "",
                "offered_at": arrival.get("offered_at") or "",
            })

    selected_next_bus_sec = None
    if usable_options:
        usable_options.sort(
            key=lambda item: (
                item["catchable_priority"],
                item["bus_sec"],
                item["start_stop"]["straight_distance_m"],
            )
        )
        best = usable_options[0]
        selected_stop = best["start_stop"]
        alighting_stop = best["destination_stop"]
        selected_bus_sec = best["bus_sec"]
        selected_route_no = best["route_no"]
        selected_updated_at = best["offered_at"]
        selected_route_cd = best["route_cd"]

        later_same_route = sorted(
            sec
            for arrival in arrival_cache.get(selected_stop["ars_id"], [])
            if arrival["route_cd"] == selected_route_cd
            for sec in [get_valid_bus_seconds(arrival)]
            if sec is not None and sec > selected_bus_sec
        )
        if later_same_route:
            selected_next_bus_sec = later_same_route[0]
    else:
        selected_stop = direct_pairs[0]["start_stop"]
        alighting_stop = direct_pairs[0]["destination_stop"]
        selected_bus_sec = None
        selected_route_no = None
        selected_updated_at = None
        selected_route_cd = direct_pairs[0]["route_cd"]

    try:
        tmap_info = get_tmap_walking_info(start_lat, start_lon, selected_stop)
        distance_m = tmap_info["distance_m"]
        crosswalk_count = tmap_info["crosswalk_count"]
        route_coordinates = tmap_info["route_coordinates"]
        instructions = tmap_info["instructions"]
        walking_source = "TMAP"
    except Exception:
        distance_m = round(selected_stop["straight_distance_m"] * 1.25)
        crosswalk_count = None
        route_coordinates = [
            [float(start_lon), float(start_lat)],
            [float(selected_stop["longitude"]), float(selected_stop["latitude"])],
        ]
        instructions = []
        walking_source = "STRAIGHT_FALLBACK"

    try:
        last_walk_info = get_tmap_walking_info(
            alighting_stop["latitude"],
            alighting_stop["longitude"],
            destination,
        )
    except Exception:
        last_distance = round(
            straight_distance_m(
                alighting_stop["latitude"], alighting_stop["longitude"], cafe_lat, cafe_lon
            ) * 1.25
        )
        last_walk_info = {
            "distance_m": last_distance,
            "crosswalk_count": None,
            "route_coordinates": [
                [alighting_stop["longitude"], alighting_stop["latitude"]],
                [float(cafe_lon), float(cafe_lat)],
            ],
            "instructions": [],
        }

    chosen_pair = next(
        (
            pair for pair in direct_pairs
            if pair["route_cd"] == selected_route_cd
            and pair["start_stop"]["ars_id"] == selected_stop["ars_id"]
            and pair["destination_stop"]["ars_id"] == alighting_stop["ars_id"]
        ),
        direct_pairs[0],
    )
    bus_stops = get_route_stop_segment(
        route_records,
        selected_route_cd,
        chosen_pair["start_sequence"],
        chosen_pair["destination_sequence"],
    )

    return {
        "distance_m": int(distance_m),
        "crosswalk_count": crosswalk_count,
        "bus_sec": selected_bus_sec,
        "next_bus_sec": selected_next_bus_sec,
        "route_no": selected_route_no,
        "route_cd": selected_route_cd,
        "bus_info_updated_at": selected_updated_at,
        "boarding_stop": selected_stop,
        "alighting_stop": alighting_stop,
        "route_coordinates": route_coordinates,
        "instructions": instructions,
        "walking_distance_source": walking_source,
        "destination": destination,
        "destination_walk_distance_m": last_walk_info["distance_m"],
        "destination_walk_crosswalk_count": last_walk_info["crosswalk_count"],
        "destination_walk_coordinates": last_walk_info["route_coordinates"],
        "destination_walk_instructions": last_walk_info["instructions"],
        "bus_stops": bus_stops,
    }
