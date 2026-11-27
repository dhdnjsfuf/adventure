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

# 일일 한도가 넉넉한 Lite 모델 우선 시도 후 최신 Flash 모델로 자동 전환
MODEL_CANDIDATES = (
    "gemini-3.1-flash-lite",
    "gemini-3.5-flash-lite",
    "gemini-flash-latest",
    "gemini-3.8-flash",
)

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


def _detect_search_plan(user_query: str):
    """사용자 질문 의도에 맞춰 카카오 검색 키워드와 카테고리 코드를 결정합니다."""
    q = str(user_query or "")

    # 1. 놀거리 / 액티비티
    if any(k in q for k in ("놀거리", "놀만한", "신나", "재밌", "보드게임", "방탈출", "볼링", "노래방", "오락실", "PC방", "피시방", "당구")):
        return (["보드게임카페", "방탈출", "볼링장", "코인노래방", "오락실"], None, "play")

    # 2. 술집 / 저녁 모임
    if any(k in q for k in ("술집", "호프", "이자카야", "포차", "맥주", "와인바", "칵테일", "펍")):
        return (["술집", "이자카야", "펍"], "FD6", "bar")

    # 3. 식당 / 맛집
    if any(k in q for k in ("맛집", "식당", "밥집", "점심", "저녁", "식사", "고기", "파스타", "라멘", "분식", "국밥")):
        return (["맛집", "식당"], "FD6", "food")

    # 4. 기본: 카페 (세부 의도 분기)
    if any(k in q for k in ("조용", "카공", "공부", "집중", "혼자")):
        return (["개인카페", "스터디카페", "카페"], "CE7", "cafe")
    if any(k in q for k in ("팀플", "회의", "단체", "넓은", "떠들", "수다")):
        return (["대형카페", "카페"], "CE7", "cafe")
    if any(k in q for k in ("감성", "분위기", "예쁜", "인스타", "데이트")):
        return (["감성카페", "카페"], "CE7", "cafe")
    if any(k in q for k in ("디저트", "케이크", "빵", "베이커리")):
        return (["디저트카페", "카페"], "CE7", "cafe")

    return (["카페"], "CE7", "cafe")


def search_real_cafes(area: str, user_query: str, radius_m: int = 1000, lat: float = None, lon: float = None):
    if not KAKAO_REST_KEY:
        return []

    clean_area = area.split("(")[0].strip()
    area_space = clean_area.replace("/", " ")
    queries, category_code, intent = _detect_search_plan(user_query)

    url = "https://dapi.kakao.com/v2/local/search/keyword.json"
    headers = {"Authorization": f"KakaoAK {KAKAO_REST_KEY}"}

    local_places = {}
    franchise_places = {}

    for kw in queries:
        params = {
            "query": kw if (lat is not None and lon is not None) else f"{area_space} {kw}",
            "size": 10,
        }
        if category_code:
            params["category_group_code"] = category_code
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
            if intent == "cafe" and any(tc in name for tc in TAKEOUT_CHAINS):
                continue

            item = {
                "name": name,
                "category": doc.get("category_name", ""),
                "address": doc["road_address_name"] or doc["address_name"],
                "lat": float(doc["y"]),
                "lng": float(doc["x"]),
            }

            if intent == "cafe" and any(fc in name for fc in BIG_FRANCHISES):
                franchise_places.setdefault(name, item)
            else:
                local_places.setdefault(name, item)

    combined = list(local_places.values()) + list(franchise_places.values())
    return combined[:12]


def _fallback_recommendations(real_places: list, user_query: str) -> list:
    """Gemini 호출 실패 시 실제 카카오 매장 카테고리를 반영한 임시 3곳을 구성합니다."""
    results = []
    for place in real_places[:3]:
        cat = place.get("category") or "지역 추천 매장"
        short_cat = cat.split(">")[-1].strip() if ">" in cat else cat
        results.append({
            "name": place["name"],
            "address": place["address"],
            "lat": place["lat"],
            "lng": place["lng"],
            "reason": f"'{user_query}' 조건으로 반경 내에서 찾은 실제 {short_cat} 매장입니다. (AI 요약 일시 지연)",
            "points": [
                f"업종 분류: {cat}",
                f"위치: {place['address']}",
                "현재 AI 상세 분석 응답이 지연되어 기본 매장 정보를 표시했습니다.",
            ],
        })
    return results


def _parse_json_response(raw_text: str) -> dict:
    text = (raw_text or "").strip()
    if text.startswith("```"):
        lines = text.splitlines()
        if lines and lines[0].startswith("```"):
            lines = lines[1:]
        if lines and lines[-1].strip() == "```":
            lines = lines[:-1]
        text = "\n".join(lines).strip()
    return json.loads(text)


SYSTEM_INSTRUCTION = """
당신은 대전·세종 지역 대학생을 위한 지도 앱의 'AI 장소 추천 및 리뷰 분석 비서'입니다.
반드시 아래 제공된 [카카오 실제 매장 목록]에 있는 곳 중에서만
사용자의 요구 조건에 가장 잘 어울리는 장소 TOP 3를 선정하세요.

규칙:
1. 목록에 없는 매장을 새로 지어내지 마세요.
2. name, address, lat, lng 값은 입력된 원본 데이터의 값을 한 글자도 바꾸지 말고 그대로 복사하세요.
3. 사용자가 프랜차이즈를 명시적으로 찾지 않는 한, 조건에 맞는 특색 있는 매장을 우선 추천하세요.
4. 각 매장의 이름, 세부 카테고리, 위치 특성과 사용자의 요청 조건을 직접 연결해 매장마다 서로 다른 구체적인 추천 이유와 3줄 요약을 작성하세요. (모든 매장에 똑같은 문장을 복사하지 마세요.)
   - 카페 요청일 때: 분위기·소음도, 좌석·테이블 특성, 작업·대화 편의성 중심
   - 놀거리/식당/술집 요청일 때: 즐길 거리·메뉴 성격, 모임·활동 분위기, 위치·접근성 중심

반드시 아래 JSON 형식으로만 답하세요:
{
    "cafes": [
        {
            "name": "원본 매장 이름 그대로",
            "address": "원본 도로명 주소 그대로",
            "lat": 원본_위도_숫자,
            "lng": 원본_경도_숫자,
            "reason": "사용자 요청과 이 매장이 잘 맞는 구체적인 이유 한 줄",
            "points": [
                "핵심 포인트 1",
                "핵심 포인트 2",
                "핵심 포인트 3"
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

    cache_raw_key = f"v2|{round(lat, 3) if lat else area}|{radius_m}|{user_query.strip().lower()}"
    cache_key = hashlib.sha256(cache_raw_key.encode("utf-8")).hexdigest()[:16]
    cache = _load_cache()

    cached_entry = cache.get(cache_key)
    if cached_entry and not cached_entry.get("fallback_mode"):
        cached_item = dict(cached_entry)
        cached_item["cached"] = True
        if start_loc:
            cached_item["start_location"] = start_loc
        return cached_item

    real_places = search_real_cafes(area, user_query, radius_m=radius_m, lat=lat, lon=lon)
    if not real_places:
        return {"error": f"'{area}' 반경 {radius_m}m 이내에서 조건에 맞는 장소를 찾지 못했습니다. 다른 지명이나 넓은 반경으로 시도해 주세요."}

    prompt = f"""
    [기준 위치]: {start_loc['name'] if start_loc else area} (반경 {radius_m}m 이내)
    [사용자 요청 조건]: {user_query}
    [카카오 실제 매장 목록]:
    {json.dumps(real_places, ensure_ascii=False)}
    """

    if client:
        for model_name in MODEL_CANDIDATES:
            try:
                response = client.models.generate_content(
                    model=model_name,
                    contents=prompt,
                    config=types.GenerateContentConfig(
                        system_instruction=SYSTEM_INSTRUCTION,
                        response_mime_type="application/json",
                        temperature=0.4,
                    ),
                )
                result = _parse_json_response(response.text)
                if result.get("cafes"):
                    result["start_location"] = start_loc
                    result["cached"] = False
                    result["fallback_mode"] = False
                    result["model_used"] = model_name
                    cache[cache_key] = result
                    _save_cache(cache)
                    print(f"[Gemini 성공] model={model_name}")
                    return result
            except Exception as e:
                print(f"[{model_name}] 호출 실패/전환:", e)
                continue

    return {
        "cafes": _fallback_recommendations(real_places, user_query),
        "start_location": start_loc,
        "cached": False,
        "fallback_mode": True,
    }
