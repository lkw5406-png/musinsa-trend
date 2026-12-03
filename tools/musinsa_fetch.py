"""무신사 의류 랭킹 수집 Tool.

무신사 웹사이트가 랭킹 화면을 그릴 때 쓰는 공개 데이터 주소(api.musinsa.com)에서
남성·여성 전체 랭킹(일간·주간·월간 중 하나)을 1위부터 내려가며, 의류만 골라 성별마다 300개를 모아 CSV로 저장한다.
저장 위치: 일간 data/history/, 주간 data/history_weekly/, 월간 data/history_monthly/ (common.history_path)
무신사가 알려주는 랭킹 갱신 시각은 data/ranking_updates.json에 기록 (갱신 시각·집계 구간 확인용).

- 전체 랭킹에는 상품의 카테고리 표시가 없어(모두 '000') 상품 상세정보로 의류인지 판별한다.
  한 번 본 상품은 data/product_details.json에 남아 다시 요청하지 않는다.
- 2026-11-30부터 상세정보 요청 중단(무신사가 상세 API·상품 페이지를 403으로 막음, product_details.DETAIL_REQUESTS_ENABLED).
  처음 보는 상품은 같은 랭킹 주소의 카테고리별 랭킹(상의 001·아우터 002·바지 003·원피스/스커트 100)에
  나오면 그 카테고리 의류로, 어디에도 없으면 의류 아님으로 본다 (랭킹 주소만 씀, 사장님 결정).
- 봇 위장 없음: 정직한 User-Agent, 요청 사이 고정 간격.
- 무신사가 차단(403/429)하면 재시도하지 않고 BlockedError로 멈춘다.

사용법: python tools/musinsa_fetch.py [--date YYYY-MM-DD] [--period daily|weekly|monthly]
"""
import argparse
import csv
import json
import sys
import time
import urllib.parse
from datetime import datetime

import product_details
from common import KST, PERIODS, UPDATES_PATH, get_json, history_path, today_kst

BASE_URL = "https://api.musinsa.com/api2/hm/web/v5/pans/ranking/sections/{section}"
REQUEST_INTERVAL_SEC = 4
CLOTHING_TARGET = 300  # 성별마다 의류 300개 (2026-09-25 사장님 결정: 전체 랭킹에서 의류만 300개 채우기)
MAX_PAGES = 12         # 1페이지 ≈ 100위. 의류 300개가 안 차도 1,200위 근처에서 멈추는 안전장치
MIN_CLOTHING = 200     # 이보다 적게 모이면 구조 변경을 의심하고 멈춤
CATEGORY_PAGES = 4     # 카테고리별 랭킹은 4페이지(≈400위)까지 — 전체 랭킹 600~700위 안의 의류를 덮는 깊이

# 섹션/옵션은 랭킹 화면 설정(pans/ranking?subPan=product)에서 확인함 (2026-09-24)
SECTION = "199"      # 전체 랭킹 (201=급상승, 200=NEW는 쓰지 않음)
CATEGORY = "000"     # 전체 카테고리
GENDERS = {"M": "남성", "F": "여성"}
CLOTHING_CATEGORIES = {"001": "상의", "002": "아우터", "003": "바지", "100": "원피스/스커트"}

CSV_COLUMNS = [
    "date", "period", "gender_filter", "rank", "clothing_rank", "category_code", "category_name",
    "product_id", "brand", "product_name", "final_price", "original_price",
    "discount_rate", "sales_label", "viewers", "flag", "sold_out", "image_url", "product_url",
    "review_count", "review_score",  # 2026-12-03~: 랭킹 응답 안의 후기 수·만족도(100점) (후기 주소가 403이라)
]


def _find_key(o, key: str):
    """item 안 어딘가(이벤트 기록 등)에 있는 값 하나 찾기."""
    if isinstance(o, dict):
        if key in o:
            return o[key]
        for v in o.values():
            found = _find_key(v, key)
            if found is not None:
                return found
    elif isinstance(o, list):
        for v in o:
            found = _find_key(v, key)
            if found is not None:
                return found
    return None


def build_url(gender: str, page: int, last_rank: int, period: str = "daily", category: str = CATEGORY) -> str:
    params = {
        "storeCode": "musinsa",
        "gf": gender,
        "ageBand": "AGE_BAND_ALL",
        "period": PERIODS[period][0],
        "categoryCode": category,
        "contentsId": "",
    }
    if page > 1:
        # 화면이 쓰는 다음 페이지 규칙: offset=직전 마지막 순위, startRank=그 다음 순위
        params.update({"page": page, "offset": last_rank, "startRank": last_rank + 1})
    return BASE_URL.format(section=SECTION) + "?" + urllib.parse.urlencode(params)


def parse_products(data: dict) -> list[dict]:
    products = []
    for module in data.get("data", {}).get("modules", []):
        for item in module.get("items", []) or []:
            if item.get("type") != "PRODUCT_COLUMN":
                continue
            info = item.get("info", {}) or {}
            image = item.get("image", {}) or {}
            ga4 = ((item.get("impressionEventLog") or {}).get("ga4") or {}).get("payload") or {}
            rank = image.get("rank")
            if rank is None:
                continue
            extra = [x.get("text", "") for x in info.get("additionalInformation", []) or []]
            labels = [x.get("text", "") for x in image.get("labels", []) or []]
            products.append({
                "rank": int(rank),
                "product_id": str(item.get("id", "")),
                "brand": info.get("brandName", ""),
                "product_name": info.get("productName", ""),
                "final_price": info.get("finalPrice", ""),
                "original_price": ga4.get("original_price", ""),
                "discount_rate": info.get("discountRatio", ""),
                "sales_label": " / ".join(t for t in labels if t),
                "viewers": " / ".join(t for t in extra if t),
                "flag": ga4.get("item_flag", ""),
                "sold_out": info.get("isSoldOut", False),
                "image_url": image.get("url", ""),
                "product_url": (item.get("onClick") or {}).get("url", ""),
                "review_count": _find_key(item, "reviewCount") or "",
                "review_score": _find_key(item, "reviewScore") or "",
            })
    return products


def ranking_date(period: str = "daily") -> str | None:
    """지금 무신사에 떠 있는 랭킹이 며칠 자 랭킹인지 (갱신 시각의 날짜, 한국시간). 모르면 None.
    2026-12-03: GitHub 예약 실행이 최대 20시간 늦게 돌아(06시 실행이 다음 날 01:36에 돎) 실행한 날짜로 저장하면
    전날 랭킹이 오늘 날짜로 들어갔음 → 파일 날짜는 실행 날짜가 아니라 이 갱신 날짜로 붙인다."""
    data = get_json(build_url("M", 1, 0, period))
    time.sleep(REQUEST_INTERVAL_SEC)
    when = updated_at(data)
    return when[:10] if when else None


def updated_at(data: dict) -> str | None:
    """랭킹 응답 안의 갱신 시각(updatedAt, 밀리초) → '2026-09-25 04:45' (한국시간)."""
    found = []

    def walk(o):
        if isinstance(o, dict):
            if isinstance(o.get("updatedAt"), (int, float)):
                found.append(o["updatedAt"])
            for v in o.values():
                walk(v)
        elif isinstance(o, list):
            for v in o:
                walk(v)
    walk(data)
    return datetime.fromtimestamp(max(found) / 1000, KST).strftime("%Y-%m-%d %H:%M") if found else None


def record_update(period: str, date: str, gender: str, when: str | None) -> None:
    log = json.loads(UPDATES_PATH.read_text(encoding="utf-8")) if UPDATES_PATH.exists() else {}
    log.setdefault(period, {}).setdefault(date, {})[gender] = {
        "updated_at": when, "fetched_at": datetime.now(KST).strftime("%Y-%m-%d %H:%M")}
    UPDATES_PATH.write_text(json.dumps(log, ensure_ascii=False, indent=1, sort_keys=True), encoding="utf-8")


def fetch_category_map(gender: str, period: str) -> dict[str, str]:
    """카테고리별 랭킹(상의·아우터·바지·원피스/스커트)에 나온 상품번호 → 대분류 코드."""
    found: dict[str, str] = {}
    for code in CLOTHING_CATEGORIES:
        last_rank = 0
        for page in range(1, CATEGORY_PAGES + 1):
            data = get_json(build_url(gender, page, last_rank, period, category=code))
            time.sleep(REQUEST_INTERVAL_SEC)
            products = parse_products(data)
            if not products:
                break
            for p in products:
                found.setdefault(p["product_id"], code)
            new_last = max(p["rank"] for p in products)
            if new_last <= last_rank:
                break
            last_rank = new_last
    print(f"  {GENDERS[gender]} 카테고리별 랭킹: 의류 {len(found)}개 확인 (처음 보는 상품 판별용)", flush=True)
    return found


def fetch_gender(gender: str, date: str, details: dict, period: str = "daily") -> list[dict]:
    """전체 랭킹을 한 페이지씩 받아, 의류가 CLOTHING_TARGET개 모일 때까지 내려간다."""
    category_map: dict[str, str] | None = None  # 처음 보는 상품이 나올 때만 받음
    unknown = 0
    rows: list[dict] = []
    seen_ranks: set[int] = set()
    last_rank = 0
    for page in range(1, MAX_PAGES + 1):
        data = get_json(build_url(gender, page, last_rank, period))
        time.sleep(REQUEST_INTERVAL_SEC)
        if page > 1 and not parse_products(data):
            # 2026-12-03: 주간 남성 2페이지가 한 번 빈 응답으로 와서 의류 64개에서 멈춤(바로 다시 받으면 정상) → 30초 뒤 한 번만 다시
            print(f"  {GENDERS[gender]} {page}페이지가 비어 있음 — 30초 뒤 한 번 더", flush=True)
            time.sleep(30)
            data = get_json(build_url(gender, page, last_rank, period))
            time.sleep(REQUEST_INTERVAL_SEC)
        if page == 1:
            record_update(period, date, gender, updated_at(data))
        products = [p for p in parse_products(data) if p["rank"] not in seen_ranks]
        if not products:
            break
        seen_ranks.update(p["rank"] for p in products)
        products.sort(key=lambda p: p["rank"])

        new = product_details.ensure_details([p["product_id"] for p in products], details, date)
        for p in products:
            detail = details.get(p["product_id"])
            if detail is not None:
                if not product_details.is_clothing(detail):
                    continue
                code = product_details.category1(detail)
            else:  # 상세정보 없는 새 상품 → 카테고리별 랭킹으로 판별
                if category_map is None:
                    category_map = fetch_category_map(gender, period)
                code = category_map.get(p["product_id"])
                if not code:
                    unknown += 1
                    continue
            rows.append({"date": date, "period": PERIODS[period][0], "gender_filter": gender,
                         "clothing_rank": len(rows) + 1, "category_code": code,
                         "category_name": CLOTHING_CATEGORIES[code], **p})
            if len(rows) >= CLOTHING_TARGET:
                break
        print(f"  {GENDERS[gender]} {page}페이지(~{max(seen_ranks)}위): 의류 {len(rows)}개 (새 상세정보 {new}개)", flush=True)
        if unknown:
            print(f"    (상세정보도 없고 카테고리별 랭킹에도 없어 의류 아님으로 본 상품 누적 {unknown}개)", flush=True)
        if len(rows) >= CLOTHING_TARGET:
            break
        new_last = max(p["rank"] for p in products)
        if new_last <= last_rank:
            break
        last_rank = new_last
    return rows


def collect(date: str, period: str = "daily") -> list[dict]:
    details = product_details.load_details()
    rows = []
    for gender in GENDERS:
        rows += fetch_gender(gender, date, details, period)
    return rows


def validate(rows: list[dict]) -> None:
    """무신사 데이터 구조가 바뀌어 조용히 빈 결과가 나오는 걸 막는다."""
    counts = {g: sum(1 for r in rows if r["gender_filter"] == g) for g in GENDERS}
    thin = {GENDERS[g]: n for g, n in counts.items() if n < MIN_CLOTHING}
    if thin:
        raise RuntimeError(
            f"의류가 비정상적으로 적게 모임 {thin} (기준 {MIN_CLOTHING}개). "
            "무신사 데이터 구조가 바뀌었을 수 있음 — workflows/musinsa_daily_report.md의 '구조 변경' 항목 참고."
        )


def save_csv(rows: list[dict], date: str, period: str = "daily"):
    path = history_path(date, period)
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w", newline="", encoding="utf-8-sig") as f:
        writer = csv.DictWriter(f, fieldnames=CSV_COLUMNS)
        writer.writeheader()
        writer.writerows(rows)
    return path


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--date", default=today_kst())
    parser.add_argument("--period", choices=list(PERIODS), default="daily")
    args = parser.parse_args()

    print(f"무신사 랭킹 수집 시작 ({args.date}, 전체 랭킹 {PERIODS[args.period][2]} · 성별 의류 {CLOTHING_TARGET}개)")
    rows = collect(args.date, args.period)
    validate(rows)
    path = save_csv(rows, args.date, args.period)
    print(f"저장 완료: {path} ({len(rows)}행)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
