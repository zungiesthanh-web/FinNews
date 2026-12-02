import os
import re
import json
import time
import hashlib
from datetime import datetime, timedelta, timezone
import feedparser
import requests

VN_TZ = timezone(timedelta(hours=7))
DATA_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "news.json")
GEMINI_API_KEY = os.environ.get("GEMINI_API_KEY", "").strip()
PREFERRED_MODELS = [
    "gemini-2.5-flash",
    "gemini-2.5-flash-latest",
    "gemini-2.0-flash",
    "gemini-2.0-flash-lite",
    "gemini-1.5-flash",
]
ACTIVE_MODEL = None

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
BATCH_SIZE = 5
RETENTION_DAYS = 7


def resolve_gemini_model() -> str:
    """Tự động hỏi API danh sách model khả dụng trên API Key hiện tại để tránh lỗi 404."""
    global ACTIVE_MODEL
    if ACTIVE_MODEL:
        return ACTIVE_MODEL
    if not GEMINI_API_KEY:
        raise RuntimeError("Thiếu biến môi trường GEMINI_API_KEY. Hãy thêm vào GitHub Secrets.")

    url = f"https://generativelanguage.googleapis.com/v1beta/models?key={GEMINI_API_KEY}"
    resp = requests.get(url, timeout=30)
    resp.raise_for_status()
    models = resp.json().get("models", [])

    available = []
    for m in models:
        methods = m.get("supportedGenerationMethods", [])
        if "generateContent" in methods:
            name = m.get("name", "").replace("models/", "")
            available.append(name)

    # 1. Ưu tiên bất kỳ model flash mới nhất (trừ bản thinking/tts/image/audio nếu có)
    flash_candidates = [
        m for m in available
        if "flash" in m.lower()
        and not any(x in m.lower() for x in ["tts", "audio", "image", "vision", "embedding", "exp-image"])
    ]
    # Kiểm tra danh sách ưu tiên trước
    for pref in PREFERRED_MODELS:
        if pref in available:
            ACTIVE_MODEL = pref
            print(f"   Đã chọn model Gemini: {ACTIVE_MODEL}")
            return ACTIVE_MODEL

    if flash_candidates:
        # Sắp xếp giảm dần để ưu tiên phiên bản số lớn hơn (ví dụ 3.0 / 2.5 / 2.0)
        flash_candidates.sort(reverse=True)
        ACTIVE_MODEL = flash_candidates[0]
        print(f"   Đã tự động chọn model Gemini khả dụng: {ACTIVE_MODEL}")
        return ACTIVE_MODEL

    if available:
        ACTIVE_MODEL = available[0]
        print(f"   Đã tự động chọn model dự phòng: {ACTIVE_MODEL}")
        return ACTIVE_MODEL

    raise RuntimeError("API Key không tìm thấy model Gemini nào hỗ trợ generateContent.")


def strip_html(text: str) -> str:
    if not text:
        return ""
    clean = re.sub(r"<[^>]+>", " ", text)
    clean = re.sub(r"\s+", " ", clean).strip()
    return clean


def load_existing_data() -> dict:
    if os.path.exists(DATA_PATH):
        with open(DATA_PATH, "r", encoding="utf-8") as f:
            return json.load(f)
    return {"updatedAt": "", "articles": []}


def fetch_rss_candidates(existing_urls: set) -> list:
    candidates = []
    seen_in_run = set()
    headers = {"User-Agent": "Mozilla/5.0 (compatible; FinMacroBot/2.1)"}

    for feed_info in RSS_FEEDS:
        try:
            resp = requests.get(feed_info["url"], headers=headers, timeout=15)
            resp.raise_for_status()
            parsed = feedparser.parse(resp.content)
            for entry in parsed.entries[:MAX_ENTRIES_PER_FEED]:
                link = entry.get("link", "").strip()
                title = strip_html(entry.get("title", ""))
                summary = strip_html(entry.get("summary", "") or entry.get("description", ""))
                if not link or not title or link in existing_urls or link in seen_in_run:
                    continue
                seen_in_run.add(link)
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


def call_gemini_json(prompt: str, temperature: float = 0.2):
    model_name = resolve_gemini_model()
    endpoint = f"https://generativelanguage.googleapis.com/v1beta/models/{model_name}:generateContent?key={GEMINI_API_KEY}"
    payload = {
        "contents": [{"parts": [{"text": prompt}]}],
        "generationConfig": {
            "temperature": temperature,
            "responseMimeType": "application/json"
        }
    }

    resp = requests.post(endpoint, json=payload, timeout=120)
    resp.raise_for_status()
    data = resp.json()
    raw_text = data["candidates"][0]["content"]["parts"][0]["text"].strip()

    if raw_text.startswith("```"):
        raw_text = re.sub(r"^```(?:json)?\s*", "", raw_text)
        raw_text = re.sub(r"\s*```$", "", raw_text)

    return json.loads(raw_text)


def filter_volatile_candidates(candidates: list) -> list:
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
    try:
        result = call_gemini_json(prompt, temperature=0.1)
        indices = result.get("selected_indices", [])
        selected = [candidates[i] for i in indices if isinstance(i, int) and 0 <= i < len(candidates)]
        return selected
    except Exception as e:
        print(f"[WARN] Lỗi bước lọc tin biến động, fallback lấy tối đa 10 tin mới nhất: {e}")
        return candidates[:10]


def process_batch_with_gemini(batch: list) -> list:
    """Bước 2: Viết phân tích chuyên sâu + trích thuật ngữ + tạo quiz cho từng lô 5 bài."""
    today_str = datetime.now(VN_TZ).strftime("%Y-%m-%d")
    prompt = f"""Bạn là biên tập viên tài chính cao cấp của ứng dụng FinMacro Daily dành cho người mới học đọc báo tài chính tại Việt Nam.
Hôm nay là ngày {today_str}.

Dưới đây là lô {len(batch)} tin tức biến động đã được chọn lọc (gồm cả tiếng Việt và tiếng Anh):
{json.dumps(batch, ensure_ascii=False, indent=2)}

NHIỆM VỤ:
1. Xử lý TẤT CẢ {len(batch)} bài báo trên (không bỏ sót bài nào).
2. Với mỗi bài, viết thành một bài phân tích tiếng Việt đầy đủ, sâu sắc (4 đến 5 đoạn văn chi tiết, giữ nguyên các số liệu quan trọng, bổ sung bối cảnh, nguyên nhân và tác động thị trường). Dùng định dạng "## Tiêu đề mục" để chia đoạn rõ ràng.
3. Trong nội dung bài viết, trích xuất từ 3 đến 4 thuật ngữ tài chính/kinh tế chuyên ngành thực sự xuất hiện chính xác (đúng chính tả) trong bài viết đó.
4. Với mỗi thuật ngữ, viết:
   - "term": cụm từ chính xác xuất hiện trong bài (ví dụ: "NIM", "CASA", "P/E", "Core PCE", "Call Margin", "tỷ lệ hấp thụ"...)
   - "meaning": giải thích dễ hiểu cho người mới (2-3 câu).
   - "context": giải thích ý nghĩa cụ thể của thuật ngữ đó trong bối cảnh bài báo này (1-2 câu).
   - "quiz": một câu hỏi trắc nghiệm 4 đáp án (A, B, C, D), kèm "correctIndex" (0-3) và "explanation".

TRẢ VỀ DUY NHẤT MỘT MẢNG JSON HỢP LỆ theo cấu trúc sau:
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
    valid_cats = {"finance", "banking", "stocks", "realestate", "macro"}
    valid_impacts = {"positive", "negative", "neutral"}

    processed = []
    for art in articles:
        url = art.get("url", "")
        art_id = "art_" + hashlib.md5((url + art.get("title", "")).encode("utf-8")).hexdigest()[:10]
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
    existing_urls = {a.get("url") for a in old_articles if a.get("url")}

    print("1. Đang quét RSS từ các nguồn tin tài chính...")
    candidates = fetch_rss_candidates(existing_urls)
    print(f"   Tìm thấy {len(candidates)} tin mới chưa từng xử lý.")

    new_articles = []
    if candidates:
        print("2. Đang lọc các tin tức biến động đáng chú ý (không giới hạn số lượng)...")
        volatile_list = filter_volatile_candidates(candidates)
        print(f"   Đã chọn được {len(volatile_list)} tin biến động cần phân tích.")

        # Chia thành từng lô BATCH_SIZE bài để đảm bảo AI viết sâu, không bị cắt ngang JSON
        for i in range(0, len(volatile_list), BATCH_SIZE):
            batch = volatile_list[i : i + BATCH_SIZE]
            batch_num = (i // BATCH_SIZE) + 1
            total_batches = (len(volatile_list) + BATCH_SIZE - 1) // BATCH_SIZE
            print(f"3. Đang xử lý lô {batch_num}/{total_batches} ({len(batch)} bài)...")
            try:
                batch_results = process_batch_with_gemini(batch)
                new_articles.extend(batch_results)
                if i + BATCH_SIZE < len(volatile_list):
                    time.sleep(3)
            except Exception as e:
                print(f"[WARN] Lỗi khi xử lý lô {batch_num}: {e}")
    else:
        print("Không có tin mới nào từ RSS trong khung giờ này.")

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
