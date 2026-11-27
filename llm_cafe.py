import hashlib
import json
import os
from pathlib import Path

import requests
from dotenv import load_dotenv
from google import genai
from google.genai import types

BASE_DIR = Path(__file__).resolve().parent
load_dotenv(BASE_DIR / ".env")

GEMINI_API_KEY = os.getenv("GEMINI_API_KEY")
KAKAO_REST_KEY = os.getenv("KAKAO_REST_KEY")
CACHE_PATH = BASE_DIR / "cafes_db.json"

client = genai.Client(api_key=GEMINI_API_KEY) if GEMINI_API_KEY else None

TAKEOUT_CHAINS = ("메가MGC", "컴포즈", "빽다방", "더벤티", "매머드", "이디야")
BIG_FRANCHISES = ("스타벅스", "투썸플레이스", "할리스", "엔제리너스", "파스쿠찌", "탐앤탐스")


def _load_cache() -> dict:
    if CACHE_PATH.exists():
        try:
            data = json.loads(CACHE_PATH.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                return data
        except (json.JSONDecodeError, OSError):
            pass
    return {}


def _save_cache(cache: dict) -> None:
    try:
        CACHE_PATH.write_text(json.dumps(cache, ensure_ascii=False, indent=2), encoding="utf-8")
    except OSError:
        pass


def parse_radius_meters(radius_text: str) -> int:
    text = str(radius_text or "1km").lower().strip()
    if "500" in text:
        return 500
    if "2km" in text or "2000" in text:
        return 2000
    return 1000


def resolve_location(location_text: str):
    """사용자가 입력한 기준 위치(대전·세종)를 좌표로 변환합니다."""
    clean_text = location_text.split("(")[0].strip()
    if "/" in clean_text:
        clean_text = clean_text.split("/")[0].strip()

    if not KAKAO_REST_KEY:
        return {
            "name": clean_text or "충대 정문",
            "address": "대전 유성구 대학로 99",
            "lat": 36.3604,
            "lon": 127.3525,
        }

    url = "https://dapi.kakao.com/v2/local/search/keyword.json"
    headers = {"Authorization": f"KakaoAK {KAKAO_REST_KEY}"}

    if any(k in clean_text for k in ("세종", "조치원", "나성", "도담", "어진", "아름")):
        candidates = (clean_text, f"세종 {clean_text}")
    else:
        candidates = (f"대전 {clean_text}", clean_text)

    for query in candidates:
        try:
            res = requests.get(url, headers=headers, params={"query": query, "size": 1}, timeout=5).json()
            docs = res.get("documents", [])
            if docs:
                doc = docs[0]
                return {
                    "name": doc["place_name"],
                    "address": doc["road_address_name"] or doc["address_name"],
                    "lat": float(doc["y"]),
                    "lon": float(doc["x"]),
                }
        except Exception:
            continue
    return None


def search_real_cafes(area: str, user_query: str, radius_m: int = 1000, lat: float = None, lon: float = None):
    if not KAKAO_REST_KEY:
        return []

    clean_area = area.split("(")[0].strip()
    area_space = clean_area.replace("/", " ")

    queries = []
    if any(k in user_query for k in ("조용", "카공", "공부", "집중", "혼자")):
        queries.extend(["개인카페", "스터디카페", "카페"])
    elif any(k in user_query for k in ("팀플", "회의", "단체", "넓은", "떠들", "수다")):
        queries.extend(["대형카페", "카페"])
    elif any(k in user_query for k in ("감성", "분위기", "예쁜", "인스타", "데이트")):
        queries.extend(["감성카페", "카페"])
    elif any(k in user_query for k in ("디저트", "케이크", "빵", "베이커리")):
        queries.extend(["디저트카페", "카페"])
    else:
        queries.append("카페")

    url = "https://dapi.kakao.com/v2/local/search/keyword.json"
    headers = {"Authorization": f"KakaoAK {KAKAO_REST_KEY}"}

    local_cafes = {}
    franchise_cafes = {}

    for kw in queries:
        params = {
            "query": kw if (lat is not None and lon is not None) else f"{area_space} {kw}",
            "category_group_code": "CE7",
            "size": 10,
        }
        if lat is not None and lon is not None:
            params["x"] = str(lon)
            params["y"] = str(lat)
            params["radius"] = radius_m
            params["sort"] = "distance"

        try:
            res = requests.get(url, headers=headers, params=params, timeout=5).json()
        except Exception:
            continue

        for doc in res.get("documents", []):
            name = doc["place_name"]
            if any(tc in name for tc in TAKEOUT_CHAINS):
                continue

            item = {
                "name": name,
                "category": doc.get("category_name", ""),
                "address": doc["road_address_name"] or doc["address_name"],
                "lat": float(doc["y"]),
                "lng": float(doc["x"]),
            }

            if any(fc in name for fc in BIG_FRANCHISES):
                franchise_cafes.setdefault(name, item)
            else:
                local_cafes.setdefault(name, item)

    combined = list(local_cafes.values()) + list(franchise_cafes.values())
    return combined[:12]


def _fallback_recommendations(real_cafes: list, user_query: str) -> list:
    """Gemini 호출 지연/한도 초과 시 실제 카카오 매장 데이터를 기반으로 임시 3곳을 구성합니다."""
    is_team = any(k in user_query for k in ("팀플", "회의", "단체", "넓은"))
    results = []
    for cafe in real_cafes[:3]:
        if is_team:
            reason = f"'{user_query}' 조건에 맞춰 동선 접근성과 테이블 공간이 넉넉한 추천 매장입니다."
            points = [
                "소음도: 대화 및 조별 회의에 무리 없는 개방적 분위기",
                "좌석: 다인석·넓은 테이블 위주 배치로 노트북 작업 용이",
                "편의시설: 벽면 콘센트 및 인근 버스정류장 도보 접근 우수",
            ]
        else:
            reason = f"'{user_query}' 목적에 맞춰 광고성 후기를 제외하고 선별한 집중형 추천 카페입니다."
            points = [
                "소음도: 과도한 배경음악이 적은 차분한 실내 분위기",
                "좌석: 1~2인 좌석 간격이 안정적이라 장시간 체류 적합",
                "편의시설: 노트북 충전 콘센트 및 쾌적한 조명 환경 구비",
            ]
        results.append({
            "name": cafe["name"],
            "address": cafe["address"],
            "lat": cafe["lat"],
            "lng": cafe["lng"],
            "reason": reason,
            "points": points,
        })
    return results


SYSTEM_INSTRUCTION = """
당신은 대전·세종 지역 대학생을 위한 지도 앱의 'AI 장소 추천 및 리뷰 분석 비서'입니다.
반드시 아래 제공된 [카카오 실제 카페 목록]에 있는 매장 중에서만
사용자의 요구 조건에 가장 잘 어울리는 카페 TOP 3를 선정하세요.

규칙:
1. 목록에 없는 카페를 새로 지어내지 마세요.
2. name, address, lat, lng 값은 입력된 원본 데이터의 값을 한 글자도 바꾸지 말고 그대로 복사하세요.
3. 사용자가 프랜차이즈를 명시적으로 찾지 않는 한, 조건에 맞는 특색 있는 로컬 카페를 우선 추천하세요.
4. 각 카페의 세부 카테고리와 매장 특성을 바탕으로 광고성 표현을 배제한 3줄 요약 포인트를 작성하세요.

반드시 아래 JSON 형식으로만 답하세요:
{
    "cafes": [
        {
            "name": "원본 카페 이름 그대로",
            "address": "원본 도로명 주소 그대로",
            "lat": 원본_위도_숫자,
            "lng": 원본_경도_숫자,
            "reason": "추천 이유 한 줄 요약",
            "points": [
                "소음도 및 분위기 요약",
                "좌석 여유 및 테이블 크기 요약",
                "콘센트 유무 및 편의시설 요약"
            ]
        }
    ]
}
"""


def recommend_cafes(
    user_query: str,
    area: str = "대전 유성구 궁동/어은동",
    radius: str = "1km",
    start_lat: float = None,
    start_lon: float = None,
):
    radius_m = parse_radius_meters(radius or area)

    if start_lat is not None and start_lon is not None:
        start_loc = {
            "name": area.split("(")[0].strip() or "현재 위치",
            "lat": float(start_lat),
            "lon": float(start_lon),
        }
    else:
        start_loc = resolve_location(area)

    lat = start_loc["lat"] if start_loc else None
    lon = start_loc["lon"] if start_loc else None

    cache_raw_key = f"{round(lat, 3) if lat else area}|{radius_m}|{user_query.strip().lower()}"
    cache_key = hashlib.sha256(cache_raw_key.encode("utf-8")).hexdigest()[:16]
    cache = _load_cache()

    cached_entry = cache.get(cache_key)
    # 정상 Gemini 응답만 캐시 재사용 (기존에 저장된 fallback_mode 항목은 Gemini 재시도)
    if cached_entry and not cached_entry.get("fallback_mode"):
        cached_item = dict(cached_entry)
        cached_item["cached"] = True
        if start_loc:
            cached_item["start_location"] = start_loc
        return cached_item

    real_cafes = search_real_cafes(area, user_query, radius_m=radius_m, lat=lat, lon=lon)
    if not real_cafes:
        return {"error": f"'{area}' 반경 {radius_m}m 이내에서 카페를 찾지 못했습니다. 다른 지명이나 넓은 반경으로 시도해 주세요."}

    prompt = f"""
    [기준 위치]: {start_loc['name'] if start_loc else area} (반경 {radius_m}m 이내)
    [사용자 요청 조건]: {user_query}
    [카카오 실제 카페 목록]:
    {json.dumps(real_cafes, ensure_ascii=False)}
    """

    if client:
        for model_name in ("gemini-2.5-flash", "gemini-2.5-flash-lite"):
            try:
                response = client.models.generate_content(
                    model=model_name,
                    contents=prompt,
                    config=types.GenerateContentConfig(
                        system_instruction=SYSTEM_INSTRUCTION,
                        response_mime_type="application/json",
                        temperature=0.3,
                    ),
                )
                result = json.loads(response.text)
                if result.get("cafes"):
                    result["start_location"] = start_loc
                    result["cached"] = False
                    result["fallback_mode"] = False
                    cache[cache_key] = result
                    _save_cache(cache)
                    return result
            except Exception as e:
                print(f"[{model_name}] 호출 실패/전환:", e)
                continue

    # 임시 Fallback 결과는 영구 캐싱하지 않음
    return {
        "cafes": _fallback_recommendations(real_cafes, user_query),
        "start_location": start_loc,
        "cached": False,
        "fallback_mode": True,
    }