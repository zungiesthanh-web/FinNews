# FinMacro Daily — PWA Tin Tài Chính Tự Động (0đ/tháng)

Ứng dụng đọc tin Tài chính, Ngân hàng, Chứng khoán, Bất động sản và Vĩ mô Thế giới tự động cập nhật lúc **06:30 sáng mỗi ngày** bằng **GitHub Actions + RSS + Gemini API (miễn phí)**, kết hợp giao diện **PWA** cài thẳng lên màn hình điện thoại Android / iPhone.

## Cấu trúc thư mục
- `index.html`: Giao diện PWA hoàn chỉnh (Warm Pastel + Dark Mode, khung chú thích `*thuật ngữ` bên phải có thể thu gọn, Sổ tay Thuật ngữ + Thẻ lật 3D + Quick Quiz khi tick "Đã hiểu", tự động giới hạn tin 7 ngày).
- `manifest.json`, `sw.js`, `icons/`: Cấu hình cài đặt ứng dụng PWA toàn màn hình trên điện thoại.
- `scripts/fetch_news.py`: Script Python quét RSS từ VnExpress, CafeF, Vietstock, CNBC và gọi Gemini 2.5 Flash biên tập bài phân tích chuyên sâu + trích xuất thuật ngữ + tạo câu hỏi trắc nghiệm.
- `.github/workflows/daily_news.yml`: Lịch chạy tự động mỗi sáng 06:30 giờ Việt Nam.
- `data/news.json`: Kho dữ liệu bài báo 7 ngày gần nhất (tự động cập nhật và dọn bài cũ).

## Hướng dẫn triển khai miễn phí 100% (5 phút)
1. **Lấy Gemini API Key miễn phí:** Truy cập [Google AI Studio](https://aistudio.google.com/apikey) → tạo API Key miễn phí.
2. **Đưa code lên GitHub:**
   - Tạo 1 repository mới (Public) trên GitHub, ví dụ `finmacro-daily`.
   - Giải nén file ZIP này và tải toàn bộ các file + thư mục (nhớ gồm cả thư mục ẩn `.github`) lên repository đó.
3. **Thêm API Key vào GitHub Secrets:**
   - Vào **Settings** → **Secrets and variables** → **Actions** → **New repository secret**.
   - Name: `GEMINI_API_KEY` | Secret: dán API Key bạn vừa tạo → **Add secret**.
4. **Bật GitHub Pages để tạo link Web/PWA:**
   - Vào **Settings** → **Pages** → ở mục **Source** chọn `Deploy from a branch`, chọn nhánh `main` và thư mục `/ (root)` → **Save**.
   - Đợi 1–2 phút, GitHub sẽ cấp link dạng `https://<ten-github>.github.io/finmacro-daily/`.
5. **Chạy thử cập nhật tin ngay lập tức:**
   - Vào tab **Actions** → chọn **Daily Financial News Fetch** → bấm **Run workflow** để kiểm tra bot quét tin lần đầu.
6. **Ghim lên màn hình điện thoại:**
   - **Android (Chrome):** Mở link → bấm dấu `⋮` góc trên phải → **Cài đặt ứng dụng** (hoặc **Thêm vào màn hình chính**).
   - **iPhone (Safari):** Mở link → bấm nút **Chia sẻ** → **Thêm vào MH chính**.
