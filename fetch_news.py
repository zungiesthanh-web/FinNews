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
BATCH_SIZE = 3           # 3 bài/lô để tránh bị cắt ngang giới hạn output token (8.192 tokens)
BATCH_SLEEP_SEC = 8      # Nghỉ 8 giây giữa các lô để tránh chạm giới hạn RPM của gói miễn phí
RETENTION_DAYS = 7


def normalize_url(url: str) -> str:
    if not url:
        return ""
    parts = urlsplit(url.strip())
    # Bỏ query string tracking (utm_...) và fragment
    return urlunsplit((parts.scheme, parts.netloc, parts.path.rstrip("/"), "", ""))


def normalize_title(title: str) -> str:
    return re.sub(r"\s+", " ", (title or "").strip().lower())


def strip_html(text: str) -> str:
    if not text:
        return ""
    clean = re.sub(r"<[^>]+>", " ", text)
    clean = re.sub(r"\s+", " ", clean).strip()
    return clean


def extract_json_payload(raw_text: str):
    text = raw_text.strip()
    if text.startswith("```"):
        text = re.sub(r"^```(?:json)?\s*", "", text)
        text = re.sub(r"\s*```$", "", text)
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        # Cố gắng tách khối JSON đầu tiên nếu model kèm thêm chữ thừa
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
        "tts", "audio", "image", "vision", "embedding",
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
    headers = {"User-Agent": "Mozilla/5.0 (compatible; FinMacroBot/3.0)"}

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
                    "summary": summary[:600],
                    "url": link,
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
    # Chỉ truyền responseMimeType trên v1beta để tránh lỗi 400 trên v1
    if api_ver == "v1beta":
        gen_config["responseMimeType"] = "application/json"

    payload = {
        "contents": [{"parts": [{"text": prompt}]}],
        "generationConfig": gen_config,
    }

    # Tự động thử lại tối đa 2 lần nếu chạm giới hạn tốc độ 429 (Free Tier RPM)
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
    """Tự động dò model hoạt động ổn định và giữ lại dùng cho toàn bộ phiên chạy."""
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


def filter_volatile_candidates(candidates: list) -> tuple:
    """Bước 1: Lọc toàn bộ tin có yếu tố biến động thị trường (không giới hạn số lượng)."""
    compact_list = [
        {"idx": i, "source": c["source"], "title": c["title"], "summary": c["summary"][:250]}
        for i, c in enumerate(candidates)
    ]

    prompt = f"""Bạn là chuyên gia phân tích thị trường tài chính. Dưới đây là danh sách các tin tức mới quét từ RSS:
{json.dumps(compact_list, ensure_ascii=False, indent=2)}

NHIỆM VỤ:
Hãy lọc và trả về danh sách các chỉ số "idx" của những bài báo thực sự chứa THÔNG TIN BIẾN ĐỘNG hoặc TÁC ĐỘNG ĐÁNG KỂ đến thị trường (không giới hạn số lượng bài được chọn).
Tiêu chí chọn:
- Biến động chỉ số chứng khoán, thanh khoản đột biến, khối ngoại mua/bán ròng mạnh, Call Margin, kết quả kinh doanh đột biến, M&A, phát hành/mua lại trái phiếu.
- Biến động lãi suất, tỷ giá, tín dụng, nợ xấu, chính sách điều hành của NHNN hoặc Fed/NHTW lớn.
- Biến động giá, nguồn cung, tỷ lệ hấp thụ, pháp lý hoặc hạ tầng lớn của thị trường bất động sản.
- Dữ liệu kinh tế vĩ mô quan trọng (lạm phát CPI/PCE, GDP, PMI, giá vàng, giá dầu, địa chính trị ảnh hưởng chuỗi cung ứng).

LOẠI BỎ: tin PR doanh nghiệp, tin đời sống/tiêu dùng nhỏ lẻ, tin trùng lặp nội dung giữa các báo (nếu trùng chỉ giữ 1 bài đầy đủ nhất).

Trả về DUY NHẤT một đối tượng JSON theo định dạng:
{{"selected_indices": [0, 3, 5]}}
"""
    result = call_gemini_json(prompt, temperature=0.1)
    indices = result.get("selected_indices", []) if isinstance(result, dict) else []
    selected = [candidates[i] for i in indices if isinstance(i, int) and 0 <= i < len(candidates)]
    return selected, True


def process_batch_with_gemini(batch: list) -> list:
    """Bước 2: Viết phân tích chuyên sâu + trích thuật ngữ + tạo quiz cho từng lô 3 bài."""
    today_str = datetime.now(VN_TZ).strftime("%Y-%m-%d")
    prompt = f"""Bạn là biên tập viên tài chính cao cấp của ứng dụng FinMacro Daily dành cho người mới học đọc báo tài chính tại Việt Nam.
Hôm nay là ngày {today_str}.

Dưới đây là lô {len(batch)} tin tức biến động đã được chọn lọc (gồm cả tiếng Việt và tiếng Anh):
{json.dumps(batch, ensure_ascii=False, indent=2)}

NHIỆM VỤ:
1. Xử lý TẤT CẢ {len(batch)} bài báo trên (không bỏ sót bài nào).
2. Với mỗi bài, viết thành một bài phân tích tiếng Việt đầy đủ, sâu sắc (4 đến 5 đoạn văn chi tiết, giữ nguyên các số liệu quan trọng, bổ sung bối cảnh, nguyên nhân và tác động thị trường). Dùng định dạng "## Tiêu đề mục" để chia đoạn rõ ràng.
3. Trong nội dung bài viết, trích xuất từ 3 đến 4 thuật ngữ tài chính/kinh tế chuyên ngành thực sự xuất hiện chính xác (đúng chính tả) trong bài viết đó. Tránh chọn các thuật ngữ lồng nhau (ví dụ đã chọn "tỷ lệ nợ xấu" thì không chọn thêm "nợ xấu").
4. Với mỗi thuật ngữ, viết:
   - "term": cụm từ chính xác xuất hiện trong bài (ví dụ: "NIM", "CASA", "P/E", "Core PCE", "Call Margin", "tỷ lệ hấp thụ"...)
   - "meaning": giải thích dễ hiểu cho người mới (2-3 câu).
   - "context": giải thích ý nghĩa cụ thể của thuật ngữ đó trong bối cảnh bài báo này (1-2 câu).
   - "quiz": một câu hỏi trắc nghiệm 4 đáp án (A, B, C, D), kèm "correctIndex" (0-3) và "explanation".

TRẢ VỀ DUY NHẤT MỘT MẢNG JSON HỢP LỆ (không thêm bất kỳ chữ giải thích nào bên ngoài JSON) theo cấu trúc sau:
[
  {{
    "title": "Tiêu đề tiếng Việt sắc sảo",
    "source": "Tên nguồn tin",
    "url": "Link gốc từ dữ liệu đầu vào",
    "category": "finance | banking | stocks | realestate | macro",
    "impact": "positive | negative | neutral",
    "publishedAt": "{today_str}",
    "summary": "Tóm tắt 2 câu súc tích hiển thị ngoài thẻ tin",
    "highlights": [
      "Điểm nhấn số liệu/thông tin cốt lõi 1",
      "Điểm nhấn số liệu/thông tin cốt lõi 2",
      "Điểm nhấn số liệu/thông tin cốt lõi 3"
    ],
    "paragraphs": [
      "Đoạn mở đầu đầy đủ bối cảnh và số liệu...",
      "## Tiêu mục 1",
      "Nội dung phân tích sâu đoạn 2...",
      "## Tiêu mục 2",
      "Nội dung phân tích rủi ro, cơ hội và triển vọng..."
    ],
    "terms": [
      {{
        "term": "Tên thuật ngữ xuất hiện trong paragraphs",
        "meaning": "Giải thích dễ hiểu",
        "context": "Liên hệ trực tiếp với bài báo",
        "quiz": {{
          "question": "Câu hỏi trắc nghiệm kiểm tra hiểu biết?",
          "options": ["Đáp án A", "Đáp án B", "Đáp án C", "Đáp án D"],
          "correctIndex": 0,
          "explanation": "Giải thích ngắn gọn tại sao đáp án đó đúng."
        }}
      }}
    ]
  }}
]
"""
    articles = call_gemini_json(prompt, temperature=0.3)
    if not isinstance(articles, list):
        raise ValueError("Gemini không trả về mảng JSON bài viết.")

    valid_cats = {"finance", "banking", "stocks", "realestate", "macro"}
    valid_impacts = {"positive", "negative", "neutral"}

    processed = []
    for art in articles:
        if not isinstance(art, dict):
            continue
        url = art.get("url", "")
        art_id = "art_" + hashlib.md5((normalize_url(url) + normalize_title(art.get("title", ""))).encode("utf-8")).hexdigest()[:10]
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
            "category": cat,
            "impact": imp,
            "publishedAt": art.get("publishedAt", today_str),
            "summary": art.get("summary", ""),
            "highlights": art.get("highlights", [])[:3],
            "paragraphs": art.get("paragraphs", []),
            "terms": art.get("terms", [])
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
        print("2. Đang lọc các tin tức biến động đáng chú ý (không giới hạn số lượng)...")
        try:
            volatile_list, _ = filter_volatile_candidates(candidates)
            print(f"   Đã chọn được {len(volatile_list)} tin biến động cần phân tích.")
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

    # Bảo vệ dữ liệu: nếu toàn bộ bước gọi Gemini đều thất bại thì KHÔNG ghi đè news.json và báo lỗi ❌ rõ ràng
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
    print(f"Hoàn tất! Đã thêm {len(new_articles)} bài mới. Tổng cộng {len(final_articles)} bài trong 7 ngày gần nhất tại news.json.")


if __name__ == "__main__":
    main()
