import os
import re
import csv
import sys
import json
import time
import hashlib
from io import StringIO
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
MAX_GEMINI_CALLS = 12      # Trần cứng số lượt gọi Gemini mỗi tuần (bình thường dùng 7–9 lượt)
CALL_SLEEP_SEC = 16        # Nghỉ giữa các lượt gọi để tôn trọng hạn mức RPM gói Free Tier
MAX_WEEKS_HISTORY = 52     # Giữ tối đa 52 tuần (1 năm) để tra cứu và so sánh

GEMINI_CALL_COUNT = 0
CANDIDATE_MODELS = None
WORKING_ENDPOINT = None

# Ưu tiên gọi thẳng bản Flash ổn định, loại trừ dòng omni/experimental gây lỗi 429 chậm
PREFERRED_MODELS = [
    "gemini-flash-latest",
    "gemini-flash-lite-latest",
]

# RSS cuối tuần bổ sung phủ Global Macro, Vàng/Bạc/Dầu/Hàng hóa/Dòng vốn & Việt Nam
WEEKEND_RSS_FEEDS = [
    {"name": "VnExpress Kinh doanh", "url": "https://vnexpress.net/rss/kinh-doanh.rss", "group": "vietnam"},
    {"name": "CafeF Chứng khoán", "url": "https://cafef.vn/thi-truong-chung-khoan.rss", "group": "vietnam"},
    {"name": "CafeF Tài chính - Ngân hàng", "url": "https://cafef.vn/tai-chinh-ngan-hang.rss", "group": "vietnam"},
    {"name": "CafeF Bất động sản", "url": "https://cafef.vn/bat-dong-san.rss", "group": "vietnam"},
    {"name": "Vietstock Cổ phiếu", "url": "https://vietstock.vn/830/chung-khoan/co-phieu.rss", "group": "vietnam"},
    {"name": "CNBC Economy", "url": "https://search.cnbc.com/rs/search/combinedcms/view.xml?partnerId=wrss01&id=20910258", "group": "global_macro"},
    {"name": "CNBC Finance", "url": "https://search.cnbc.com/rs/search/combinedcms/view.xml?partnerId=wrss01&id=10000664", "group": "global_markets"},
    {"name": "CNBC World Economy", "url": "https://search.cnbc.com/rs/search/combinedcms/view.xml?partnerId=wrss01&id=100727362", "group": "global_macro"},
    {"name": "CNBC Energy & Commodities", "url": "https://search.cnbc.com/rs/search/combinedcms/view.xml?partnerId=wrss01&id=19836768", "group": "global_markets"},
]

# Nguồn số liệu vĩ mô & hàng hóa công khai miễn phí 100% từ FRED (không cần API key)
FRED_SERIES = [
    {"id": "DCOILWTICO", "label": "Dầu thô WTI", "unit": "USD/thùng", "group": "global_markets"},
    {"id": "DCOILBRENTEU", "label": "Dầu thô Brent", "unit": "USD/thùng", "group": "global_markets"},
    {"id": "DGS10", "label": "Lợi suất TPCP Mỹ 10Y", "unit": "%", "group": "global_macro"},
    {"id": "DGS2", "label": "Lợi suất TPCP Mỹ 2Y", "unit": "%", "group": "global_macro"},
    {"id": "DTWEXBGS", "label": "Chỉ số USD (Broad)", "unit": "điểm", "group": "global_markets"},
]

PILLAR_META = {
    "global_macro": {
        "label": "Global Macro",
        "scope": "Kinh tế vĩ mô toàn cầu, chính sách tiền tệ (Fed, ECB, Trung Quốc), lạm phát, lãi suất, tăng trưởng, địa chính trị và thương mại quốc tế.",
        "category": "macro",
    },
    "global_markets": {
        "label": "Hàng hóa & Dòng vốn",
        "scope": "GIỚI HẠN CHẶT vào giá vàng, bạc, xăng dầu, hàng hóa cơ bản và dòng vốn quốc tế (không lan man sang phân tích từng mã cổ phiếu Mỹ riêng lẻ trừ khi liên quan trực tiếp đến dòng vốn/hàng hóa).",
        "category": "macro",
    },
    "vietnam": {
        "label": "Vietnam Financial Intelligence",
        "scope": "Kinh tế Việt Nam, ngân hàng, chính sách tiền tệ & tài khóa, tỷ giá, chứng khoán, bất động sản và các yếu tố nội ngoại tác động đến nền kinh tế Việt Nam.",
        "category": "finance",
    },
    "special": {
        "label": "Special Research",
        "scope": "Chuyên đề nghiên cứu sâu nhất tuần dựa trên một nút thắt, xu hướng cấu trúc hoặc biến cố nổi bật nhất có giá trị chiến lược.",
        "category": "finance",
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


class QuotaCircuitBreaker(RuntimeError):
    """Ngắt mạch khi chạm trần hạn mức gọi miễn phí hoặc 429 lặp lại."""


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
    """Ưu tiên gemini-flash-latest -> gemini-flash-lite-latest -> các model flash không phải omni."""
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
                wait_sec = 20 * (attempt + 1)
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
        raise QuotaCircuitBreaker(f"Đã chạm trần an toàn {MAX_GEMINI_CALLS} lượt gọi Gemini trong phiên này.")

    if GEMINI_CALL_COUNT > 0:
        time.sleep(CALL_SLEEP_SEC)

    GEMINI_CALL_COUNT += 1
    print(f"   [Gemini Call #{GEMINI_CALL_COUNT}/{MAX_GEMINI_CALLS}]")

    if WORKING_ENDPOINT is not None:
        api_ver, model_name = WORKING_ENDPOINT
        try:
            return _post_gemini(api_ver, model_name, prompt, temperature, max_tokens)
        except Exception as e:
            print(f"   [WARN] Model {model_name} gặp lỗi ({e}), thử chuyển model dự phòng...")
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
# STAGE 1: FREE MULTI-SOURCE DATA GATHERING
# ==========================================================
def fetch_fred_snapshot() -> list:
    """Kéo chuỗi số liệu CSV công khai miễn phí từ FRED (không cần API key)."""
    snapshot = []
    headers = {"User-Agent": "Mozilla/5.0 (compatible; FinMacroWeeklyBot/1.0)"}

    for item in FRED_SERIES:
        url = f"https://fred.stlouisfed.org/graph/fredgraph.csv?id={item['id']}"
        try:
            resp = requests.get(url, headers=headers, timeout=20)
            resp.raise_for_status()
            rows = []
            reader = csv.reader(StringIO(resp.text))
            next(reader, None)  # skip header
            for row in reader:
                if len(row) >= 2 and row[1] not in ("", "."):
                    try:
                        rows.append((row[0].strip(), float(row[1].strip())))
                    except ValueError:
                        continue
            if not rows:
                continue

            latest_date, latest_val = rows[-1]
            prev_week_idx = max(0, len(rows) - 6)
            prev_month_idx = max(0, len(rows) - 22)
            prev_week_date, prev_week_val = rows[prev_week_idx]
            _, prev_month_val = rows[prev_month_idx]

            delta_w = latest_val - prev_week_val
            pct_w = (delta_w / prev_week_val * 100.0) if prev_week_val else 0.0
            delta_m = latest_val - prev_month_val

            if item["unit"] == "%":
                change_str = f"{delta_w:+.2f} đpt (1 tuần)"
            else:
                change_str = f"{pct_w:+.2f}% (1 tuần)"

            snapshot.append({
                "id": item["id"],
                "label": item["label"],
                "value": f"{latest_val:.2f} {item['unit']}",
                "rawValue": round(latest_val, 3),
                "changeWeek": change_str,
                "deltaMonth": round(delta_m, 3),
                "asOf": latest_date,
                "compareDate": prev_week_date,
                "source": "FRED (Federal Reserve Economic Data)",
                "url": f"https://fred.stlouisfed.org/series/{item['id']}",
                "group": item["group"],
            })
        except Exception as e:
            print(f"   [WARN] Bỏ qua chuỗi FRED {item['id']}: {e}")

    return snapshot


def load_recent_news_items() -> list:
    """Đọc toàn bộ bài Briefing 7 ngày gần nhất từ news.json."""
    if not os.path.exists(NEWS_PATH):
        return []
    try:
        with open(NEWS_PATH, "r", encoding="utf-8") as f:
            data = json.load(f)
    except Exception as e:
        print(f"   [WARN] Không đọc được news.json: {e}")
        return []

    cutoff = (datetime.now(VN_TZ) - timedelta(days=8)).date()
    items = []
    for art in data.get("articles", []):
        pub = (art.get("publishedAt") or "")[:10]
        try:
            if pub and datetime.strptime(pub, "%Y-%m-%d").date() < cutoff:
                continue
        except ValueError:
            pass

        highlights = "; ".join((art.get("highlights") or [])[:3])
        items.append({
            "origin": "news_json",
            "category": art.get("category", "finance"),
            "source": art.get("source", "Tổng hợp"),
            "publishedAt": pub or datetime.now(VN_TZ).strftime("%Y-%m-%d"),
            "title": art.get("title", "").strip(),
            "summary": (art.get("summary") or "").strip()[:350],
            "highlights": highlights[:350],
            "url": (art.get("url") or "").strip(),
        })
    return items


def fetch_weekend_rss_items(existing_urls: set) -> list:
    """Quét bổ sung RSS cuối tuần (tự bỏ qua nguồn lỗi/chặn)."""
    items = []
    seen = set(existing_urls)
    headers = {"User-Agent": "Mozilla/5.0 (compatible; FinMacroWeeklyBot/1.0)"}
    today_str = datetime.now(VN_TZ).strftime("%Y-%m-%d")

    for feed_info in WEEKEND_RSS_FEEDS:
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
                    "url": link,
                })
        except Exception as e:
            print(f"   [WARN] Bỏ qua RSS {feed_info['name']}: {e}")

    return items


# ==========================================================
# STAGE 2: EDITORIAL PLANNER (3 OR 4 REPORTS)
# ==========================================================
def plan_weekly_reports(corpus: list, fred_snapshot: list, week_label: str) -> list:
    compact_corpus = [
        {
            "idx": i,
            "date": item["publishedAt"],
            "source": item["source"],
            "cat": item["category"],
            "title": item["title"],
            "brief": (item["summary"] + (" | " + item["highlights"] if item["highlights"] else ""))[:260],
        }
        for i, item in enumerate(corpus[:110])
    ]

    prompt = f"""Bạn là Tổng biên tập Weekly Intelligence của FinMacro Daily cho kỳ {week_label}.
Dưới đây là toàn bộ dữ liệu thực tế thu thập trong tuần:

1. SỐ LIỆU THỊ TRƯỜNG TỪ FRED:
{json.dumps(fred_snapshot, ensure_ascii=False, indent=2)}

2. KHO TIN TỨC TRONG TUẦN ({len(compact_corpus)} mục):
{json.dumps(compact_corpus, ensure_ascii=False, indent=2)}

NHIỆM VỤ:
Lập kế hoạch xuất bản 3 hoặc 4 báo cáo phân tích chuyên sâu cho sáng Thứ Hai theo đúng 4 trụ cột đã chốt:
1. "global_macro": Global Macro (kinh tế vĩ mô toàn cầu, Fed, ECB, Trung Quốc, lạm phát, lãi suất, tăng trưởng, địa chính trị, thương mại quốc tế).
2. "global_markets": Hàng hóa & Dòng vốn — CHỈ tập trung vào vàng, bạc, xăng dầu, hàng hóa cơ bản và dòng vốn quốc tế.
3. "vietnam": Vietnam Financial Intelligence (kinh tế Việt Nam, ngân hàng, chính sách tiền tệ/tài khóa, chứng khoán, bất động sản).
4. "special": Special Research — CHỈ đưa vào nếu tuần này thực sự có một biến cố lớn, nút thắt chính sách hoặc xu hướng cấu trúc đủ tầm làm nghiên cứu chuyên đề riêng (không trùng lặp nội dung với 3 báo cáo trên). Nếu dữ liệu tuần chưa đủ mạnh, hãy đặt "include": false để chỉ xuất bản 3 báo cáo chất lượng cao.

Với mỗi báo cáo được chọn, chỉ định danh sách "evidence_indices" (từ 4 đến 14 chỉ số idx liên quan trực tiếp nhất trong kho tin).

TRẢ VỀ DUY NHẤT 1 ĐỐI TƯỢNG JSON:
{{
  "plans": [
    {{
      "pillar": "global_macro",
      "include": true,
      "angle": "Góc nhìn và luận điểm nghiên cứu sắc nét cho báo cáo này",
      "evidence_indices": [0, 2, 5]
    }},
    {{
      "pillar": "global_markets",
      "include": true,
      "angle": "...",
      "evidence_indices": [1, 4, 8]
    }},
    {{
      "pillar": "vietnam",
      "include": true,
      "angle": "...",
      "evidence_indices": [3, 6, 9]
    }},
    {{
      "pillar": "special",
      "include": true,
      "angle": "Chủ đề chuyên sâu nổi bật nhất tuần (hoặc để trống nếu include=false)",
      "evidence_indices": [7, 10]
    }}
  ]
}}
"""
    res = call_gemini_json(prompt, temperature=0.15, max_tokens=2048)
    raw_plans = res.get("plans", []) if isinstance(res, dict) else []

    valid_plans = []
    seen_pillars = set()
    for p in raw_plans:
        if not isinstance(p, dict):
            continue
        pillar = p.get("pillar", "")
        if pillar not in PILLAR_META or pillar in seen_pillars:
            continue
        if not p.get("include", True):
            print(f"   [PLAN] Bỏ qua trụ cột '{pillar}' tuần này để giữ chất lượng cao.")
            continue
        seen_pillars.add(pillar)
        indices = [
            idx for idx in (p.get("evidence_indices") or [])
            if isinstance(idx, int) and 0 <= idx < len(corpus)
        ][:14]
        valid_plans.append({
            "pillar": pillar,
            "angle": (p.get("angle") or "").strip(),
            "evidence_indices": indices,
        })

    return valid_plans


# ==========================================================
# STAGE 3: TWO-STEP REASONING CHAIN PER REPORT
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


def build_single_report(plan: dict, corpus: list, fred_snapshot: list, week_id: str, week_label: str) -> dict:
    pillar = plan["pillar"]
    meta = PILLAR_META[pillar]
    angle = plan["angle"]

    evidence_items = [corpus[i] for i in plan["evidence_indices"]]
    if not evidence_items:
        # Fallback chọn theo nhóm nếu planner để trống
        evidence_items = [c for c in corpus if c["category"] in (meta["category"], pillar)][:8]
    if not evidence_items:
        evidence_items = corpus[:8]

    # ---------- STEP 3A: EVIDENCE DOSSIER & CROSS-VERIFICATION ----------
    step1_prompt = f"""Bạn là chuyên gia kiểm chứng dữ liệu tài chính (Fact & Evidence Verifier) của FinMacro Daily.
Kỳ báo cáo: {week_label}
Trụ cột: {meta['label']}
Phạm vi bắt buộc: {meta['scope']}
Hướng phân tích dự kiến: {angle}

SỐ LIỆU CÔNG KHAI TỪ FRED:
{json.dumps(fred_snapshot, ensure_ascii=False, indent=2)}

DỮ LIỆU TIN TỨC ĐƯỢC CUNG CẤP:
{json.dumps(evidence_items, ensure_ascii=False, indent=2)}

NHIỆM VỤ BƯỚC 1 (LẬP HỒ SƠ DỮ KIỆN & KIỂM CHỨNG):
1. Rút trích các DỮ KIỆN ĐÃ XÁC NHẬN (số liệu cụ thể, quyết định chính sách, mốc thời gian, nguồn công bố chính xác). TUYỆT ĐỐI KHÔNG tự bịa thêm con số ngoài dữ liệu trên.
2. Tách bạch rõ đâu là DỮ KIỆN CỨNG và đâu là NHẬN ĐỊNH / KỲ VỌNG của thị trường.
3. Chỉ ra các mối liên kết nhân quả giữa các sự kiện (ví dụ: lợi suất trái phiếu Mỹ -> USD -> tỷ giá/dòng vốn -> thanh khoản/chứng khoán).
4. Tìm ra ít nhất 2 điểm mâu thuẫn, lỗ hổng dữ liệu hoặc giả định dễ gãy để phục vụ phần Phản biện ở Bước 2.

TRẢ VỀ DUY NHẤT 1 ĐỐI TƯỢNG JSON:
{{
  "verified_facts": [
    "Dữ kiện cụ thể kèm số liệu, thời điểm và nguồn (VD: Dầu WTI đạt X USD/thùng ngày ..., theo FRED)"
  ],
  "market_expectations": [
    "Nhận định hoặc kỳ vọng thị trường (ghi rõ là nhận định, không phải dữ kiện cứng)"
  ],
  "causal_links": [
    "Cơ chế kết nối biến số A -> B -> C"
  ],
  "contradictions_and_blindspots": [
    "Điểm mâu thuẫn giữa các nguồn hoặc rủi ro dữ liệu chưa đủ chứng minh"
  ],
  "key_metrics": [
    {{"label": "Tên chỉ số/biến số", "value": "Giá trị thực tế", "change": "Biến động", "note": "Nguồn / ngày"}}
  ]
}}
"""
    dossier = call_gemini_json(step1_prompt, temperature=0.15, max_tokens=3072)

    # ---------- STEP 3B: DEEP ANALYTICAL REPORT, COUNTER-ARGUMENT & SCENARIOS ----------
    step2_prompt = f"""Bạn là Chuyên gia Phân tích Chiến lược (Weekly Economic & Financial Intelligence Analyst) của FinMacro Daily.
Độc giả mục tiêu: Người đã có kiến thức tài chính, nhà đầu tư và người làm trong ngành cần góc nhìn chiến lược — nhưng vẫn phải giải thích rõ cơ chế kinh tế và thuật ngữ ngay trong mạch phân tích.

Kỳ báo cáo: {week_label}
Trụ cột: {meta['label']}
Phạm vi bắt buộc: {meta['scope']}
Hướng phân tích: {angle}

HỒ SƠ DỮ KIỆN ĐÃ KIỂM CHỨNG TỪ BƯỚC 1 (CHỈ SỬ DỤNG SỐ LIỆU TRONG HỒ SƠ NÀY, CẤM BỊA SỐ LIỆU MỚI):
{json.dumps(dossier, ensure_ascii=False, indent=2)}

NHIỆM VỤ BƯỚC 2 (VIẾT BÁO CÁO PHÂN TÍCH ĐỘC LẬP):
- KHÔNG viết kiểu tóm tắt tin tức dài dòng; hãy kết nối chuỗi nhân quả, đặt câu hỏi phản biện và đưa ra chỉ báo hành động cụ thể.
- KHÔNG đưa khuyến nghị mua/bán một mã cổ phiếu cụ thể; tập trung vào cơ chế thị trường, định giá, dòng tiền và quản trị rủi ro.
- Mảng "paragraphs" BẮT BUỘC dùng đúng 5 tiêu đề cấp 2 sau (mỗi phần 2–3 đoạn sắc nét, chặt chẽ, sâu sắc):
  1. "## 1. Tóm tắt điều hành & Luận điểm trung tâm"
  2. "## 2. Phân tích cơ chế & Kết nối biến số"
  3. "## 3. Góc nhìn phản biện & Điều gì có thể làm sai nhận định?"
  4. "## 4. Rủi ro & Cơ hội đáng chú ý"
  5. "## 5. Kịch bản ngắn – trung – dài hạn & Chỉ báo cần theo dõi"
- Trích xuất 2 đến tối đa 4 thuật ngữ CHUYÊN SÂU xuất hiện chính xác trong "paragraphs" (cấm từ phổ thông cả tiếng Việt và tiếng Anh; tên thuật ngữ tối đa 5 từ; phần meaning không lặp nguyên văn tên thuật ngữ).

TRẢ VỀ DUY NHẤT 1 ĐỐI TƯỢNG JSON:
{{
  "title": "Tiêu đề báo cáo phân tích sắc nét, giàu tính chiến lược (tiếng Việt)",
  "subtitle": "1 câu phụ đề nêu thẳng trục vấn đề chính của báo cáo",
  "impact": "positive | negative | neutral",
  "confidence": "Cao | Trung bình",
  "executiveSummary": "Tóm tắt điều hành 2–3 câu cô đọng luận điểm cốt lõi và hàm ý chính",
  "paragraphs": [
    "## 1. Tóm tắt điều hành & Luận điểm trung tâm",
    "Đoạn văn...",
    "## 2. Phân tích cơ chế & Kết nối biến số",
    "Đoạn văn...",
    "## 3. Góc nhìn phản biện & Điều gì có thể làm sai nhận định?",
    "Đoạn văn...",
    "## 4. Rủi ro & Cơ hội đáng chú ý",
    "Đoạn văn...",
    "## 5. Kịch bản ngắn – trung – dài hạn & Chỉ báo cần theo dõi",
    "Đoạn văn..."
  ],
  "terms": [
    {{
      "term": "Thuật ngữ chuyên sâu xuất hiện chính xác trong paragraphs",
      "meaning": "Giải thích bản chất rõ ràng (1–2 câu, hạn chế lặp lại tên từ)",
      "context": "Ý nghĩa trong bối cảnh báo cáo tuần này (1 câu)",
      "quiz": {{
        "question": "Câu hỏi trắc nghiệm thực chiến?",
        "options": ["A", "B", "C", "D"],
        "correctIndex": 0,
        "explanation": "Giải thích ngắn gọn tại sao đúng."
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

    confidence = written.get("confidence", "Trung bình")
    if confidence not in ("Cao", "Trung bình"):
        confidence = "Trung bình"

    # Danh sách nguồn tham chiếu thực tế đã dùng
    sources = []
    seen_src_urls = set()
    for ev in evidence_items[:10]:
        u = ev.get("url", "")
        if u and u not in seen_src_urls:
            seen_src_urls.add(u)
            sources.append({
                "name": ev.get("source", "Nguồn tin"),
                "title": ev.get("title", ""),
                "url": u,
            })
    if pillar in ("global_macro", "global_markets"):
        for f_item in fred_snapshot:
            if f_item.get("group") == pillar or pillar == "global_macro":
                sources.append({
                    "name": "FRED",
                    "title": f"{f_item['label']} ({f_item['value']}, ngày {f_item['asOf']})",
                    "url": f_item["url"],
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
        str(x).strip() for x in (dossier.get("verified_facts") or [])[:6]
        if str(x).strip()
    ]

    rep_id = "wk_" + hashlib.md5(f"{week_id}_{pillar}".encode("utf-8")).hexdigest()[:10]
    return {
        "id": rep_id,
        "pillar": pillar,
        "pillarLabel": meta["label"],
        "category": meta["category"],
        "title": str(written.get("title") or f"Báo cáo {meta['label']} — {week_label}").strip(),
        "subtitle": str(written.get("subtitle") or "").strip(),
        "impact": impact,
        "confidence": confidence,
        "executiveSummary": str(written.get("executiveSummary") or "").strip(),
        "keyMetrics": key_metrics,
        "verifiedFacts": verified_facts,
        "paragraphs": [str(p).strip() for p in (written.get("paragraphs") or []) if str(p).strip()],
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
    print(f"=== FinMacro Weekly Intelligence Agent — {week_label} ===")

    print("1. Đang tải số liệu vĩ mô & hàng hóa công khai miễn phí từ FRED...")
    fred_snapshot = fetch_fred_snapshot()
    print(f"   Thu được {len(fred_snapshot)} chỉ báo FRED.")

    print("2. Đang tổng hợp kho tin 7 ngày từ news.json và RSS cuối tuần...")
    news_items = load_recent_news_items()
    existing_urls = {normalize_url(x["url"]) for x in news_items if x.get("url")}
    rss_items = fetch_weekend_rss_items(existing_urls)
    corpus = news_items + rss_items
    print(f"   Tổng cộng {len(corpus)} mục dữ liệu ({len(news_items)} từ news.json + {len(rss_items)} từ RSS cuối tuần).")

    if len(corpus) < 5:
        print("[FAIL] Không đủ dữ liệu đầu vào để lập báo cáo tuần. Giữ nguyên weekly.json cũ.")
        sys.exit(1)

    print("3. Đang lập kế hoạch biên tập & sàng lọc 3–4 trụ cột...")
    try:
        plans = plan_weekly_reports(corpus, fred_snapshot, week_label)
    except QuotaCircuitBreaker as e:
        print(f"[CIRCUIT BREAKER] {e}. Dừng an toàn, giữ nguyên weekly.json cũ.")
        sys.exit(1)

    print(f"   Kế hoạch tuần này gồm {len(plans)} báo cáo: {[p['pillar'] for p in plans]}")

    reports = []
    for idx, plan in enumerate(plans, 1):
        print(f"4.{idx} Đang nghiên cứu 2 bước cho trụ cột: {PILLAR_META[plan['pillar']]['label']}...")
        try:
            rep = build_single_report(plan, corpus, fred_snapshot, week_id, week_label)
            if rep.get("paragraphs"):
                reports.append(rep)
                print(f"   ✓ Hoàn tất: {rep['title']} ({len(rep['terms'])} thuật ngữ)")
        except QuotaCircuitBreaker as e:
            print(f"   [CIRCUIT BREAKER] Ngắt mạch tại {plan['pillar']}: {e}")
            break
        except Exception as e:
            print(f"   [WARN] Lỗi khi tạo báo cáo {plan['pillar']}: {e}")
            continue

    if len(reports) < 2:
        print(f"[FAIL] Chỉ tạo được {len(reports)} báo cáo (< 2). Giữ nguyên weekly.json cũ để bảo toàn dữ liệu.")
        sys.exit(1)

    existing = load_existing_weekly()
    old_weeks = [w for w in existing.get("weeks", []) if w.get("weekId") != week_id]

    new_week_entry = {
        "weekId": week_id,
        "label": week_label,
        "publishedAt": now_vn.strftime("%Y-%m-%d"),
        "generatedAt": now_vn.strftime("%Y-%m-%d %H:%M ICT"),
        "macroSnapshot": fred_snapshot,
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
        f"Hoàn tất! Đã xuất bản {len(reports)} báo cáo cho {week_label} "
        f"(dùng {GEMINI_CALL_COUNT}/{MAX_GEMINI_CALLS} lượt gọi Gemini miễn phí). "
        f"Đang lưu trữ tổng cộng {len(all_weeks)} tuần tại weekly.json."
    )


if __name__ == "__main__":
    main()
