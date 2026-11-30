"""여러 Tool이 같이 쓰는 경로, 날짜, .env 읽기, 무신사 데이터 요청."""
import json
import os
import re
import subprocess
import time
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
HISTORY_DIR = ROOT / "data" / "history"  # 일간 랭킹 (주간·월간은 history_path로)
UPDATES_PATH = ROOT / "data" / "ranking_updates.json"
DETAILS_PATH = ROOT / "data" / "product_details.json"
RISE_REASONS_PATH = ROOT / "data" / "rise_reasons.json"  # 순위 급상승 원인 (Claude 조사, rise_reasons.py)
TMP_DIR = ROOT / ".tmp"
DOCS_DIR = ROOT / "docs"

KST = timezone(timedelta(hours=9))

# 랭킹 기간 (2026-09-25: 일간·주간·월간 모두 매일 수집, 리포트는 일간 매일 · 주간 월요일 · 월간 1일)
# 이름 → (무신사 period 값, 한글 이름, 무신사 표시, 이전 비교 말, 다음 말)
PERIODS = {
    "daily": ("DAILY", "일간", "최근 1일", "어제", "내일"),
    "weekly": ("WEEKLY", "주간", "최근 1주일", "지난주", "다음 주"),
    "monthly": ("MONTHLY", "월간", "최근 1개월", "지난달", "다음 달"),
}


def history_dir(period: str = "daily") -> Path:
    return HISTORY_DIR if period == "daily" else ROOT / "data" / f"history_{period}"


def history_path(date: str, period: str = "daily") -> Path:
    return history_dir(period) / f"{date}.csv"

# 봇 위장 없음: 누가 왜 요청하는지 그대로 밝힌다
USER_AGENT = "MusinsaTrendReport/0.2 (personal research; daily, low-volume)"


class BlockedError(Exception):
    """무신사가 요청을 거부함 (401/403/429). 억지로 재시도하지 않는다."""


def get_json(url: str, allow_404: bool = False) -> dict | None:
    """JSON 요청. 거부되면 BlockedError, 일시적 네트워크 오류면 30초 뒤 한 번만 재시도."""
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT, "Accept": "application/json"})
    for attempt in (1, 2):
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                return json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as e:
            if e.code in (401, 403, 429):
                raise BlockedError(f"HTTP {e.code} — 무신사가 요청을 거부함: {url}") from e
            if e.code == 404 and allow_404:
                return None
            if attempt == 2:
                raise
        except (urllib.error.URLError, TimeoutError):
            if attempt == 2:
                raise
        time.sleep(30)
    raise RuntimeError("unreachable")


PRODUCT_PAGE_URL = "https://www.musinsa.com/products/{id}"
_NEXT_DATA = re.compile(r'<script id="__NEXT_DATA__"[^>]*>(.*?)</script>', re.S)


def get_product_page(product_id: str) -> dict:
    """무신사 상품 페이지(www.musinsa.com/products/번호)에 들어 있는 데이터.
    {"Detail": 상세 API와 같은 응답, "Options": 옵션 API와 같은 응답} 식으로 돌려준다 (없는 건 빠짐).

    2026-11-18부터 goods-detail.musinsa.com(상세 API)이 우리 요청을 막아서(Cloudflare 403, 이 PC·GitHub 모두)
    같은 데이터가 담긴 일반 상품 페이지에서 읽는다. 소재 고시·실측표는 페이지에 없어서 여기서는 못 받는다.
    페이지는 파이썬 기본 요청(urllib)으로는 403, curl로는 열려서 curl로 받는다 (이름은 그대로 USER_AGENT)."""
    url = PRODUCT_PAGE_URL.format(id=product_id)
    for attempt in (1, 2):
        proc = subprocess.run(
            ["curl", "-s", "-L", "--max-time", "30", "-A", USER_AGENT, "-w", "\n%{http_code}", url],
            capture_output=True)
        body, _, code = proc.stdout.rpartition(b"\n")
        code = code.decode().strip()
        if proc.returncode == 0 and code == "200":
            html = body.decode("utf-8", errors="replace")
            break
        if code in ("401", "403", "429"):
            raise BlockedError(f"HTTP {code} — 무신사가 요청을 거부함: {url}")
        if code == "404":
            return {}
        if attempt == 2:
            raise RuntimeError(f"상품 페이지 요청 실패 (curl {proc.returncode}, HTTP {code}): {url}")
        time.sleep(30)
    m = _NEXT_DATA.search(html)
    if not m:
        if "Attention Required" in html or "cf-error" in html:
            raise BlockedError(f"Cloudflare 차단 화면 — 무신사가 요청을 거부함: {url}")
        return {}
    queries = (((json.loads(m.group(1)).get("props") or {}).get("pageProps") or {})
               .get("dehydratedState") or {}).get("queries") or []
    out = {}
    for q in queries:
        key = q.get("queryKey") or []
        data = (q.get("state") or {}).get("data")
        # ['Detail', 번호] / ['Options', 번호] 만 (['Detail', 'LoginStatus'] 같은 건 제외)
        if len(key) >= 2 and str(key[1]) == str(product_id) and isinstance(data, dict):
            out.setdefault(key[0], data)
    return out


def today_kst() -> str:
    return datetime.now(KST).strftime("%Y-%m-%d")


def load_env() -> None:
    """.env의 '이름=값' 줄을 환경변수로 읽음. 이미 설정된 값(클라우드 Secrets)은 덮어쓰지 않음.
    PC에서는 OneDrive 동기화를 피해 ~/.secrets/musinsa-trend.env에 둠 (없으면 폴더 안 .env)."""
    env_path = Path.home() / ".secrets" / "musinsa-trend.env"
    if not env_path.exists():
        env_path = ROOT / ".env"
    if not env_path.exists():
        return
    for line in env_path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        os.environ.setdefault(key.strip(), value.strip().strip('"').strip("'"))
