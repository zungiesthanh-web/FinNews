import os
import re
import sys
import json
import time
import hashlib
from urllib.parse import urlsplit, urlunsplit
from datetime import datetime, timedelta, timezone
import feedparser
import requests

VN_TZ = timezone(timedelta(hours=7))
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
NEWS_PATH = os.path.join(BASE_DIR, "news.json")
WEEKLY_PATH = os.path.join(BASE_DIR, "weekly.json")
GEMINI_API_KEY = os.environ.get("GEMINI_API_KEY", "").strip()

# ==========================================================
# ZERO-BUDGET GUARDRAILS (0 VND ABSOLUTE)
# ==========================================================
MAX_GEMINI_CALLS = 10      # Trần cứng/tuần (bình thường chỉ dùng 7 lượt: 1 Tổng quan + 3x2 Báo cáo)
CALL_SLEEP_SEC = 11        # Nghỉ 11 giây giữa các lượt gọi để né lỗi 429 và rút ngắn tổng thời gian ~3-5 phút
MAX_WEEKS_HISTORY = 52     # Lưu trữ 52 kỳ báo cáo tuần (1 năm)

GEMINI_CALL_COUNT = 0
CANDIDATE_MODELS = None
WORKING_ENDPOINT = None

PREFERRED_MODELS = [
    "gemini-flash-latest",
    "gemini-flash-lite-latest",
]

# Nguồn RSS công khai tập trung vào thị trường Việt Nam (+1 nguồn vĩ mô Mỹ làm "van áp suất ngoại biên")
VN_WEEKEND_RSS_FEEDS = [
    {"name": "VnExpress Kinh doanh", "url": "https://vnexpress.net/rss/kinh-doanh.rss", "group": "vietnam"},
    {"name": "CafeF Chứng khoán", "url": "https://cafef.vn/thi-truong-chung-khoan.rss", "group": "stocks"},
    {"name": "CafeF Tài chính - Ngân hàng", "url": "https://cafef.vn/tai-chinh-ngan-hang.rss", "group": "banking"},
    {"name": "CafeF Bất động sản", "url": "https://cafef.vn/bat-dong-san.rss", "group": "realestate"},
    {"name": "CafeF Kinh tế vĩ mô", "url": "https://cafef.vn/vi-mo-dau-tu.rss", "group": "finance"},
    {"name": "Vietstock Cổ phiếu", "url": "https://vietstock.vn/830/chung-khoan/co-phieu.rss", "group": "stocks"},
    {"name": "Vietstock Tài chính", "url": "https://vietstock.vn/757/tai-chinh.rss", "group": "banking"},
    {"name": "Vietstock Bất động sản", "url": "https://vietstock.vn/763/bat-dong-san.rss", "group": "realestate"},
    {"name": "CNBC Economy (Áp lực ngoại biên)", "url": "https://search.cnbc.com/rs/search/combinedcms/view.xml?partnerId=wrss01&id=20910258", "group": "external_pressure"},
]

# Rổ 6 nhóm ngành đại diện thanh khoản cao trên TTCK Việt Nam (Cách B — có tự động dự phòng sang Cách A nếu bị chặn)
VN_SECTOR_BASKETS = [
    {"id": "banking", "name": "Ngân hàng", "tickers": ["VCB.VN", "BID.VN", "CTG.VN", "TCB.VN", "MBB.VN"]},
    {"id": "stocks", "name": "Chứng khoán", "tickers": ["SSI.VN", "VCI.VN", "HCM.VN"]},
    {"id": "realestate", "name": "Bất động sản", "tickers": ["VHM.VN", "NLG.VN", "KDH.VN"]},
    {"id": "steel", "name": "Thép & Vật liệu", "tickers": ["HPG.VN", "HSG.VN"]},
    {"id": "tech_retail", "name": "CNTT & Bán lẻ", "tickers": ["FPT.VN", "MWG.VN"]},
    {"id": "energy", "name": "Dầu khí & Năng lượng", "tickers": ["GAS.VN", "PVD.VN", "BSR.VN"]},
]

# 3 Trụ cột thuần Việt Nam
PILLAR_META = {
    "vn_macro_banking": {
        "label": "Vĩ mô, Tiền tệ & Ngân hàng VN",
        "scope": (
            "Tập trung 100% vào điều hành Ngân hàng Nhà nước (OMO, tín phiếu, tỷ giá USD/VND, lãi suất liên ngân hàng), "
            "tăng trưởng tín dụng, mặt bằng lãi suất huy động/cho vay, nợ xấu, trích lập dự phòng và lạm phát Việt Nam. "
            "Yếu tố quốc tế (Fed, DXY, lợi suất Mỹ) CHỈ tóm gọn trong đúng 1 mục phụ 'externalPressure' nếu có tác động truyền dẫn trực tiếp về tỷ giá hoặc dòng vốn Việt Nam."
        ),
        "category": "banking",
    },
    "vn_stocks_flow": {
        "label": "Chứng khoán & Dòng tiền VN",
        "scope": (
            "Phân tích xu hướng VN-Index/VN30, thanh khoản thị trường, mua/bán ròng của khối ngoại, rủi ro đòn bẩy margin/định giá, "
            "và BẮT BUỘC xây dựng khối cố định 'Radar Biến động Nhóm ngành' tự tư duy chọn khung thời gian phù hợp nhất (Phiên/Ngày, Tuần, Tháng, Quý) cho từng nhóm ngành biến động mạnh."
        ),
        "category": "stocks",
    },
    "vn_realestate_focus": {
        "label": "Bất động sản & Chuyên đề nóng VN",
        "scope": (
            "Phân tích pháp lý, nguồn cung, tiến độ hạ tầng, trái phiếu BĐS, lãi suất vay mua nhà tại Việt Nam; "
            "hoặc chọn 1 sự kiện/nút thắt chính sách - doanh nghiệp nổi bật nhất tuần tại Việt Nam để đào sâu."
        ),
        "category": "realestate",
    },
}

BANNED_BASIC_TERMS = {
    "cổ phiếu", "trái phiếu", "lợi nhuận", "doanh thu", "lãi suất", "lạm phát",
    "ngân hàng", "bất động sản", "tỷ giá", "chứng khoán", "đầu tư", "thị trường",
    "kinh tế", "tín dụng", "thanh khoản", "xuất khẩu", "nhập khẩu", "vốn hóa",
    "cổ tức", "nhà đầu tư", "doanh nghiệp", "tiền gửi", "cho vay", "nợ",
    "giá vàng", "giá dầu", "chính phủ", "thuế", "gdp", "cpi", "fed", "nhnn",
    "tăng trưởng", "suy thoái", "khối ngoại", "sàn chứng khoán", "chỉ số",
    "vốn điều lệ", "tài sản", "nguồn cung", "nhu cầu", "dòng tiền", "chi phí",
    "rủi ro", "lãi vay", "huy động vốn", "tài chính", "kinh doanh",
    "growth", "exports", "export", "imports", "import", "inflation",
    "stocks", "stock", "bonds", "bond", "revenue", "profit", "profits",
    "interest rate", "interest rates", "bank", "banks", "banking",
    "real estate", "exchange rate", "investment", "investor", "investors",
    "market", "markets", "economy", "economic", "credit", "liquidity",
    "dividend", "dividends", "debt", "gold", "oil", "tax", "taxes",
    "recession", "tariff", "tariffs", "trade", "shares", "share",
    "earnings", "price", "prices", "supply", "demand", "cash flow",
    "risk", "loan", "loans", "finance", "financial", "business",
    "company", "companies", "central bank", "federal reserve",
    "treasury", "currency", "dollar", "usd", "vnd", "gdp growth",
    "rate cut", "rate hike",
}

YAHOO_HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36",
    "Accept": "application/json,text/plain,*/*",
}

VN_API_HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36",
    "Accept": "application/json, text/plain, */*",
    "Referer": "https://dchart.vndirect.com.vn/",
}

WORKING_VN_MARKET_SOURCE = None


class QuotaCircuitBreaker(RuntimeError):
    """Ngắt mạch khi chạm trần lượt gọi miễn phí hoặc lỗi 429 kéo dài."""


def normalize_url(url: str) -> str:
    if not url:
        return ""
    parts = urlsplit(url.strip())
    return urlunsplit((parts.scheme, parts.netloc, parts.path.rstrip("/"), "", ""))


def strip_html(text: str) -> str:
    if not text:
        return ""
    clean = re.sub(r"<[^>]+>", " ", text)
    return re.sub(r"\s+", " ", clean).strip()


def extract_json_payload(raw_text: str):
    text = raw_text.strip()
    if text.startswith("```"):
        text = re.sub(r"^```(?:json)?\s*", "", text)
        text = re.sub(r"\s*```$", "", text)
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        m = re.search(r"(\{[\s\S]*\}|\[[\s\S]*\])", text)
        if m:
            return json.loads(m.group(1))
        raise


def discover_candidate_models() -> list:
    global CANDIDATE_MODELS
    if CANDIDATE_MODELS is not None:
        return CANDIDATE_MODELS
    if not GEMINI_API_KEY:
        raise RuntimeError("Thiếu biến môi trường GEMINI_API_KEY trong GitHub Secrets.")

    ordered = list(PREFERRED_MODELS)
    try:
        url = f"https://generativelanguage.googleapis.com/v1beta/models?key={GEMINI_API_KEY}"
        resp = requests.get(url, timeout=30)
        resp.raise_for_status()
        models = resp.json().get("models", [])
        excluded = (
            "omni", "tts", "audio", "image", "vision", "embedding",
            "robotics", "computer-use", "live", "gemma", "learnlm"
        )
        discovered = []
        for m in models:
            if "generateContent" in m.get("supportedGenerationMethods", []):
                name = m.get("name", "").replace("models/", "")
                low = name.lower()
                if "gemini" in low and "flash" in low and not any(x in low for x in excluded):
                    if name not in ordered:
                        discovered.append(name)
        discovered.sort(reverse=True)
        ordered.extend(discovered[:4])
    except Exception as e:
        print(f"   [WARN] Không thể liệt kê model mở rộng ({e}), dùng danh sách ưu tiên mặc định.")

    CANDIDATE_MODELS = ordered
    print(f"   Thứ tự ưu tiên model: {', '.join(CANDIDATE_MODELS)}")
    return CANDIDATE_MODELS


def _post_gemini(api_ver: str, model_name: str, prompt: str, temperature: float, max_tokens: int):
    endpoint = f"https://generativelanguage.googleapis.com/{api_ver}/models/{model_name}:generateContent?key={GEMINI_API_KEY}"
    gen_config = {
        "temperature": temperature,
        "maxOutputTokens": max_tokens,
    }
    if api_ver == "v1beta":
        gen_config["responseMimeType"] = "application/json"

    payload = {
        "contents": [{"parts": [{"text": prompt}]}],
        "generationConfig": gen_config,
    }

    for attempt in range(3):
        resp = requests.post(endpoint, json=payload, timeout=150)
        if resp.status_code == 429:
            if attempt < 2:
                wait_sec = 18 * (attempt + 1)
                print(f"   [RATE LIMIT 429] {api_ver}/{model_name} — chờ {wait_sec}s rồi thử lại...")
                time.sleep(wait_sec)
                continue
            raise QuotaCircuitBreaker(f"HTTP 429 ({api_ver}/{model_name}) vượt hạn mức tạm thời.")
        break

    if resp.status_code != 200:
        raise RuntimeError(f"HTTP {resp.status_code} ({api_ver}/{model_name}): {resp.text[:220]}")

    data = resp.json()
    raw_text = data["candidates"][0]["content"]["parts"][0]["text"]
    return extract_json_payload(raw_text)


def call_gemini_json(prompt: str, temperature: float = 0.25, max_tokens: int = 8192):
    global GEMINI_CALL_COUNT, WORKING_ENDPOINT

    if GEMINI_CALL_COUNT >= MAX_GEMINI_CALLS:
        raise QuotaCircuitBreaker(f"Đã chạm trần an toàn {MAX_GEMINI_CALLS} lượt gọi Gemini.")

    if GEMINI_CALL_COUNT > 0:
        time.sleep(CALL_SLEEP_SEC)

    GEMINI_CALL_COUNT += 1
    print(f"   [Gemini Call #{GEMINI_CALL_COUNT}/{MAX_GEMINI_CALLS}]")

    if WORKING_ENDPOINT is not None:
        api_ver, model_name = WORKING_ENDPOINT
        try:
            return _post_gemini(api_ver, model_name, prompt, temperature, max_tokens)
        except Exception as e:
            print(f"   [WARN] Model {model_name} gặp lỗi ({e}), chuyển sang model dự phòng...")
            WORKING_ENDPOINT = None

    candidates = discover_candidate_models()
    last_error = None
    all_429 = True

    for model_name in candidates:
        try:
            result = _post_gemini("v1beta", model_name, prompt, temperature, max_tokens)
            WORKING_ENDPOINT = ("v1beta", model_name)
            print(f"   ✓ Kết nối thành công: {model_name} (v1beta)")
            return result
        except QuotaCircuitBreaker as e:
            last_error = e
            print(f"   [SKIP 429] {model_name}: {e}")
            continue
        except Exception as e:
            all_429 = False
            last_error = e
            print(f"   [SKIP] {model_name}: {e}")
            continue

    if all_429:
        raise QuotaCircuitBreaker(f"Tất cả các model miễn phí đều báo 429: {last_error}")
    raise RuntimeError(f"Không gọi được Gemini API: {last_error}")


# ==========================================================
# STAGE 1: VIETNAM MARKET DATA (4-GATEWAY VN ROTATION + FALLBACK)
# ==========================================================
def _dedup_and_sort_series(series: list) -> list:
    dedup = {}
    for d, v in series:
        if d and v is not None and v > 0:
            dedup[d] = float(v)
    return sorted(dedup.items(), key=lambda x: x[0])


def fetch_dnse_series(symbol: str, is_index: bool = False, days: int = 125) -> list:
    """Cổng 1: DNSE / Entrade OHLC công khai (cloud, ít chặn IP GitHub Actions)."""
    now_ts = int(time.time())
    from_ts = now_ts - days * 86400
    kind = "index" if is_index else "stock"
    url = (
        f"https://services.entrade.com.vn/chart-api/v2/ohlcs/{kind}"
        f"?from={from_ts}&to={now_ts}&symbol={symbol}&resolution=1D"
    )
    try:
        resp = requests.get(url, headers=VN_API_HEADERS, timeout=12)
        if resp.status_code != 200:
            return []
        data = resp.json()
        ts_list = data.get("t") or []
        close_list = data.get("c") or []
        series = []
        for ts, cl in zip(ts_list, close_list):
            if cl is None:
                continue
            dt_str = datetime.fromtimestamp(int(ts), VN_TZ).strftime("%Y-%m-%d")
            series.append((dt_str, float(cl)))
        return _dedup_and_sort_series(series)
    except Exception:
        return []


def fetch_tcbs_series(symbol: str, is_index: bool = False, days: int = 125) -> list:
    """Cổng 2: TCBS Public AWS API."""
    now_ts = int(time.time())
    from_ts = now_ts - days * 86400
    kind = "index" if is_index else "stock"
    url = (
        f"https://apipubaws.tcbs.com.vn/stock-insight/v1/stock/bars-long-term"
        f"?ticker={symbol}&type={kind}&resolution=D&from={from_ts}&to={now_ts}"
    )
    try:
        resp = requests.get(url, headers=VN_API_HEADERS, timeout=12)
        if resp.status_code != 200:
            return []
        rows = (resp.json() or {}).get("data") or []
        series = []
        for row in rows:
            dt_raw = str(row.get("tradingDate") or "")[:10]
            cl = row.get("close")
            if len(dt_raw) == 10 and cl is not None:
                series.append((dt_raw, float(cl)))
        return _dedup_and_sort_series(series)
    except Exception:
        return []


def fetch_vndirect_series(symbol: str, is_index: bool = False, days: int = 125) -> list:
    """Cổng 3: VNDirect dchart history API."""
    now_ts = int(time.time())
    from_ts = now_ts - days * 86400
    url = (
        f"https://dchart-api.vndirect.com.vn/dchart/history"
        f"?resolution=D&symbol={symbol}&from={from_ts}&to={now_ts}"
    )
    try:
        resp = requests.get(url, headers=VN_API_HEADERS, timeout=12)
        if resp.status_code != 200:
            return []
        data = resp.json()
        if data.get("s") != "ok":
            return []
        ts_list = data.get("t") or []
        close_list = data.get("c") or []
        series = []
        for ts, cl in zip(ts_list, close_list):
            if cl is None:
                continue
            dt_str = datetime.fromtimestamp(int(ts), VN_TZ).strftime("%Y-%m-%d")
            series.append((dt_str, float(cl)))
        return _dedup_and_sort_series(series)
    except Exception:
        return []


def fetch_cafef_series(symbol: str, is_index: bool = False, days: int = 125) -> list:
    """Cổng 4: CafeF PriceHistory công khai."""
    url = (
        f"https://s.cafef.vn/Ajax/PageNew/DataHistory/PriceHistory.ashx"
        f"?Symbol={symbol}&StartDate=&EndDate=&PageIndex=1&PageSize=85"
    )
    try:
        resp = requests.get(url, headers=VN_API_HEADERS, timeout=12)
        if resp.status_code != 200:
            return []
        rows = (((resp.json() or {}).get("Data") or {}).get("Data")) or []
        series = []
        for row in rows:
            ngay = str(row.get("Ngay") or "").strip()
            cl = row.get("GiaDongCua")
            if cl is None or not ngay:
                continue
            try:
                dt_str = datetime.strptime(ngay, "%d/%m/%Y").strftime("%Y-%m-%d")
                val = float(str(cl).replace(",", ""))
                series.append((dt_str, val))
            except ValueError:
                continue
        return _dedup_and_sort_series(series)
    except Exception:
        return []


def fetch_yahoo_series(symbol: str, range_str: str = "4mo") -> list:
    """Kéo chuỗi giá đóng cửa công khai miễn phí từ Yahoo Finance chart API. Tự trả về [] nếu lỗi/bị chặn."""
    url = f"https://query1.finance.yahoo.com/v8/finance/chart/{symbol}?range={range_str}&interval=1d"
    try:
        resp = requests.get(url, headers=YAHOO_HEADERS, timeout=12)
        if resp.status_code != 200:
            return []
        data = resp.json()
        result = (data.get("chart") or {}).get("result") or []
        if not result:
            return []
        timestamps = result[0].get("timestamp") or []
        closes = (((result[0].get("indicators") or {}).get("quote") or [{}])[0]).get("close") or []
        series = []
        for ts, cl in zip(timestamps, closes):
            if cl is None:
                continue
            dt_str = datetime.fromtimestamp(ts, VN_TZ).strftime("%Y-%m-%d")
            series.append((dt_str, float(cl)))
        return _dedup_and_sort_series(series)
    except Exception:
        return []


def fetch_vn_security_series(clean_symbol: str, is_index: bool = False):
    """
    Xoay vòng 4 cổng công khai Việt Nam (DNSE -> TCBS -> VNDirect -> CafeF),
    ghi nhớ cổng đang hoạt động tốt để tải nhanh rổ 6 nhóm ngành; dự phòng cuối cùng là Yahoo.
    Trả về tuple (series, source_name).
    """
    global WORKING_VN_MARKET_SOURCE

    gateways = [
        ("DNSE", fetch_dnse_series),
        ("TCBS", fetch_tcbs_series),
        ("VNDirect", fetch_vndirect_series),
        ("CafeF", fetch_cafef_series),
    ]

    if WORKING_VN_MARKET_SOURCE:
        gateways.sort(key=lambda g: 0 if g[0] == WORKING_VN_MARKET_SOURCE else 1)

    for gw_name, fn in gateways:
        series = fn(clean_symbol, is_index=is_index)
        if len(series) >= 5:
            if WORKING_VN_MARKET_SOURCE is None:
                WORKING_VN_MARKET_SOURCE = gw_name
            return series, gw_name

    # Lớp dự phòng cuối từ Yahoo Finance
    yahoo_syms = ("^VNINDEX", "^VNINDEX.VN") if is_index else (f"{clean_symbol}.VN",)
    for y_sym in yahoo_syms:
        series = fetch_yahoo_series(y_sym, "4mo")
        if len(series) >= 5:
            return series, "Yahoo"

    return [], ""


def compute_timeframe_returns(series: list) -> dict:
    """Tính % biến động thực tế cho 4 khung: 1D (1 phiên), 1W (5 phiên), 1M (21 phiên), 1Q (63 phiên)."""
    if len(series) < 2:
        return {"1D": None, "1W": None, "1M": None, "1Q": None}
    latest = series[-1][1]
    if not latest:
        return {"1D": None, "1W": None, "1M": None, "1Q": None}

    def pct_back(sessions: int):
        if len(series) <= sessions:
            if len(series) >= max(2, int(sessions * 0.7)):
                base = series[0][1]
            else:
                return None
        else:
            base = series[-(sessions + 1)][1]
        if not base:
            return None
        return round((latest - base) / base * 100.0, 2)

    return {
        "1D": pct_back(1),
        "1W": pct_back(5),
        "1M": pct_back(21),
        "1Q": pct_back(63),
    }


def fetch_vietnam_market_data() -> dict:
    """
    Thu thập dữ liệu thị trường công khai miễn phí:
    - VN-Index: chuỗi 70 phiên gần nhất (phục vụ đổi khung 1 Tuần / 1 Tháng / 1 Quý) qua 4 cổng công khai VN
    - USD/VND: số liệu chốt & % tuần cho thẻ trạng thái đầu trang (không xuất biểu đồ đường)
    - Vàng thế giới GC=F: lớp dự phòng khi tin VN không nêu giá SJC
    - 6 nhóm ngành TTCK VN qua rổ mã đại diện (dùng chung 4 cổng VN) cho Radar Biến động Nhóm ngành (Cách B)
    """
    market = {
        "vnindex": None,
        "usdvnd": None,
        "goldRef": None,
        "sectorPrices": {},
        "hasLiveSectorPrices": False,
    }

    # 1. VN-Index (xoay vòng 4 cổng VN, giữ 70 phiên cho 3 khung Tuần / Tháng / Quý)
    vni_series, vni_src = fetch_vn_security_series("VNINDEX", is_index=True)
    if len(vni_series) >= 5:
        perf = compute_timeframe_returns(vni_series)
        market["vnindex"] = {
            "symbol": "VNINDEX",
            "source": vni_src,
            "latest": round(vni_series[-1][1], 2),
            "asOf": vni_series[-1][0],
            "perf": perf,
            "chart": [{"date": d, "value": round(v, 2)} for d, v in vni_series[-70:]],
        }

    # 2. USD/VND (chỉ giữ số liệu cho 4 thẻ cố định, không xuất biểu đồ đường)
    fx_series = fetch_yahoo_series("VND=X", "2mo")
    if len(fx_series) >= 5:
        perf = compute_timeframe_returns(fx_series)
        market["usdvnd"] = {
            "symbol": "VND=X",
            "latest": round(fx_series[-1][1], 0),
            "asOf": fx_series[-1][0],
            "perf": perf,
        }

    # 3. Gold reference (GC=F — USD/oz fallback)
    gold_series = fetch_yahoo_series("GC=F", "2mo")
    if len(gold_series) >= 5:
        perf = compute_timeframe_returns(gold_series)
        market["goldRef"] = {
            "symbol": "GC=F",
            "latest": round(gold_series[-1][1], 1),
            "asOf": gold_series[-1][0],
            "perf": perf,
        }

    # 4. 6 Representative VN Sector Baskets (tận dụng chính cổng VN đang chạy mượt)
    live_sectors_ok = 0
    for basket in VN_SECTOR_BASKETS:
        tf_buckets = {"1D": [], "1W": [], "1M": [], "1Q": []}
        used_tickers = []
        latest_date = ""
        for tk in basket["tickers"]:
            clean_tk = tk.replace(".VN", "")
            s, _ = fetch_vn_security_series(clean_tk, is_index=False)
            if len(s) >= 5:
                perf = compute_timeframe_returns(s)
                used_tickers.append(clean_tk)
                latest_date = max(latest_date, s[-1][0])
                for k in tf_buckets:
                    if perf[k] is not None:
                        tf_buckets[k].append(perf[k])
            time.sleep(0.12)

        if used_tickers:
            avg_perf = {
                k: (round(sum(vals) / len(vals), 2) if vals else None)
                for k, vals in tf_buckets.items()
            }
            if avg_perf["1W"] is not None or avg_perf["1D"] is not None:
                live_sectors_ok += 1
            market["sectorPrices"][basket["id"]] = {
                "id": basket["id"],
                "name": basket["name"],
                "tickers": used_tickers,
                "asOf": latest_date,
                "perf": avg_perf,
            }

    market["hasLiveSectorPrices"] = live_sectors_ok >= 3
    vni_log = f"OK ({market['vnindex']['source']}, {len(market['vnindex']['chart'])} phiên)" if market["vnindex"] else "N/A"
    print(
        f"   Dữ liệu giá trực tiếp: VN-Index={vni_log}, "
        f"USD/VND={'OK' if market['usdvnd'] else 'N/A'}, "
        f"Gold(ref)={'OK' if market['goldRef'] else 'N/A'}, "
        f"Nhóm ngành VN={live_sectors_ok}/6 (Cách B={'BẬT' if market['hasLiveSectorPrices'] else 'Dự phòng Cách A'})"
    )
    return market


def load_recent_news_and_sentiment():
    """Đọc kho tin 7 ngày từ news.json & tính Bản đồ tâm lý tuần cho 4 nhóm VN."""
    sentiment_buckets = {
        "banking": {"id": "banking", "label": "Ngân hàng", "positive": 0, "neutral": 0, "negative": 0, "headlines": []},
        "stocks": {"id": "stocks", "label": "Chứng khoán", "positive": 0, "neutral": 0, "negative": 0, "headlines": []},
        "realestate": {"id": "realestate", "label": "Bất động sản", "positive": 0, "neutral": 0, "negative": 0, "headlines": []},
        "finance": {"id": "finance", "label": "Tài chính & Vĩ mô VN", "positive": 0, "neutral": 0, "negative": 0, "headlines": []},
    }

    if not os.path.exists(NEWS_PATH):
        return [], list(sentiment_buckets.values())

    try:
        with open(NEWS_PATH, "r", encoding="utf-8") as f:
            data = json.load(f)
    except Exception as e:
        print(f"   [WARN] Không đọc được news.json: {e}")
        return [], list(sentiment_buckets.values())

    cutoff = (datetime.now(VN_TZ) - timedelta(days=8)).date()
    items = []

    for art in data.get("articles", []):
        pub = (art.get("publishedAt") or "")[:10]
        try:
            if pub and datetime.strptime(pub, "%Y-%m-%d").date() < cutoff:
                continue
        except ValueError:
            pass

        cat = art.get("category", "finance")
        impact = art.get("impact", "neutral")
        if impact not in ("positive", "neutral", "negative"):
            impact = "neutral"

        # Xếp nhóm tâm lý thuần Việt Nam (loại trừ nguồn CNBC quốc tế ra khỏi bản đồ tâm lý VN)
        src_low = (art.get("source") or "").lower()
        is_foreign_src = "cnbc" in src_low or cat == "macro"
        if not is_foreign_src and cat in sentiment_buckets:
            b = sentiment_buckets[cat]
            b[impact] += 1
            if len(b["headlines"]) < 4:
                b["headlines"].append({
                    "title": (art.get("title") or "").strip(),
                    "impact": impact,
                    "source": (art.get("source") or "").strip(),
                    "date": pub,
                })

        highlights = "; ".join((art.get("highlights") or [])[:3])
        items.append({
            "origin": "news_json",
            "category": "external_pressure" if is_foreign_src else cat,
            "source": art.get("source", "Tổng hợp"),
            "publishedAt": pub or datetime.now(VN_TZ).strftime("%Y-%m-%d"),
            "title": (art.get("title") or "").strip(),
            "summary": (art.get("summary") or "").strip()[:350],
            "highlights": highlights[:350],
            "impact": impact,
            "url": (art.get("url") or "").strip(),
        })

    sentiment_map = []
    for key in ("banking", "stocks", "realestate", "finance"):
        b = sentiment_buckets[key]
        total = b["positive"] + b["neutral"] + b["negative"]
        b["total"] = total
        sentiment_map.append(b)

    return items, sentiment_map


def fetch_vn_weekend_rss(existing_urls: set) -> list:
    items = []
    seen = set(existing_urls)
    headers = {"User-Agent": "Mozilla/5.0 (compatible; FinMacroWeeklyVN/2.0)"}
    today_str = datetime.now(VN_TZ).strftime("%Y-%m-%d")

    for feed_info in VN_WEEKEND_RSS_FEEDS:
        try:
            resp = requests.get(feed_info["url"], headers=headers, timeout=15)
            resp.raise_for_status()
            parsed = feedparser.parse(resp.content)
            for entry in parsed.entries[:8]:
                link = (entry.get("link") or "").strip()
                norm_link = normalize_url(link)
                title = strip_html(entry.get("title", ""))
                summary = strip_html(entry.get("summary", "") or entry.get("description", ""))
                if not title or not link or norm_link in seen:
                    continue
                seen.add(norm_link)
                items.append({
                    "origin": "weekend_rss",
                    "category": feed_info["group"],
                    "source": feed_info["name"],
                    "publishedAt": today_str,
                    "title": title,
                    "summary": summary[:320],
                    "highlights": "",
                    "impact": "neutral",
                    "url": link,
                })
        except Exception as e:
            print(f"   [WARN] Bỏ qua RSS {feed_info['name']}: {e}")

    return items


def extract_previous_week_digest(existing_weekly: dict, current_week_id: str):
    """Rút gọn kịch bản & chỉ báo tuần trước (~250-300 chữ) cho vòng lặp Kiểm chứng tuần trước (Post-mortem)."""
    weeks = existing_weekly.get("weeks") or []
    prev = None
    for w in weeks:
        if w.get("weekId") and w.get("weekId") != current_week_id:
            prev = w
            break
    if not prev:
        return None

    lines = [f"Kỳ trước: {prev.get('label', prev.get('weekId'))}"]
    for rep in (prev.get("reports") or [])[:3]:
        lines.append(f"- [{rep.get('pillarLabel', '')}] {rep.get('title', '')}")
        if rep.get("executiveSummary"):
            lines.append(f"  Luận điểm: {rep['executiveSummary'][:200]}")
        sc = rep.get("scenarios") or {}
        if isinstance(sc, dict) and sc.get("base"):
            b = sc["base"]
            lines.append(f"  Kịch bản cơ sở: {b.get('title', '')} — {b.get('outcome', '')[:160]}")
        evs = rep.get("upcomingEvents") or []
        if evs:
            ev_txt = "; ".join(f"{e.get('indicator', '')} ({e.get('watchLevel', '')})" for e in evs[:2])
            lines.append(f"  Chỉ báo đã canh: {ev_txt}")
    return {
        "weekLabel": prev.get("label", prev.get("weekId")),
        "digest": "\n".join(lines)[:1600],
    }


# ==========================================================
# STAGE 2: PLANNER + 4 FIXED PULSE CARDS + POST-MORTEM
# ==========================================================
def plan_vietnam_week(corpus: list, market_data: dict, prev_digest, week_label: str) -> dict:
    compact_corpus = [
        {
            "idx": i,
            "date": item["publishedAt"],
            "source": item["source"],
            "cat": item["category"],
            "title": item["title"],
            "brief": (item["summary"] + (" | " + item["highlights"] if item["highlights"] else ""))[:250],
        }
        for i, item in enumerate(corpus[:115])
    ]

    market_brief = {
        "vnindex": {k: v for k, v in market_data["vnindex"].items() if k != "chart"} if market_data.get("vnindex") else None,
        "usdvnd": {k: v for k, v in market_data["usdvnd"].items() if k != "chart"} if market_data.get("usdvnd") else None,
        "goldRefWorld": market_data.get("goldRef"),
        "hasLiveSectorPrices": market_data.get("hasLiveSectorPrices"),
        "sectorPrices": market_data.get("sectorPrices"),
    }

    prev_block = (
        f"NHẬN ĐỊNH & KỊCH BẢN TUẦN TRƯỚC (để đối chiếu Kiểm chứng tuần trước):\n{prev_digest['digest']}\n"
        if prev_digest else
        'TUẦN TRƯỚC: Chưa có dữ liệu kỳ trước — đặt "postMortem": null.\n'
    )
    if prev_digest:
        pm_schema = json.dumps({
            "previousWeekLabel": prev_digest["weekLabel"],
            "summary": "Tóm lược 1-2 câu đối chiếu kết quả thực tế so với dự báo tuần trước",
            "hits": ["Điểm đi đúng kịch bản"],
            "misses": ["Biến số đảo chiều hoặc lệch dự báo"]
        }, ensure_ascii=False)
    else:
        pm_schema = "null"

    prompt = f"""Bạn là Tổng biên tập Weekly Intelligence của FinMacro Daily (100% tập trung thị trường Việt Nam) cho kỳ {week_label}.

DỮ LIỆU THỊ TRƯỜNG ĐÃ KÉO TỰ ĐỘNG:
{json.dumps(market_brief, ensure_ascii=False, indent=2)}

{prev_block}

KHO TIN TỨC TUẦN NÀY ({len(compact_corpus)} mục):
{json.dumps(compact_corpus, ensure_ascii=False, indent=2)}

NHIỆM VỤ (3 VIỆC TRONG 1 LƯỢT):
1. Điền ĐÚNG 4 THẺ "marketPulse" cố định đầu trang (chỉ dùng số liệu thật từ dữ liệu trên, TUYỆT ĐỐI KHÔNG bịa số):
   - "usd_vnd": Tỷ giá USD/VND (ưu tiên mức tỷ giá thực tế từ dữ liệu/báo VN; status: "positive" nếu ổn định/hạ nhiệt, "neutral" nếu đi ngang, "negative" nếu áp lực tăng căng thẳng).
   - "gold": Giá Vàng (ƯU TIÊN trích giá vàng SJC / vàng nhẫn từ tin tuần VN nếu có; chỉ dùng giá vàng thế giới GC=F USD/oz làm dự phòng nếu tin VN không nêu; status: "positive" tăng mạnh, "neutral" giằng co, "negative" điều chỉnh giảm).
   - "vnindex": Chỉ số VN-Index (dùng điểm đóng cửa & % tuần từ dữ liệu trên hoặc báo VN; status: "positive" tăng tích cực, "neutral" rung lắc/đi ngang, "negative" giảm/áp lực bán).
   - "liquidity": Thanh khoản HOSE/TTCK VN (rút từ tin chứng khoán VN trong tuần, ghi GTGD bình quân nếu bài báo nêu, không có thì ghi trạng thái dòng tiền thật từ tin; status: "positive" dòng tiền vào mạnh/cải thiện, "neutral" trung bình/thận trọng, "negative" sụt giảm/cạn kiệt).
2. Nếu có dữ liệu TUẦN TRƯỚC, viết mục "postMortem" đối chiếu ngắn gọn (2-3 ý) xem kịch bản nào đi đúng hướng, biến số nào lệch kỳ vọng. Nếu chưa có kỳ trước thì trả về null.
3. Lập kế hoạch cho đúng 3 trụ cột báo cáo Việt Nam ("vn_macro_banking", "vn_stocks_flow", "vn_realestate_focus") và chọn 5–14 chỉ số "evidence_indices" liên quan trực tiếp nhất cho mỗi trụ cột. (Lưu ý: với "vn_macro_banking", có thể chọn thêm 1–2 tin "external_pressure" nếu tác động trực tiếp tới tỷ giá/dòng vốn VN).

TRẢ VỀ DUY NHẤT 1 ĐỐI TƯỢNG JSON HỢP LỆ:
{{
  "marketPulse": [
    {{
      "id": "usd_vnd",
      "label": "Tỷ giá USD/VND",
      "value": "VD: 25.420 đ (hoặc mức từ dữ liệu)",
      "delta": "VD: +0,12% tuần",
      "status": "positive | neutral | negative",
      "statusLabel": "VD: Ổn định / Hạ nhiệt / Áp lực tăng",
      "note": "1 dòng ngắn ghi rõ nguồn / bối cảnh"
    }},
    {{
      "id": "gold",
      "label": "Giá Vàng",
      "value": "Ưu tiên SJC/nhẫn (VD: 85,5 tr/lượng) hoặc USD/oz dự phòng",
      "delta": "Biến động tuần",
      "status": "positive | neutral | negative",
      "statusLabel": "VD: Tăng nóng / Giằng co / Điều chỉnh",
      "note": "Ghi rõ Vàng SJC hay Thế giới (tham chiếu)"
    }},
    {{
      "id": "vnindex",
      "label": "Chỉ số VN-Index",
      "value": "VD: 1.285,4 điểm",
      "delta": "VD: +1,45% tuần",
      "status": "positive | neutral | negative",
      "statusLabel": "VD: Bứt phá / Tích lũy / Điều chỉnh",
      "note": "1 dòng ngắn trạng thái kỹ thuật/dòng tiền"
    }},
    {{
      "id": "liquidity",
      "label": "Thanh khoản",
      "value": "VD: ~18.500 tỷ/phiên (hoặc Cải thiện)",
      "delta": "So với tuần trước nếu có",
      "status": "positive | neutral | negative",
      "statusLabel": "VD: Dòng tiền vào / Thận trọng / Sụt giảm",
      "note": "1 dòng ngắn về khối ngoại / thanh khoản"
    }}
  ],
  "postMortem": {pm_schema},
  "plans": [
    {{
      "pillar": "vn_macro_banking",
      "angle": "Luận điểm trung tâm sắc nét cho Vĩ mô, Tiền tệ & Ngân hàng VN",
      "evidence_indices": [0, 2, 5]
    }},
    {{
      "pillar": "vn_stocks_flow",
      "angle": "Luận điểm trung tâm cho Chứng khoán, Dòng tiền & Luân chuyển nhóm ngành VN",
      "evidence_indices": [1, 4, 8]
    }},
    {{
      "pillar": "vn_realestate_focus",
      "angle": "Luận điểm trung tâm cho Bất động sản hoặc Chuyên đề nóng nhất tuần tại VN",
      "evidence_indices": [3, 6, 9]
    }}
  ]
}}
"""


    res = call_gemini_json(prompt, temperature=0.15, max_tokens=2600)
    if not isinstance(res, dict):
        raise ValueError("Planner không trả về đối tượng JSON hợp lệ.")

    # Validate 4 pulse cards order
    pulse_by_id = {}
    for card in (res.get("marketPulse") or []):
        if isinstance(card, dict) and card.get("id"):
            st = card.get("status", "neutral")
            if st not in ("positive", "neutral", "negative"):
                st = "neutral"
            pulse_by_id[card["id"]] = {
                "id": card["id"],
                "label": str(card.get("label") or "").strip(),
                "value": str(card.get("value") or "Đang cập nhật").strip(),
                "delta": str(card.get("delta") or "").strip(),
                "status": st,
                "statusLabel": str(card.get("statusLabel") or "Theo dõi").strip(),
                "note": str(card.get("note") or "").strip(),
            }

    default_labels = [
        ("usd_vnd", "Tỷ giá USD/VND"),
        ("gold", "Giá Vàng"),
        ("vnindex", "Chỉ số VN-Index"),
        ("liquidity", "Thanh khoản"),
    ]
    final_pulse = []
    for cid, clabel in default_labels:
        if cid in pulse_by_id:
            if not pulse_by_id[cid]["label"]:
                pulse_by_id[cid]["label"] = clabel
            final_pulse.append(pulse_by_id[cid])
        else:
            final_pulse.append({
                "id": cid,
                "label": clabel,
                "value": "Chưa có số liệu mới",
                "delta": "",
                "status": "neutral",
                "statusLabel": "Theo dõi",
                "note": "Chưa ghi nhận biến động nổi bật trong tin tuần",
            })

    # Validate 3 plans
    plans_by_pillar = {}
    for p in (res.get("plans") or []):
        if isinstance(p, dict) and p.get("pillar") in PILLAR_META:
            indices = [
                idx for idx in (p.get("evidence_indices") or [])
                if isinstance(idx, int) and 0 <= idx < len(corpus)
            ][:14]
            plans_by_pillar[p["pillar"]] = {
                "pillar": p["pillar"],
                "angle": str(p.get("angle") or "").strip(),
                "evidence_indices": indices,
            }

    ordered_plans = []
    for pid in ("vn_macro_banking", "vn_stocks_flow", "vn_realestate_focus"):
        if pid in plans_by_pillar:
            ordered_plans.append(plans_by_pillar[pid])
        else:
            ordered_plans.append({
                "pillar": pid,
                "angle": f"Phân tích trọng tâm {PILLAR_META[pid]['label']} tuần này",
                "evidence_indices": [],
            })

    pm = res.get("postMortem")
    if not (isinstance(pm, dict) and pm.get("summary")):
        pm = None

    return {
        "marketPulse": final_pulse,
        "postMortem": pm,
        "plans": ordered_plans,
    }


# ==========================================================
# STAGE 3: 2-STEP REASONING PER REPORT + SECTOR RADAR
# ==========================================================
def filter_terms_postprocess(terms: list) -> list:
    cleaned = []
    seen = set()
    for t in (terms or []):
        if not isinstance(t, dict):
            continue
        name = (t.get("term") or "").strip()
        meaning = (t.get("meaning") or "").strip()
        if not name or len(name) < 2 or not meaning:
            continue
        if len(name.split()) > 6 or len(name) > 45:
            continue
        key = name.lower()
        if key in BANNED_BASIC_TERMS or key in seen:
            continue
        seen.add(key)

        quiz = t.get("quiz")
        if not (
            isinstance(quiz, dict)
            and isinstance(quiz.get("question"), str)
            and isinstance(quiz.get("options"), list)
            and len(quiz.get("options")) == 4
            and isinstance(quiz.get("correctIndex"), int)
            and 0 <= quiz.get("correctIndex") <= 3
        ):
            quiz = {
                "question": f'Thuật ngữ "{name}" phản ánh bản chất gì?',
                "options": [
                    meaning,
                    "Một loại phí giao dịch cố định của sàn chứng khoán",
                    "Một chỉ số thời tiết toàn cầu",
                    "Quy định hành chính không liên quan đến tài chính",
                ],
                "correctIndex": 0,
                "explanation": meaning,
            }

        cleaned.append({
            "term": name,
            "meaning": meaning,
            "context": (t.get("context") or "").strip(),
            "quiz": quiz,
        })
    return cleaned[:4]


def match_sector_price_record(sector_name: str, sector_id: str, sector_prices: dict):
    if sector_id and sector_id in sector_prices:
        return sector_prices[sector_id]
    low = (sector_name or "").lower()
    mapping = [
        ("banking", ("ngân hàng", "bank")),
        ("stocks", ("chứng khoán", "môi giới")),
        ("realestate", ("bất động sản", "bđs", "địa ốc", "khu công nghiệp")),
        ("steel", ("thép", "vật liệu", "xây dựng")),
        ("tech_retail", ("công nghệ", "cntt", "bán lẻ", "fpt")),
        ("energy", ("dầu khí", "năng lượng", "điện")),
    ]
    for sid, kws in mapping:
        if any(kw in low for kw in kws) and sid in sector_prices:
            return sector_prices[sid]
    return None


def sanitize_sector_radar(raw_radar, market_data: dict):
    if not isinstance(raw_radar, dict):
        return None
    raw_sectors = raw_radar.get("sectors")
    if not isinstance(raw_sectors, list) or not raw_sectors:
        return None

    has_live = bool(market_data.get("hasLiveSectorPrices"))
    sector_prices = market_data.get("sectorPrices") or {}

    valid_tf_keys = {"1D", "1W", "1M", "1Q"}
    tf_label_map = {
        "1D": "Phiên / Ngày",
        "1W": "Tuần",
        "1M": "Tháng",
        "1Q": "Quý",
    }

    cleaned = []
    for s in raw_sectors[:6]:
        if not isinstance(s, dict) or not s.get("name"):
            continue
        direction = s.get("direction", "mixed")
        if direction not in ("up", "down", "mixed"):
            direction = "mixed"

        tf_key = str(s.get("timeframeKey") or "1W").upper()
        if tf_key not in valid_tf_keys:
            tf_key = "1W"

        try:
            intensity = int(s.get("intensity", 65))
        except Exception:
            intensity = 65
        intensity = max(15, min(100, intensity))

        # Gắn số liệu % THẬT tính từ Yahoo Finance (nếu khớp ngành) để tuyệt đối không bịa số %
        price_rec = match_sector_price_record(s.get("name", ""), s.get("id", ""), sector_prices) if has_live else None
        real_perf = price_rec["perf"] if price_rec else {"1D": None, "1W": None, "1M": None, "1Q": None}
        tickers = price_rec["tickers"] if price_rec else []

        cleaned.append({
            "id": str(s.get("id") or (price_rec["id"] if price_rec else hashlib.md5(s["name"].encode()).hexdigest()[:6])),
            "name": str(s.get("name")).strip(),
            "direction": direction,
            "intensity": intensity,
            "timeframeKey": tf_key,
            "chosenTimeframe": tf_label_map[tf_key],
            "timeframeReason": str(s.get("timeframeReason") or "").strip(),
            "verifiedMove": str(s.get("verifiedMove") or "").strip(),
            "catalyst": str(s.get("catalyst") or "").strip(),
            "watchNext": str(s.get("watchNext") or "").strip(),
            "tickers": tickers,
            "perf": real_perf,
        })

    if not cleaned:
        return None

    return {
        "mode": "price" if has_live else "news",
        "summary": str(raw_radar.get("summary") or "").strip(),
        "sectors": cleaned,
    }


def build_single_report(plan: dict, corpus: list, market_data: dict, week_id: str, week_label: str) -> dict:
    pillar = plan["pillar"]
    meta = PILLAR_META[pillar]
    angle = plan["angle"]

    evidence_items = [corpus[i] for i in plan["evidence_indices"]]
    if not evidence_items:
        evidence_items = [c for c in corpus if c["category"] == meta["category"]][:10]
    if not evidence_items:
        evidence_items = [c for c in corpus if c["category"] != "external_pressure"][:10]

    extra_market_ctx = {}
    if pillar == "vn_stocks_flow":
        extra_market_ctx = {
            "vnindex": {k: v for k, v in market_data["vnindex"].items() if k != "chart"} if market_data.get("vnindex") else None,
            "hasLiveSectorPrices": market_data.get("hasLiveSectorPrices"),
            "sectorPrices_real_pct": market_data.get("sectorPrices"),
        }
    elif pillar == "vn_macro_banking":
        extra_market_ctx = {
            "usdvnd": {k: v for k, v in market_data["usdvnd"].items() if k != "chart"} if market_data.get("usdvnd") else None,
        }

    # ---------- STEP 3A: FACT & EVIDENCE DOSSIER ----------
    step1_prompt = f"""Bạn là chuyên gia kiểm chứng dữ liệu tài chính Việt Nam của FinMacro Daily.
Kỳ báo cáo: {week_label}
Trụ cột: {meta['label']}
Phạm vi bắt buộc: {meta['scope']}
Hướng phân tích: {angle}

DỮ LIỆU THỊ TRƯỜNG ĐÃ KÉO TỰ ĐỘNG (SỐ THẬT):
{json.dumps(extra_market_ctx, ensure_ascii=False, indent=2)}

DỮ LIỆU TIN TỨC VIỆT NAM TRONG TUẦN:
{json.dumps(evidence_items, ensure_ascii=False, indent=2)}

NHIỆM VỤ BƯỚC 1 (LẬP HỒ SƠ DỮ KIỆN & KIỂM CHỨNG):
1. Rút trích các DỮ KIỆN ĐÃ XÁC NHẬN (con số cụ thể, quyết định chính sách, mốc thời gian, nguồn báo chính xác). TUYỆT ĐỐI KHÔNG tự bịa thêm số liệu.
2. Chỉ ra chuỗi nhân quả rõ ràng (Sự kiện gốc -> Cơ chế truyền dẫn -> Nhóm ngành hưởng lợi / chịu áp lực).
3. Tìm ra các luận điểm 2 chiều (Phe Tích cực Bull vs. Phe Thận trọng Bear) dựa trên chính dữ kiện đã có.
{"4. Với trụ cột Chứng khoán VN, xác định 4–5 nhóm ngành biến động mạnh nhất và phân tích bản chất biến động của từng ngành thuộc khung thời gian nào (1D Phiên/Ngày, 1W Tuần, 1M Tháng, hay 1Q Quý) dựa trên dữ liệu giá thực tế & tin tức." if pillar == "vn_stocks_flow" else ""}

TRẢ VỀ DUY NHẤT 1 ĐỐI TƯỢNG JSON:
{{
  "verified_facts": ["Dữ kiện cụ thể kèm nguồn..."],
  "key_metrics": [
    {{"label": "Tên chỉ tiêu ngắn gọn", "value": "Giá trị thật", "change": "Biến động", "note": "Nguồn"}}
  ],
  "causal_chain": [
    {{"stage": "Sự kiện gốc", "detail": "..."}},
    {{"stage": "Cơ chế truyền dẫn", "detail": "..."}},
    {{"stage": "Tác động thị trường / nhóm ngành", "detail": "..."}}
  ],
  "bull_points": ["Luận điểm tích cực bám dữ kiện 1", "Luận điểm 2"],
  "bear_points": ["Luận điểm rủi ro/phản biện bám dữ kiện 1", "Luận điểm 2"],
  "external_pressure_note": "{'1 câu ngắn gọn về áp lực từ Fed/DXY/quốc tế tác động về tỷ giá/dòng vốn VN (hoặc chuỗi rỗng nếu không đáng kể)' if pillar == 'vn_macro_banking' else ''}"
}}
"""
    dossier = call_gemini_json(step1_prompt, temperature=0.15, max_tokens=3072)

    # ---------- STEP 3B: VISUAL-FIRST STRUCTURED REPORT ----------
    radar_instruction = ""
    radar_json_schema = '"sectorRadar": null,'
    if pillar == "vn_stocks_flow":
        radar_instruction = f"""
YÊU CẦU ĐẶC BIỆT BẮT BUỘC CHO TRỤ CỘT CHỨNG KHOÁN VN ("sectorRadar"):
- Chọn 4 đến 5 nhóm ngành Việt Nam biến động đáng chú ý nhất (ưu tiên dùng các id: banking, stocks, realestate, steel, tech_retail, energy nếu trùng ngành trong dữ liệu giá thực tế).
- Với MỖI nhóm ngành, bạn phải TỰ TƯ DUY CHỌN 1 KHUNG THỜI GIAN PHÙ HỢP NHẤT ("timeframeKey": "1D" | "1W" | "1M" | "1Q"):
  * "1D" (Phiên / Ngày): khi cú biến động là đột biến 1–2 phiên (bùng nổ thanh khoản, tăng trần/giảm sàn, phiên rũ bỏ).
  * "1W" (Tuần): khi diễn biến xuyên suốt tuần (khối ngoại mua/bán ròng liên tiếp, dòng tiền xoay tua theo tin tuần).
  * "1M" (Tháng): khi đang nằm trong sóng/nhịp điều chỉnh kéo dài nhiều tuần do lãi suất, tỷ giá, giá nguyên liệu.
  * "1Q" (Quý): khi biến động gắn với chu kỳ cơ bản (KQKD quý, nợ xấu, trích lập dự phòng, pháp lý dự án).
- Bắt buộc giải thích rõ "timeframeReason" (tại sao chọn khung đó thay vì khung khác).
- Gán "direction" ("up" | "down" | "mixed") và "intensity" (số nguyên 35–100 thể hiện mức độ biến động mạnh).
- KHÔNG tự bịa số % trong "verifiedMove"; chỉ dùng đúng số liệu đã kiểm chứng từ hồ sơ Bước 1 / dữ liệu giá thật.
"""
        radar_json_schema = """"sectorRadar": {
    "summary": "1 câu khái quát bức tranh luân chuyển dòng tiền giữa các nhóm ngành",
    "sectors": [
      {
        "id": "banking | stocks | realestate | steel | tech_retail | energy",
        "name": "Tên nhóm ngành (VD: Ngân hàng)",
        "direction": "up | down | mixed",
        "intensity": 82,
        "timeframeKey": "1D | 1W | 1M | 1Q",
        "timeframeReason": "Lý do ngắn gọn (1 câu) tại sao khung thời gian này phản ánh đúng nhất bản chất biến động",
        "verifiedMove": "Diễn biến & số liệu thật đã kiểm chứng",
        "catalyst": "Động lực kích hoạt chính (dòng tiền / chính sách / KQKD)",
        "watchNext": "Mốc hoặc tín hiệu cụ thể cần theo dõi tiếp"
      }
    ]
  },"""

    external_schema = (
        '"externalPressure": "1-2 câu ngắn gọn về van áp suất ngoại biên (Fed/DXY/quốc tế) truyền dẫn về tỷ giá và dòng vốn VN (hoặc chuỗi rỗng)",'
        if pillar == "vn_macro_banking" else
        '"externalPressure": "",'
    )

    step2_prompt = f"""Bạn là Chuyên gia Phân tích Thị trường Việt Nam của FinMacro Daily.
Độc giả mục tiêu: Người có kiến thức tài chính và nhà đầu tư cá nhân cần góc nhìn sắc bén, đọc nhanh trên điện thoại.

Kỳ báo cáo: {week_label}
Trụ cột: {meta['label']}
Hướng phân tích: {angle}

HỒ SƠ DỮ KIỆN ĐÃ KIỂM CHỨNG TỪ BƯỚC 1 (CẤM BỊA SỐ LIỆU NGOÀI HỒ SƠ NÀY):
{json.dumps(dossier, ensure_ascii=False, indent=2)}

{"DỮ LIỆU GIÁ % THẬT CÁC NHÓM NGÀNH VN (1D/1W/1M/1Q):" + json.dumps(market_data.get("sectorPrices"), ensure_ascii=False) if pillar == "vn_stocks_flow" and market_data.get("hasLiveSectorPrices") else ""}

NGUYÊN TẮC THIẾT KẾ BÁO CÁO "ĐỌC NHANH 60 GIÂY TRƯỚC — ĐỌC SÂU SAU":
1. KHÔNG lặp lại câu chữ giữa các khối trực quan (Sơ đồ truyền dẫn, Bull/Bear, Tab 3 Kịch bản) và phần phân tích sâu ("deepDive").
2. Phần "deepDive" chỉ gồm 2 tiêu đề ngắn gọn đi thẳng vào chiều sâu cơ chế & hàm ý chiến lược (mỗi mục 2 đoạn súc tích, KHÔNG viết lại phần dự báo kịch bản hay liệt kê lại Bull/Bear):
   - "## Luận giải chiều sâu & Điểm nghẽn cốt lõi"
   - "## Hàm ý phân bổ & Quản trị rủi ro"
3. KHÔNG đưa khuyến nghị mua/bán cụ thể một mã cổ phiếu nào.
4. Trích 2 đến tối đa 4 thuật ngữ CHUYÊN SÂU xuất hiện chính xác trong "deepDive" (cấm từ phổ thông cả tiếng Việt và tiếng Anh; tên từ tối đa 5 từ; meaning không lặp nguyên văn tên từ).
{radar_instruction}

TRẢ VỀ DUY NHẤT 1 ĐỐI TƯỢNG JSON HỢP LỆ:
{{
  "title": "Tiêu đề sắc nét, thực chiến (tiếng Việt)",
  "subtitle": "1 câu phụ đề nêu thẳng trục vấn đề chính",
  "impact": "positive | negative | neutral",
  "focusTag": "Nhãn trạng thái ngắn 2-4 chữ (VD: Dòng tiền phân hóa / Tỷ giá hạ nhiệt / Pháp lý tháo gỡ)",
  "executiveSummary": "Tóm tắt điều hành 2 câu cô đọng luận điểm cốt lõi",
  {external_schema}
  {radar_json_schema}
  "causalFlow": [
    {{"stage": "1. Sự kiện gốc", "detail": "Ngắn gọn 1 câu"}},
    {{"stage": "2. Cơ chế truyền dẫn", "detail": "Ngắn gọn 1 câu"}},
    {{"stage": "3. Tác động thực tế", "detail": "Ngắn gọn 1 câu"}}
  ],
  "bullBear": {{
    "bull": ["Luận điểm tích cực ngắn gọn 1", "Luận điểm 2"],
    "bear": ["Rủi ro / phản biện ngắn gọn 1", "Rủi ro 2"]
  }},
  "scenarios": {{
    "base": {{"prob": "55%", "title": "Tên kịch bản cơ sở", "trigger": "Điều kiện duy trì", "outcome": "Diễn biến dự kiến"}},
    "bull": {{"prob": "25%", "title": "Tên kịch bản tích cực", "trigger": "Điều kiện kích hoạt", "outcome": "Diễn biến dự kiến"}},
    "bear": {{"prob": "20%", "title": "Tên kịch bản rủi ro", "trigger": "Điều kiện bẻ gãy", "outcome": "Diễn biến dự kiến"}}
  }},
  "upcomingEvents": [
    {{"timing": "Tuần tới / Mốc thời gian", "indicator": "Sự kiện hoặc chỉ báo cần canh", "watchLevel": "Ngưỡng cảnh báo / điểm chú ý"}}
  ],
  "deepDive": [
    "## Luận giải chiều sâu & Điểm nghẽn cốt lõi",
    "Đoạn 1...",
    "Đoạn 2...",
    "## Hàm ý phân bổ & Quản trị rủi ro",
    "Đoạn 1...",
    "Đoạn 2..."
  ],
  "terms": [
    {{
      "term": "Thuật ngữ chuyên sâu xuất hiện chính xác trong deepDive",
      "meaning": "Giải thích bản chất rõ ràng (1-2 câu, hạn chế lặp lại tên từ)",
      "context": "Ý nghĩa trong bối cảnh báo cáo tuần này (1 câu)",
      "quiz": {{
        "question": "Câu hỏi trắc nghiệm thực chiến?",
        "options": ["A", "B", "C", "D"],
        "correctIndex": 0,
        "explanation": "Giải thích ngắn gọn."
      }}
    }}
  ]
}}
"""
    written = call_gemini_json(step2_prompt, temperature=0.3, max_tokens=8192)

    valid_impacts = {"positive", "negative", "neutral"}
    impact = written.get("impact", "neutral")
    if impact not in valid_impacts:
        impact = "neutral"

    sources = []
    seen_src = set()
    for ev in evidence_items[:10]:
        u = ev.get("url", "")
        if u and u not in seen_src:
            seen_src.add(u)
            sources.append({
                "name": ev.get("source", "Nguồn tin"),
                "title": ev.get("title", ""),
                "url": u,
            })

    key_metrics = []
    for m in (dossier.get("key_metrics") or [])[:4]:
        if isinstance(m, dict) and m.get("label") and m.get("value"):
            key_metrics.append({
                "label": str(m.get("label", "")).strip(),
                "value": str(m.get("value", "")).strip(),
                "change": str(m.get("change", "")).strip(),
                "note": str(m.get("note", "")).strip(),
            })

    verified_facts = [
        str(x).strip() for x in (dossier.get("verified_facts") or [])[:5]
        if str(x).strip()
    ]

    causal_flow = []
    for step in (written.get("causalFlow") or dossier.get("causal_chain") or [])[:4]:
        if isinstance(step, dict) and step.get("detail"):
            causal_flow.append({
                "stage": str(step.get("stage") or "Bước").strip(),
                "detail": str(step.get("detail") or "").strip(),
            })

    raw_bb = written.get("bullBear") if isinstance(written.get("bullBear"), dict) else {}
    bull_bear = {
        "bull": [str(x).strip() for x in (raw_bb.get("bull") or dossier.get("bull_points") or [])[:3] if str(x).strip()],
        "bear": [str(x).strip() for x in (raw_bb.get("bear") or dossier.get("bear_points") or [])[:3] if str(x).strip()],
    }

    raw_sc = written.get("scenarios") if isinstance(written.get("scenarios"), dict) else {}
    scenarios = {}
    for sk in ("base", "bull", "bear"):
        item = raw_sc.get(sk)
        if isinstance(item, dict) and (item.get("title") or item.get("outcome")):
            scenarios[sk] = {
                "prob": str(item.get("prob") or "").strip(),
                "title": str(item.get("title") or "").strip(),
                "trigger": str(item.get("trigger") or "").strip(),
                "outcome": str(item.get("outcome") or "").strip(),
            }

    upcoming_events = []
    for ev in (written.get("upcomingEvents") or [])[:4]:
        if isinstance(ev, dict) and ev.get("indicator"):
            upcoming_events.append({
                "timing": str(ev.get("timing") or "Tuần tới").strip(),
                "indicator": str(ev.get("indicator") or "").strip(),
                "watchLevel": str(ev.get("watchLevel") or "").strip(),
            })

    deep_dive = [str(p).strip() for p in (written.get("deepDive") or written.get("paragraphs") or []) if str(p).strip()]
    sector_radar = sanitize_sector_radar(written.get("sectorRadar"), market_data) if pillar == "vn_stocks_flow" else None

    rep_id = "wk_" + hashlib.md5(f"{week_id}_{pillar}".encode("utf-8")).hexdigest()[:10]
    return {
        "id": rep_id,
        "pillar": pillar,
        "pillarLabel": meta["label"],
        "category": meta["category"],
        "title": str(written.get("title") or f"Báo cáo {meta['label']} — {week_label}").strip(),
        "subtitle": str(written.get("subtitle") or "").strip(),
        "impact": impact,
        "focusTag": str(written.get("focusTag") or "").strip(),
        "executiveSummary": str(written.get("executiveSummary") or "").strip(),
        "externalPressure": str(written.get("externalPressure") or dossier.get("external_pressure_note") or "").strip() if pillar == "vn_macro_banking" else "",
        "keyMetrics": key_metrics,
        "verifiedFacts": verified_facts,
        "sectorRadar": sector_radar,
        "causalFlow": causal_flow,
        "bullBear": bull_bear,
        "scenarios": scenarios,
        "upcomingEvents": upcoming_events,
        "paragraphs": deep_dive,
        "sources": sources[:10],
        "terms": filter_terms_postprocess(written.get("terms") or []),
    }


def load_existing_weekly() -> dict:
    if os.path.exists(WEEKLY_PATH):
        try:
            with open(WEEKLY_PATH, "r", encoding="utf-8") as f:
                data = json.load(f)
                if isinstance(data, dict) and isinstance(data.get("weeks"), list):
                    return data
        except Exception as e:
            print(f"[WARN] Không đọc được weekly.json cũ: {e}")
    return {"updatedAt": "", "weeks": []}


def get_week_metadata(now_vn: datetime):
    iso_year, iso_week, _ = now_vn.isocalendar()
    week_id = f"{iso_year}-W{iso_week:02d}"
    monday = (now_vn - timedelta(days=now_vn.weekday())).date()
    sunday = monday + timedelta(days=6)
    week_label = f"Tuần {iso_week:02d}/{iso_year} ({monday.strftime('%d/%m')} – {sunday.strftime('%d/%m')})"
    return week_id, week_label


def main():
    now_vn = datetime.now(VN_TZ)
    week_id, week_label = get_week_metadata(now_vn)
    print(f"=== FinMacro Weekly Intelligence Agent (Vietnam Focus v2) — {week_label} ===")

    existing = load_existing_weekly()
    prev_digest = extract_previous_week_digest(existing, week_id)
    if prev_digest:
        print(f"0. Đã nạp tóm tắt kỳ trước ({prev_digest['weekLabel']}) cho vòng lặp Kiểm chứng tuần trước.")

    print("1. Đang tải chuỗi giá thực tế thị trường Việt Nam (VN-Index, USD/VND, rổ 6 nhóm ngành)...")
    market_data = fetch_vietnam_market_data()

    print("2. Đang tổng hợp kho tin Việt Nam 7 ngày (news.json + Bản đồ tâm lý + RSS cuối tuần)...")
    news_items, sentiment_map = load_recent_news_and_sentiment()
    existing_urls = {normalize_url(x["url"]) for x in news_items if x.get("url")}
    rss_items = fetch_vn_weekend_rss(existing_urls)
    corpus = news_items + rss_items
    print(f"   Tổng cộng {len(corpus)} mục dữ liệu ({len(news_items)} từ news.json + {len(rss_items)} từ RSS cuối tuần).")

    if len(corpus) < 5:
        print("[FAIL] Không đủ dữ liệu đầu vào để lập báo cáo tuần. Giữ nguyên weekly.json cũ.")
        sys.exit(1)

    print("3. Đang lập kế hoạch 3 trụ cột VN + 4 thẻ Nhịp thở Dòng tiền + Kiểm chứng tuần trước...")
    try:
        plan_bundle = plan_vietnam_week(corpus, market_data, prev_digest, week_label)
    except QuotaCircuitBreaker as e:
        print(f"[CIRCUIT BREAKER] {e}. Dừng an toàn, giữ nguyên weekly.json cũ.")
        sys.exit(1)

    plans = plan_bundle["plans"]
    reports = []
    for idx, plan in enumerate(plans, 1):
        print(f"4.{idx} Đang nghiên cứu 2 bước cho trụ cột: {PILLAR_META[plan['pillar']]['label']}...")
        try:
            rep = build_single_report(plan, corpus, market_data, week_id, week_label)
            if rep.get("paragraphs") or rep.get("executiveSummary"):
                reports.append(rep)
                radar_note = f", Radar={len(rep['sectorRadar']['sectors'])} ngành ({rep['sectorRadar']['mode']})" if rep.get("sectorRadar") else ""
                print(f"   ✓ Hoàn tất: {rep['title']} ({len(rep['terms'])} thuật ngữ{radar_note})")
        except QuotaCircuitBreaker as e:
            print(f"   [CIRCUIT BREAKER] Ngắt mạch tại {plan['pillar']}: {e}")
            break
        except Exception as e:
            print(f"   [WARN] Lỗi khi tạo báo cáo {plan['pillar']}: {e}")
            continue

    if len(reports) < 2:
        print(f"[FAIL] Chỉ tạo được {len(reports)} báo cáo (< 2). Giữ nguyên weekly.json cũ để bảo toàn dữ liệu.")
        sys.exit(1)

    old_weeks = [w for w in existing.get("weeks", []) if w.get("weekId") != week_id]

    market_charts = {}
    if market_data.get("vnindex") and market_data["vnindex"].get("chart"):
        market_charts["vnindex"] = market_data["vnindex"]

    new_week_entry = {
        "schemaVersion": 2,
        "weekId": week_id,
        "label": week_label,
        "publishedAt": now_vn.strftime("%Y-%m-%d"),
        "generatedAt": now_vn.strftime("%Y-%m-%d %H:%M ICT"),
        "postMortem": plan_bundle.get("postMortem"),
        "marketPulse": plan_bundle.get("marketPulse") or [],
        "marketCharts": market_charts,
        "sentimentMap": sentiment_map,
        "reports": reports,
    }

    all_weeks = [new_week_entry] + old_weeks
    all_weeks = all_weeks[:MAX_WEEKS_HISTORY]

    output = {
        "updatedAt": now_vn.strftime("%Y-%m-%d %H:%M ICT"),
        "weeks": all_weeks,
    }

    with open(WEEKLY_PATH, "w", encoding="utf-8") as f:
        json.dump(output, f, ensure_ascii=False, indent=2)

    print(
        f"Hoàn tất! Đã xuất bản {len(reports)} báo cáo thị trường Việt Nam cho {week_label} "
        f"(dùng {GEMINI_CALL_COUNT}/{MAX_GEMINI_CALLS} lượt gọi Gemini miễn phí). "
        f"Tổng cộng đang lưu {len(all_weeks)} tuần tại weekly.json."
    )


if __name__ == "__main__":
    main()
