"""자동 이동수단 선택: 걷기·직행 버스·1회 환승 버스를 날씨·짐 보정 예상 총시간으로 비교합니다.

TMAP API 무료 호출량 보호를 위해 1회 환승 후보는 직선 보정거리로 먼저 순위를 매긴 뒤
최상위 1개 후보에 대해서만 TMAP 보행 경로를 조회합니다.
"""
import math
from collections import defaultdict

from bus_feature import compute_effective_speeds, evaluate_coaching, get_bus_feature
from route_data import (
    get_arrival_items,
    get_cached_stops,
    get_tmap_walking_info,
    get_valid_bus_seconds,
    get_walking_route,
    load_route_records,
    nearest_stops,
    normalize_ars_id,
    straight_distance_m,
)

ESTIMATED_BUS_SPEED_KMH = 18.0
STOP_DWELL_SEC = 30
TRANSFER_BUFFER_SEC = 240
FALLBACK_WAIT_SEC = 300


def _walk_info(a_lat, a_lon, b):
    try:
        return get_tmap_walking_info(a_lat, a_lon, b)
    except Exception:
        d = round(straight_distance_m(a_lat, a_lon, b["latitude"], b["longitude"]) * 1.25)
        return {
            "distance_m": d,
            "crosswalk_count": None,
            "route_coordinates": [[float(a_lon), float(a_lat)], [b["longitude"], b["latitude"]]],
            "instructions": [],
        }


def _ride_estimate_sec(stops):
    if len(stops) < 2:
        return 0
    meters = sum(
        straight_distance_m(a["latitude"], a["longitude"], b["latitude"], b["longitude"])
        for a, b in zip(stops, stops[1:])
    ) * 1.2
    moving = meters / (ESTIMATED_BUS_SPEED_KMH / 3.6)
    dwell = max(0, len(stops) - 2) * STOP_DWELL_SEC
    return math.ceil(moving + dwell)


def _get_cached_arrivals(ars_id, arrival_cache):
    if ars_id not in arrival_cache:
        try:
            arrival_cache[ars_id] = get_arrival_items(ars_id)
        except Exception:
            arrival_cache[ars_id] = []
    return arrival_cache[ars_id]


def _valid_arrival_info(stop_id, route_cd, arrival_cache):
    items = _get_cached_arrivals(stop_id, arrival_cache)
    valid = []
    route_no = None
    for item in items:
        if str(item.get("route_cd", "")).strip() != str(route_cd):
            continue
        if item.get("route_no") and not route_no:
            route_no = str(item["route_no"])
        sec = get_valid_bus_seconds(item)
        if sec is not None:
            valid.append(sec)
    valid.sort()
    first_sec = valid[0] if valid else None
    next_sec = valid[1] if len(valid) > 1 else None
    return first_sec, next_sec, route_no


def _direct_option(d):
    if not d.get("route_cd") or not d.get("alighting_stop"):
        return None
    ride_sec = _ride_estimate_sec(d.get("bus_stops") or [])
    wait_sec = d.get("bus_sec")
    wait_estimated = wait_sec is None
    if wait_sec is None:
        wait_sec = FALLBACK_WAIT_SEC
    access_sec = int(d.get("walking_time_sec", 0))
    last_sec = int(d.get("destination_walk_time_sec", 0))
    total = access_sec + wait_sec + ride_sec + last_sec
    d.update({
        "mode": "bus",
        "transfer_count": 0,
        "estimated_bus_ride_sec": ride_sec,
        "estimated_wait_sec": wait_sec,
        "estimated_total_sec": total,
        "wait_time_is_estimated": wait_estimated,
        "bus_time_is_estimated": True,
        "legs": [{
            "route_no": d.get("route_no") or "버스",
            "route_cd": d.get("route_cd"),
            "boarding_stop": d.get("boarding_stop"),
            "alighting_stop": d.get("alighting_stop"),
            "bus_stops": d.get("bus_stops") or [],
            "ride_sec": ride_sec,
        }],
    })
    return d


def _find_best_transfer_candidate(records, starts, ends, eff_walk_kmh, arrival_cache, max_eval=4):
    """공통 ARS 정류소 1회 환승 후보 중 추정 총시간이 가장 짧은 최상위 1건만 선별합니다."""
    routes = defaultdict(list)
    for r in records:
        route_cd = str(r.get("ROUTE_CD", "")).strip()
        ars = normalize_ars_id(r.get("BUS_STOP_ID"))
        try:
            seq = int(r.get("BUSSTOP_SEQ"))
            lat, lon = float(r["GPS_LATI"]), float(r["GPS_LONG"])
        except (KeyError, TypeError, ValueError):
            continue
        if not route_cd or not ars:
            continue
        routes[route_cd].append({
            "ars_id": ars,
            "sequence": seq,
            "name": str(r.get("BUSSTOP_NM", "정류소")).strip() or "정류소",
            "latitude": lat,
            "longitude": lon,
        })
    for items in routes.values():
        items.sort(key=lambda x: x["sequence"])

    route_at_stop = defaultdict(list)
    for route_cd, items in routes.items():
        for index, stop in enumerate(items):
            route_at_stop[stop["ars_id"]].append((route_cd, index))

    start_ids = {s["ars_id"]: s for s in starts}
    end_ids = {s["ars_id"]: s for s in ends}
    prelim = []
    seen = set()
    for start_id, start in start_ids.items():
        for route1, i in route_at_stop.get(start_id, []):
            seq1 = routes[route1]
            for transfer_i in range(i + 1, len(seq1)):
                transfer = seq1[transfer_i]
                if transfer["ars_id"] not in route_at_stop:
                    continue
                for route2, j in route_at_stop[transfer["ars_id"]]:
                    if route1 == route2:
                        continue
                    seq2 = routes[route2]
                    for end_id, end in end_ids.items():
                        for k in range(j + 1, len(seq2)):
                            if seq2[k]["ars_id"] != end_id:
                                continue
                            key = (route1, start_id, transfer["ars_id"], route2, end_id)
                            if key in seen:
                                continue
                            seen.add(key)
                            first_stops = seq1[i:transfer_i + 1]
                            second_stops = seq2[j:k + 1]
                            rough_ride = _ride_estimate_sec(first_stops) + _ride_estimate_sec(second_stops)
                            rough_walk = start.get("straight_distance_m", 99999) + end.get("straight_distance_m", 99999)
                            prelim.append((rough_walk + rough_ride * 0.08, route1, i, transfer_i, route2, j, k, start, end, transfer))
    prelim.sort(key=lambda x: x[0])

    walk_mps = max(float(eff_walk_kmh), 0.5) / 3.6
    evaluated = []
    for _, route1, i, ti, route2, j, k, start, end, transfer in prelim[:max_eval]:
        first_stops = routes[route1][i:ti + 1]
        second_stops = routes[route2][j:k + 1]
        ride1, ride2 = _ride_estimate_sec(first_stops), _ride_estimate_sec(second_stops)

        wait1_raw, next1_sec, route1_no = _valid_arrival_info(start["ars_id"], route1, arrival_cache)
        wait2_raw, _, route2_no = _valid_arrival_info(transfer["ars_id"], route2, arrival_cache)

        wait1_est = wait1_raw is None
        wait1 = FALLBACK_WAIT_SEC if wait1_raw is None else wait1_raw
        wait2_est = wait2_raw is None
        wait2 = max(0, wait2_raw - (wait1 + ride1 + TRANSFER_BUFFER_SEC)) if wait2_raw is not None else FALLBACK_WAIT_SEC

        rough_access_sec = math.ceil((float(start.get("straight_distance_m", 0)) * 1.25) / walk_mps)
        rough_last_sec = math.ceil((float(end.get("straight_distance_m", 0)) * 1.25) / walk_mps)
        rough_total = rough_access_sec + wait1 + ride1 + TRANSFER_BUFFER_SEC + wait2 + ride2 + rough_last_sec

        evaluated.append({
            "rough_total": rough_total,
            "route1": route1,
            "route2": route2,
            "route1_no": route1_no or str(route1),
            "route2_no": route2_no or str(route2),
            "start": start,
            "end": end,
            "transfer": transfer,
            "first_stops": first_stops,
            "second_stops": second_stops,
            "ride1": ride1,
            "ride2": ride2,
            "wait1": wait1,
            "wait1_raw": wait1_raw,
            "next1_sec": next1_sec,
            "wait2": wait2,
            "wait1_est": wait1_est,
            "wait2_est": wait2_est,
        })

    if not evaluated:
        return None
    evaluated.sort(key=lambda item: item["rough_total"])
    return evaluated[0]


def get_automatic_route(
    start_lat,
    start_lon,
    destination_lat,
    destination_lon,
    walk_speed_kmh=None,
    run_speed_kmh=None,
    sprint_speed_kmh=None,
    weather="clear",
    luggage=None,
    max_sprint_min=None,
):
    """걷기, 직행 버스, 1회 환승 후보의 총 예상시간(날씨·짐·안전장치 반영)을 비교해 자동 선택합니다."""
    speed_ctx = compute_effective_speeds(
        walk_kmh=walk_speed_kmh,
        run_kmh=run_speed_kmh,
        sprint_kmh=sprint_speed_kmh,
        weather=weather,
        luggage=luggage,
        max_sprint_min=max_sprint_min,
    )
    eff_walk = speed_ctx["effective_walk_speed_kmh"]

    walk = get_walking_route(start_lat, start_lon, destination_lat, destination_lon, eff_walk)
    walk.update({
        "weather": speed_ctx["weather"],
        "weather_label": speed_ctx["weather_label"],
        "luggage": speed_ctx["luggage"],
        "luggage_label": speed_ctx["luggage_label"],
        "effective_walk_speed_kmh": eff_walk,
    })
    walk_total = int(walk["walking_time_sec"])

    options = []
    try:
        direct_data = get_bus_feature(
            start_lat=start_lat,
            start_lon=start_lon,
            cafe_lat=destination_lat,
            cafe_lon=destination_lon,
            walking_speed_kmh=speed_ctx["walk_speed_kmh"],
            run_speed_kmh=speed_ctx["run_speed_kmh"],
            sprint_speed_kmh=speed_ctx["sprint_speed_kmh"],
            weather=speed_ctx["weather"],
            luggage=speed_ctx["luggage"],
            max_sprint_min=speed_ctx["max_sprint_min"],
        )
        direct = _direct_option(direct_data)
        if direct:
            options.append(direct)
    except Exception:
        pass

    arrival_cache = {}
    best_transfer = None
    try:
        records = load_route_records()
        all_stops = get_cached_stops()
        start_candidates = nearest_stops(all_stops, float(start_lat), float(start_lon), limit=5)
        end_candidates = nearest_stops(all_stops, float(destination_lat), float(destination_lon), limit=5)
        best_transfer = _find_best_transfer_candidate(
            records, start_candidates, end_candidates, eff_walk, arrival_cache, max_eval=4
        )
    except Exception:
        best_transfer = None

    # 최상위 1개 환승 후보에 대해서만 TMAP 경로 조회 (API 호출량 절감)
    if best_transfer is not None:
        start_stop, end_stop = best_transfer["start"], best_transfer["end"]
        access = _walk_info(
            float(start_lat),
            float(start_lon),
            {
                "ars_id": start_stop.get("ars_id"),
                "latitude": start_stop["latitude"],
                "longitude": start_stop["longitude"],
                "name": start_stop["name"],
            },
        )
        final = _walk_info(
            float(end_stop["latitude"]),
            float(end_stop["longitude"]),
            {"latitude": float(destination_lat), "longitude": float(destination_lon), "name": "목적지"},
        )

        coaching = evaluate_coaching(
            distance_m=access["distance_m"],
            bus_sec=best_transfer["wait1_raw"],
            crosswalk_count=access["crosswalk_count"],
            speed_ctx=speed_ctx,
            destination_walk_distance_m=final["distance_m"],
            destination_walk_crosswalk_count=final["crosswalk_count"],
            next_bus_sec=best_transfer["next1_sec"],
            has_bus_route=True,
        )

        access_sec = coaching["walking_time_sec"]
        last_sec = coaching["destination_walk_time_sec"]
        total = (
            access_sec
            + best_transfer["wait1"]
            + best_transfer["ride1"]
            + TRANSFER_BUFFER_SEC
            + best_transfer["wait2"]
            + best_transfer["ride2"]
            + last_sec
        )

        legs = [
            {
                "route_cd": best_transfer["route1"],
                "route_no": best_transfer["route1_no"],
                "boarding_stop": best_transfer["first_stops"][0],
                "alighting_stop": best_transfer["first_stops"][-1],
                "bus_stops": best_transfer["first_stops"],
                "ride_sec": best_transfer["ride1"],
            },
            {
                "route_cd": best_transfer["route2"],
                "route_no": best_transfer["route2_no"],
                "boarding_stop": best_transfer["second_stops"][0],
                "alighting_stop": best_transfer["second_stops"][-1],
                "bus_stops": best_transfer["second_stops"],
                "ride_sec": best_transfer["ride2"],
            },
        ]
        bus_stops = best_transfer["first_stops"] + best_transfer["second_stops"][1:]

        options.append({
            **coaching,
            "mode": "bus",
            "transfer_count": 1,
            "estimated_bus_ride_sec": best_transfer["ride1"] + best_transfer["ride2"],
            "estimated_wait_sec": best_transfer["wait1"] + best_transfer["wait2"],
            "estimated_total_sec": total,
            "wait_time_is_estimated": best_transfer["wait1_est"] or best_transfer["wait2_est"],
            "bus_time_is_estimated": True,
            "route_no": f"{best_transfer['route1_no']} → {best_transfer['route2_no']}",
            "route_cd": "transfer",
            "bus_sec": best_transfer["wait1_raw"],
            "next_bus_sec": best_transfer["next1_sec"],
            "boarding_stop": start_stop,
            "alighting_stop": end_stop,
            "distance_m": access["distance_m"],
            "crosswalk_count": access["crosswalk_count"],
            "route_coordinates": access["route_coordinates"],
            "instructions": access["instructions"],
            "walking_distance_source": "TMAP" if access["instructions"] else "STRAIGHT_FALLBACK",
            "destination": {"latitude": float(destination_lat), "longitude": float(destination_lon)},
            "destination_walk_distance_m": final["distance_m"],
            "destination_walk_crosswalk_count": final["crosswalk_count"],
            "destination_walk_coordinates": final["route_coordinates"],
            "destination_walk_instructions": final["instructions"],
            "bus_stops": bus_stops,
            "legs": legs,
            "transfer_stop": best_transfer["transfer"],
        })

    best_bus = min(options, key=lambda x: x["estimated_total_sec"]) if options else None
    if best_bus and best_bus["estimated_total_sec"] < walk_total:
        chosen_mode, route = "bus", best_bus
        reason = "환승·대기·도보를 포함한 버스 경로의 예상 총시간이 더 짧습니다."
    else:
        chosen_mode, route = "walk", walk
        reason = (
            "도보 경로의 예상 총시간이 같거나 더 짧습니다."
            if best_bus
            else "사용 가능한 버스 경로를 찾지 못해 도보를 선택했습니다."
        )

    return {
        "selected_mode": chosen_mode,
        "route": route,
        "walk_total_sec": walk_total,
        "bus_total_sec": best_bus["estimated_total_sec"] if best_bus else None,
        "decision_reason": reason,
        "comparison": {
            "walk_sec": walk_total,
            "bus_sec": best_bus["estimated_total_sec"] if best_bus else None,
            "bus_transfer_count": best_bus.get("transfer_count", 0) if best_bus else None,
            "bus_time_is_estimated": True,
        },
    }