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
DATA_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "news.json")
GEMINI_API_KEY = os.environ.get("GEMINI_API_KEY", "").strip()

CANDIDATE_MODELS = None
WORKING_ENDPOINT = None  # tuple (api_version, model_name)

# Danh sách nguồn RSS uy tín (trong nước & quốc tế)
RSS_FEEDS = [
    {"name": "VnExpress Kinh doanh", "url": "https://vnexpress.net/rss/kinh-doanh.rss", "default_cat": "finance"},
    {"name": "CafeF Chứng khoán", "url": "https://cafef.vn/thi-truong-chung-khoan.rss", "default_cat": "stocks"},
    {"name": "CafeF Tài chính - Ngân hàng", "url": "https://cafef.vn/tai-chinh-ngan-hang.rss", "default_cat": "banking"},
    {"name": "CafeF Bất động sản", "url": "https://cafef.vn/bat-dong-san.rss", "default_cat": "realestate"},
    {"name": "Vietstock Cổ phiếu", "url": "https://vietstock.vn/830/chung-khoan/co-phieu.rss", "default_cat": "stocks"},
    {"name": "CNBC Economy", "url": "https://search.cnbc.com/rs/search/combinedcms/view.xml?partnerId=wrss01&id=20910258", "default_cat": "macro"},
    {"name": "CNBC Finance", "url": "https://search.cnbc.com/rs/search/combinedcms/view.xml?partnerId=wrss01&id=10000664", "default_cat": "macro"},
]

MAX_ENTRIES_PER_FEED = 10
MAX_ARTICLES_PER_RUN = 6  # Chốt trần 5-6 tin quan trọng nhất mỗi khung giờ (~12-15 tin/ngày)
BATCH_SIZE = 3            # 3 bài/lô để tránh bị cắt ngang output token
BATCH_SLEEP_SEC = 8       # Nghỉ 8 giây giữa các lô để tránh chạm giới hạn 429 gói miễn phí
RETENTION_DAYS = 7

# Danh sách từ phổ thông bị loại trừ khỏi Sổ tay Thuật ngữ
BANNED_BASIC_TERMS = {
    # Tiếng Việt phổ thông
    "cổ phiếu", "trái phiếu", "lợi nhuận", "doanh thu", "lãi suất", "lạm phát",
    "ngân hàng", "bất động sản", "tỷ giá", "chứng khoán", "đầu tư", "thị trường",
    "kinh tế", "tín dụng", "thanh khoản", "xuất khẩu", "nhập khẩu", "vốn hóa",
    "cổ tức", "nhà đầu tư", "doanh nghiệp", "tiền gửi", "cho vay", "nợ",
    "giá vàng", "giá dầu", "chính phủ", "thuế", "gdp", "cpi", "fed", "nhnn",
    "tăng trưởng", "suy thoái", "khối ngoại", "sàn chứng khoán", "chỉ số",
    "vốn điều lệ", "tài sản", "nguồn cung", "nhu cầu", "dòng tiền", "chi phí",
    "rủi ro", "lãi vay", "huy động vốn", "tài chính", "kinh doanh",
    # Tiếng Anh phổ thông (lọc nguồn CNBC / quốc tế)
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
    "rate cut", "rate hike"
}


def normalize_url(url: str) -> str:
    if not url:
        return ""
    parts = urlsplit(url.strip())
    return urlunsplit((parts.scheme, parts.netloc, parts.path.rstrip("/"), "", ""))


def normalize_title(title: str) -> str:
    return re.sub(r"\s+", " ", (title or "").strip().lower())


def strip_html(text: str) -> str:
    if not text:
        return ""
    clean = re.sub(r"<[^>]+>", " ", text)
    clean = re.sub(r"\s+", " ", clean).strip()
    return clean


def extract_rss_image(entry) -> str:
    """Chỉ lấy ảnh đính kèm sẵn trong thẻ RSS (an toàn, không cào trang gốc)."""
    # 1. media:content hoặc media:thumbnail
    for key in ("media_content", "media_thumbnail"):
        media = entry.get(key)
        if isinstance(media, list) and media:
            url = media[0].get("url", "").strip()
            if url.startswith("http"):
                return url

    # 2. enclosures
    enclosures = entry.get("enclosures") or []
    for enc in enclosures:
        href = (enc.get("href") or enc.get("url") or "").strip()
        enc_type = (enc.get("type") or "").lower()
        if href.startswith("http") and (enc_type.startswith("image/") or re.search(r"\.(jpg|jpeg|png|webp)(\?|$)", href, re.I)):
            return href

    # 3. <img src="..."> bên trong summary/description
    raw_html = (entry.get("summary", "") or "") + " " + (entry.get("description", "") or "")
    m = re.search(r'<img[^>]+src=["\'](https?://[^"\']+)["\']', raw_html, re.I)
    if m:
        img_url = m.group(1).strip()
        if not any(bad in img_url.lower() for bad in ("pixel", "tracker", "1x1", "spacer", "icon")):
            return img_url

    return ""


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
    """Lấy danh sách các model Gemini hỗ trợ generateContent, ưu tiên bản Flash mới nhất."""
    global CANDIDATE_MODELS
    if CANDIDATE_MODELS is not None:
        return CANDIDATE_MODELS
    if not GEMINI_API_KEY:
        raise RuntimeError("Thiếu biến môi trường GEMINI_API_KEY. Hãy thêm vào GitHub Secrets.")

    url = f"https://generativelanguage.googleapis.com/v1beta/models?key={GEMINI_API_KEY}"
    resp = requests.get(url, timeout=30)
    resp.raise_for_status()
    models = resp.json().get("models", [])

    excluded = (
    "omni", "tts", "audio", "image", "vision", "embedding",
    "robotics", "computer-use", "live", "gemma", "learnlm"
    )
    available = []
    for m in models:
        methods = m.get("supportedGenerationMethods", [])
        if "generateContent" in methods:
            name = m.get("name", "").replace("models/", "")
            low = name.lower()
            if "gemini" in low and not any(x in low for x in excluded):
                available.append(name)

    flash_models = sorted([m for m in available if "flash" in m.lower()], reverse=True)
    other_models = sorted([m for m in available if "flash" not in m.lower()], reverse=True)

    ordered = flash_models + other_models
    print(f"   Các model Gemini khả dụng ({len(ordered)}): {', '.join(ordered[:10])}")
    CANDIDATE_MODELS = ordered
    return CANDIDATE_MODELS


def load_existing_data() -> dict:
    if os.path.exists(DATA_PATH):
        with open(DATA_PATH, "r", encoding="utf-8") as f:
            return json.load(f)
    return {"updatedAt": "", "articles": []}


def fetch_rss_candidates(existing_urls: set, existing_titles: set) -> list:
    candidates = []
    seen_urls = set()
    seen_titles = set()
    headers = {"User-Agent": "Mozilla/5.0 (compatible; FinMacroBot/4.0)"}

    for feed_info in RSS_FEEDS:
        try:
            resp = requests.get(feed_info["url"], headers=headers, timeout=15)
            resp.raise_for_status()
            parsed = feedparser.parse(resp.content)
            for entry in parsed.entries[:MAX_ENTRIES_PER_FEED]:
                link = entry.get("link", "").strip()
                norm_link = normalize_url(link)
                title = strip_html(entry.get("title", ""))
                norm_t = normalize_title(title)
                summary = strip_html(entry.get("summary", "") or entry.get("description", ""))
                if not link or not title:
                    continue
                if norm_link in existing_urls or norm_link in seen_urls:
                    continue
                if norm_t in existing_titles or norm_t in seen_titles:
                    continue
                seen_urls.add(norm_link)
                seen_titles.add(norm_t)
                candidates.append({
                    "title": title,
                    "summary": summary[:700],
                    "url": link,
                    "image": extract_rss_image(entry),
                    "source": feed_info["name"],
                    "default_cat": feed_info["default_cat"],
                })
        except Exception as e:
            print(f"[WARN] Không thể đọc RSS {feed_info['name']}: {e}")

    return candidates


def _post_gemini(api_ver: str, model_name: str, prompt: str, temperature: float):
    endpoint = f"https://generativelanguage.googleapis.com/{api_ver}/models/{model_name}:generateContent?key={GEMINI_API_KEY}"
    gen_config = {
        "temperature": temperature,
        "maxOutputTokens": 8192,
    }
    if api_ver == "v1beta":
        gen_config["responseMimeType"] = "application/json"

    payload = {
        "contents": [{"parts": [{"text": prompt}]}],
        "generationConfig": gen_config,
    }

    for attempt in range(3):
        resp = requests.post(endpoint, json=payload, timeout=120)
        if resp.status_code == 429 and attempt < 2:
            wait_sec = 20 * (attempt + 1)
            print(f"   [RATE LIMIT 429] {api_ver}/{model_name} — chờ {wait_sec}s rồi thử lại...")
            time.sleep(wait_sec)
            continue
        break

    if resp.status_code != 200:
        raise RuntimeError(f"HTTP {resp.status_code} ({api_ver}/{model_name}): {resp.text[:220]}")

    data = resp.json()
    raw_text = data["candidates"][0]["content"]["parts"][0]["text"]
    return extract_json_payload(raw_text)


def call_gemini_json(prompt: str, temperature: float = 0.2):
    global WORKING_ENDPOINT

    if WORKING_ENDPOINT is not None:
        api_ver, model_name = WORKING_ENDPOINT
        try:
            return _post_gemini(api_ver, model_name, prompt, temperature)
        except Exception as e:
            print(f"   [WARN] Model đang dùng {model_name} gặp lỗi, chuyển sang thử model khác: {e}")
            WORKING_ENDPOINT = None

    candidates = discover_candidate_models()
    last_error = None
    for model_name in candidates:
        for api_ver in ("v1beta", "v1"):
            try:
                result = _post_gemini(api_ver, model_name, prompt, temperature)
                WORKING_ENDPOINT = (api_ver, model_name)
                print(f"   ✓ Kết nối thành công với model: {model_name} ({api_ver})")
                return result
            except Exception as e:
                last_error = e
                print(f"   [SKIP] {api_ver}/{model_name} -> {e}")
                continue

    raise RuntimeError(f"Tất cả các model Gemini đều thất bại. Lỗi cuối: {last_error}")


def filter_top_volatile_candidates(candidates: list) -> list:
    """Bước 1: Xếp hạng mức độ tác động và chọn tối đa MAX_ARTICLES_PER_RUN (6) tin biến động nhất."""
    compact_list = [
        {"idx": i, "source": c["source"], "title": c["title"], "summary": c["summary"][:260]}
        for i, c in enumerate(candidates)
    ]

    prompt = f"""Bạn là chuyên gia phân tích thị trường tài chính. Dưới đây là danh sách các tin tức mới quét từ RSS:
{json.dumps(compact_list, ensure_ascii=False, indent=2)}

NHIỆM VỤ:
Hãy xếp hạng theo mức độ tác động thị trường và chọn ra TỐI ĐA {MAX_ARTICLES_PER_RUN} bài báo có yếu tố BIẾN ĐỘNG MẠNH hoặc TÁC ĐỘNG ĐÁNG KỂ nhất (nếu khung giờ này ít tin biến động, có thể chọn ít hơn {MAX_ARTICLES_PER_RUN} bài, không chọn cố cho đủ).

Tiêu chí ưu tiên cao:
- Biến động chỉ số chứng khoán, thanh khoản đột biến, khối ngoại mua/bán ròng mạnh, Call Margin, KQKD đột biến, M&A, phát hành/mua lại trái phiếu.
- Biến động lãi suất, tỷ giá, tín dụng, nợ xấu, điều hành của NHNN hoặc Fed/NHTW lớn.
- Biến động giá, nguồn cung, tỷ lệ hấp thụ, pháp lý hoặc hạ tầng lớn của bất động sản.
- Số liệu vĩ mô trọng yếu (lạm phát lõi PCE, PMI, giá vàng, giá dầu, chuỗi cung ứng).

LOẠI BỎ: tin PR doanh nghiệp, tin đời sống/tiêu dùng nhỏ lẻ, tin trùng nội dung giữa nhiều báo (chỉ giữ 1 bài đầy đủ nhất).

Trả về DUY NHẤT một đối tượng JSON:
{{"selected_indices": [0, 3, 5]}}
"""
    result = call_gemini_json(prompt, temperature=0.1)
    indices = result.get("selected_indices", []) if isinstance(result, dict) else []
    selected = []
    seen = set()
    for i in indices:
        if isinstance(i, int) and 0 <= i < len(candidates) and i not in seen:
            seen.add(i)
            selected.append(candidates[i])
        if len(selected) >= MAX_ARTICLES_PER_RUN:
            break
    return selected


def filter_terms_postprocess(terms: list) -> list:
    """Lọc hậu kỳ để loại bỏ từ quá phổ thông, cụm diễn giải quá dài hoặc rỗng."""
    cleaned = []
    seen = set()
    for t in (terms or []):
        if not isinstance(t, dict):
            continue
        term_name = (t.get("term") or "").strip()
        meaning = (t.get("meaning") or "").strip()
        if not term_name or len(term_name) < 2 or not meaning:
            continue
        # Loại bỏ các cụm diễn giải quá dài (> 6 từ hoặc > 45 ký tự) không phải tên thuật ngữ chuẩn
        if len(term_name.split()) > 6 or len(term_name) > 45:
            continue
        key = term_name.lower()
        if key in BANNED_BASIC_TERMS or key in seen:
            continue
        seen.add(key)
        cleaned.append(t)
    return cleaned[:3]


def process_batch_with_gemini(batch: list) -> list:
    """Bước 2: Viết Briefing thực chiến 30 giây + lọc 0-3 thuật ngữ chuyên sâu (cấm từ phổ thông)."""
    today_str = datetime.now(VN_TZ).strftime("%Y-%m-%d")
    url_to_image = {normalize_url(item["url"]): item.get("image", "") for item in batch}

    prompt = f"""Bạn là biên tập viên phân tích tài chính của FinMacro Daily. Hôm nay là ngày {today_str}.
Dưới đây là lô {len(batch)} tin biến động đã chọn lọc từ RSS (gồm cả tiếng Việt và tiếng Anh):
{json.dumps([{k: v for k, v in item.items() if k != "image"} for item in batch], ensure_ascii=False, indent=2)}

NHIỆM VỤ — VIẾT BRIEFING THỰC CHIẾN (đọc nhanh 30-45 giây, trung thực số liệu):
1. Xử lý TẤT CẢ {len(batch)} bài báo trên (không bỏ sót).
2. TUYỆT ĐỐI KHÔNG bịa đặt hoặc suy diễn thêm con số không có trong dữ liệu đầu vào. Giữ nguyên số liệu, tên tổ chức/doanh nghiệp từ tin gốc.
3. Cấu trúc mảng "paragraphs" cho mỗi bài gồm đúng 3 phần sắc nét, đi thẳng vào vấn đề (không viết lan man, sáo rỗng):
   - "## Diễn biến & Số liệu chính": 1 đoạn tóm lược rõ chuyện gì vừa xảy ra kèm các số liệu gốc quan trọng.
   - "## Tác động thực tế": 1 đoạn phân tích trực diện tin này ảnh hưởng thế nào đến dòng tiền, lãi suất, tỷ giá, định giá hoặc nhóm ngành/doanh nghiệp liên quan.
   - "## Điểm cần theo dõi tiếp": 1 đoạn ngắn (2-3 câu) chỉ ra biến số hoặc mốc sự kiện tiếp theo nhà đầu tư cần canh.
4. TRÍCH XUẤT THUẬT NGỮ CHUYÊN SÂU (từ 0 đến tối đa 3 từ/bài):
   - CHỈ chọn thuật ngữ kỹ thuật/chuyên ngành thực sự đáng học (ví dụ: NIM, CASA, WACC, Core PCE, DXY, OMO, Call Margin, Force Sell, EBITDA, P/E, P/B, tỷ lệ bao phủ nợ xấu, ân hạn nợ gốc, tỷ lệ hấp thụ, biên lợi nhuận gộp, đường cong lợi suất, lãi suất liên ngân hàng, trái phiếu chuyển đổi...).
   - CẤM TUYỆT ĐỐI các từ phổ thông cả tiếng Việt lẫn tiếng Anh: cổ phiếu, trái phiếu, lợi nhuận, doanh thu, lãi suất, lạm phát, ngân hàng, bất động sản, tỷ giá, chứng khoán, đầu tư, thị trường, kinh tế, tín dụng, thanh khoản, xuất khẩu, nhập khẩu, vốn hóa, cổ tức, nhà đầu tư, doanh nghiệp, GDP, CPI, Fed, NHNN, growth, exports, imports, inflation, stocks, bonds, revenue, profit, market, economy, tariff, trade, earnings, debt.
   - Tên thuật ngữ ("term") PHẢI ngắn gọn (tối đa 5 từ, dùng đúng thuật ngữ chuẩn như "Bid-Ask Spread", "NIM", "OMO"; KHÔNG viết cụm diễn giải dài kiểu "chênh lệch giữa giá mua và bán").
   - Phần "meaning" giải thích rõ bản chất và hạn chế lặp lại nguyên văn tên thuật ngữ để dùng tốt cho trò chơi Ghép cặp.
   - Nếu bài báo thuần tin tức và KHÔNG có thuật ngữ chuyên sâu nào, hãy trả về mảng "terms": [] (KHÔNG cố nhặt từ dễ cho đủ số lượng).
   - Mỗi thuật ngữ được chọn PHẢI xuất hiện chính xác trong "paragraphs", không chọn 2 từ lồng nhau.

TRẢ VỀ DUY NHẤT MỘT MẢNG JSON HỢP LỆ theo cấu trúc:
[
  {{
    "title": "Tiêu đề tiếng Việt ngắn gọn, sắc nét",
    "source": "Tên nguồn tin",
    "url": "Link gốc từ dữ liệu đầu vào",
    "category": "finance | banking | stocks | realestate | macro",
    "impact": "positive | negative | neutral",
    "publishedAt": "{today_str}",
    "summary": "Tóm tắt 1-2 câu sắc gọn nêu thẳng biến động cốt lõi",
    "highlights": [
      "Con số / sự kiện gốc quan trọng 1",
      "Con số / sự kiện gốc quan trọng 2",
      "Con số / sự kiện gốc quan trọng 3"
    ],
    "paragraphs": [
      "## Diễn biến & Số liệu chính",
      "Đoạn 1...",
      "## Tác động thực tế",
      "Đoạn 2...",
      "## Điểm cần theo dõi tiếp",
      "Đoạn 3..."
    ],
    "terms": [
      {{
        "term": "Thuật ngữ chuyên sâu xuất hiện chính xác trong paragraphs",
        "meaning": "Giải thích bản chất súc tích, dễ hiểu (1-2 câu)",
        "context": "Ý nghĩa thực tế trong bối cảnh bài báo này (1 câu)",
        "quiz": {{
          "question": "Câu hỏi trắc nghiệm thực chiến kiểm tra hiểu bản chất?",
          "options": ["Đáp án A", "Đáp án B", "Đáp án C", "Đáp án D"],
          "correctIndex": 0,
          "explanation": "Giải thích ngắn gọn tại sao đúng."
        }}
      }}
    ]
  }}
]
"""
    articles = call_gemini_json(prompt, temperature=0.25)
    if not isinstance(articles, list):
        raise ValueError("Gemini không trả về mảng JSON bài viết.")

    valid_cats = {"finance", "banking", "stocks", "realestate", "macro"}
    valid_impacts = {"positive", "negative", "neutral"}

    processed = []
    for art in articles:
        if not isinstance(art, dict):
            continue
        url = art.get("url", "")
        norm_u = normalize_url(url)
        art_id = "art_" + hashlib.md5((norm_u + normalize_title(art.get("title", ""))).encode("utf-8")).hexdigest()[:10]
        cat = art.get("category", "finance")
        if cat not in valid_cats:
            cat = "finance"
        imp = art.get("impact", "neutral")
        if imp not in valid_impacts:
            imp = "neutral"

        processed.append({
            "id": art_id,
            "title": art.get("title", "Bản tin tài chính"),
            "source": art.get("source", "Tổng hợp"),
            "url": url,
            "image": url_to_image.get(norm_u, ""),
            "category": cat,
            "impact": imp,
            "publishedAt": art.get("publishedAt", today_str),
            "summary": art.get("summary", ""),
            "highlights": (art.get("highlights") or [])[:3],
            "paragraphs": art.get("paragraphs") or [],
            "terms": filter_terms_postprocess(art.get("terms") or [])
        })
    return processed


def prune_old_articles(articles: list) -> list:
    cutoff = (datetime.now(VN_TZ) - timedelta(days=RETENTION_DAYS)).date()
    kept = []
    for art in articles:
        try:
            pub_date = datetime.strptime(art.get("publishedAt", "")[:10], "%Y-%m-%d").date()
            if pub_date >= cutoff:
                kept.append(art)
        except Exception:
            kept.append(art)
    kept.sort(key=lambda x: x.get("publishedAt", ""), reverse=True)
    return kept


def main():
    existing = load_existing_data()
    old_articles = existing.get("articles", [])
    existing_urls = {normalize_url(a.get("url", "")) for a in old_articles if a.get("url")}
    existing_titles = {normalize_title(a.get("title", "")) for a in old_articles if a.get("title")}

    print("1. Đang quét RSS từ các nguồn tin tài chính...")
    candidates = fetch_rss_candidates(existing_urls, existing_titles)
    print(f"   Tìm thấy {len(candidates)} tin mới chưa từng xử lý.")

    new_articles = []
    had_fatal_error = False
    batch_errors = 0

    if candidates:
        print(f"2. Đang xếp hạng & lọc tối đa {MAX_ARTICLES_PER_RUN} tin biến động đáng chú ý nhất...")
        try:
            volatile_list = filter_top_volatile_candidates(candidates)
            print(f"   Đã chọn được {len(volatile_list)} tin biến động trọng yếu.")
        except Exception as e:
            print(f"[ERROR] Không thể gọi Gemini API ở bước lọc tin: {e}")
            had_fatal_error = True
            volatile_list = []

        if volatile_list:
            total_batches = (len(volatile_list) + BATCH_SIZE - 1) // BATCH_SIZE
            for i in range(0, len(volatile_list), BATCH_SIZE):
                batch = volatile_list[i : i + BATCH_SIZE]
                batch_num = (i // BATCH_SIZE) + 1
                print(f"3. Đang xử lý lô {batch_num}/{total_batches} ({len(batch)} bài)...")
                try:
                    batch_results = process_batch_with_gemini(batch)
                    new_articles.extend(batch_results)
                    if i + BATCH_SIZE < len(volatile_list):
                        time.sleep(BATCH_SLEEP_SEC)
                except Exception as e:
                    batch_errors += 1
                    print(f"[WARN] Lỗi khi xử lý lô {batch_num}: {e}")
    else:
        print("Không có tin mới nào từ RSS trong khung giờ này.")

    if had_fatal_error or (candidates and batch_errors > 0 and len(new_articles) == 0):
        print("[FAIL] Không lấy được bài viết mới do lỗi Gemini API. Giữ nguyên news.json cũ để không mất dữ liệu.")
        sys.exit(1)

    merged = new_articles + old_articles
    seen_ids = set()
    unique_articles = []
    for a in merged:
        if a["id"] not in seen_ids:
            seen_ids.add(a["id"])
            unique_articles.append(a)

    final_articles = prune_old_articles(unique_articles)
    output = {
        "updatedAt": datetime.now(VN_TZ).strftime("%Y-%m-%d %H:%M ICT"),
        "articles": final_articles
    }

    with open(DATA_PATH, "w", encoding="utf-8") as f:
        json.dump(output, f, ensure_ascii=False, indent=2)
    print(f"Hoàn tất! Đã thêm {len(new_articles)} bài Briefing mới. Tổng cộng {len(final_articles)} bài trong 7 ngày gần nhất tại news.json.")


if __name__ == "__main__":
    main()
