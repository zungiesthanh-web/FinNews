import os
import re
import json
import time
import hashlib
from datetime import datetime, timedelta, timezone
import feedparser
import requests

VN_TZ = timezone(timedelta(hours=7))
DATA_PATH = os.path.join(os.path.dirname(__file__), "..", "data", "news.json")
GEMINI_API_KEY = os.environ.get("GEMINI_API_KEY", "").strip()
GEMINI_MODEL = "gemini-2.5-flash"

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

MAX_NEW_ARTICLES_PER_RUN = 8
RETENTION_DAYS = 7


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
    headers = {"User-Agent": "Mozilla/5.0 (compatible; FinMacroBot/1.0)"}

    for feed_info in RSS_FEEDS:
        try:
            resp = requests.get(feed_info["url"], headers=headers, timeout=15)
            resp.raise_for_status()
            parsed = feedparser.parse(resp.content)
            # Lấy tối đa 4 tin mới nhất từ mỗi nguồn để chọn lọc
            for entry in parsed.entries[:4]:
                link = entry.get("link", "").strip()
                title = strip_html(entry.get("title", ""))
                summary = strip_html(entry.get("summary", "") or entry.get("description", ""))
                if not link or not title or link in existing_urls:
                    continue
                candidates.append({
                    "title": title,
                    "summary": summary[:800],
                    "url": link,
                    "source": feed_info["name"],
                    "default_cat": feed_info["default_cat"],
                })
        except Exception as e:
            print(f"[WARN] Không thể đọc RSS {feed_info['name']}: {e}")

    return candidates


def call_gemini_process(candidates: list) -> list:
    if not GEMINI_API_KEY:
        raise RuntimeError("Thiếu biến môi trường GEMINI_API_KEY. Hãy thêm vào GitHub Secrets.")

    today_str = datetime.now(VN_TZ).strftime("%Y-%m-%d")
    prompt = f"""Bạn là biên tập viên tài chính cao cấp của ứng dụng FinMacro Daily dành cho người mới học đọc báo tài chính tại Việt Nam.
Hôm nay là ngày {today_str}.

Dưới đây là danh sách các tin tức thô vừa quét từ RSS (gồm cả tiếng Việt và tiếng Anh):
{json.dumps(candidates, ensure_ascii=False, indent=2)}

NHIỆM VỤ:
1. Chọn ra tối đa {MAX_NEW_ARTICLES_PER_RUN} tin tức QUAN TRỌNG NHẤT, đa dạng chủ đề (Tài chính, Ngân hàng, Chứng khoán, Bất động sản, Vĩ mô Thế giới), loại bỏ tin trùng lặp hoặc tin quá nhỏ lẻ.
2. Với mỗi bài được chọn, hãy viết lại thành một bài phân tích tiếng Việt đầy đủ, sâu sắc (4 đến 5 đoạn văn chi tiết, không quá ngắn gọn, giữ nguyên các số liệu quan trọng, bổ sung bối cảnh và tác động thị trường). Dùng định dạng "## Tiêu đề mục" để chia đoạn rõ ràng.
3. Trong nội dung bài viết, hãy trích xuất từ 3 đến 4 thuật ngữ tài chính/kinh tế chuyên ngành thực sự xuất hiện chính xác (đúng chính tả) trong bài viết đó.
4. Với mỗi thuật ngữ, hãy viết:
   - "term": cụm từ chính xác xuất hiện trong bài (ví dụ: "NIM", "CASA", "P/E", "Core PCE", "Call Margin", "tỷ lệ hấp thụ", "lãi suất điều hành"...)
   - "meaning": giải thích dễ hiểu cho người mới (2-3 câu).
   - "context": giải thích ý nghĩa cụ thể của thuật ngữ đó trong bối cảnh bài báo này (1-2 câu).
   - "quiz": một câu hỏi trắc nghiệm 4 đáp án (A, B, C, D) để kiểm tra xem người đọc đã thực sự hiểu thuật ngữ này chưa, kèm "correctIndex" (0-3) và "explanation".

TRẢ VỀ DUY NHẤT MỘT MẢNG JSON HỢP LỆ (không bọc markdown ```json), theo cấu trúc sau:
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

    endpoint = f"https://generativelanguage.googleapis.com/v1beta/models/{GEMINI_MODEL}:generateContent?key={GEMINI_API_KEY}"
    payload = {
        "contents": [{"parts": [{"text": prompt}]}],
        "generationConfig": {
            "temperature": 0.3,
            "responseMimeType": "application/json"
        }
    }

    resp = requests.post(endpoint, json=payload, timeout=120)
    resp.raise_for_status()
    data = resp.json()
    raw_text = data["candidates"][0]["content"]["parts"][0]["text"].strip()

    # Dọn dẹp nếu model vẫn bọc markdown
    if raw_text.startswith("```"):
        raw_text = re.sub(r"^```(?:json)?\s*", "", raw_text)
        raw_text = re.sub(r"\s*```$", "", raw_text)

    articles = json.loads(raw_text)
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
    # Sắp xếp mới nhất lên đầu
    kept.sort(key=lambda x: x.get("publishedAt", ""), reverse=True)
    return kept


def main():
    existing = load_existing_data()
    old_articles = existing.get("articles", [])
    existing_urls = {a.get("url") for a in old_articles if a.get("url")}

    print("Đang quét RSS từ các nguồn tin tài chính...")
    candidates = fetch_rss_candidates(existing_urls)
    print(f"Tìm thấy {len(candidates)} tin ứng viên mới.")

    new_articles = []
    if candidates:
        # Giới hạn gửi tối đa 22 ứng viên để tối ưu token
        new_articles = call_gemini_process(candidates[:22])
        print(f"Gemini đã xử lý và tạo xong {len(new_articles)} bài phân tích chuyên sâu.")
    else:
        print("Không có tin ứng viên mới từ RSS.")

    merged = new_articles + old_articles
    # Loại trùng theo id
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

    os.makedirs(os.path.dirname(DATA_PATH), exist_ok=True)
    with open(DATA_PATH, "w", encoding="utf-8") as f:
        json.dump(output, f, ensure_ascii=False, indent=2)
    print(f"Đã lưu {len(final_articles)} bài báo (trong vòng {RETENTION_DAYS} ngày gần nhất) vào data/news.json.")


if __name__ == "__main__":
    main()
