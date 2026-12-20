---
title: Valorant VOD Review Coach Bot
emoji: 🎯
colorFrom: red
colorTo: gray
sdk: docker
app_port: 7860
pinned: false
---

# 🎯 Valorant VOD Review Coach — Discord Bot

Discord Bot tự động xem clip Valorant (`.mp4`, `.mov`, `.webm`, hỗ trợ file lớn Discord Nitro 100MB+), nén async bằng **FFmpeg** (`720p / 12 fps`), phân tích chuyên sâu bằng **Gemini API (`google-genai`)** với `media_resolution` cao nhất, trả bài bằng **Thread + Embed tiếng Việt** dễ đọc trên điện thoại, và hỗ trợ **hỏi đáp 1-1 tiếp trong Thread**.

Dự án được đóng gói bằng **Docker** kèm HTTP health-check server `GET /` (port `7860`) trả về `{"status": "ok"}`, tương thích sẵn với **Render.com (Free)** và **Hugging Face Spaces (Docker SDK — cần PRO)**.

---

## 0. Deploy 1-Click lên Render (Miễn phí, đánh thức khi cần)

[![Deploy to Render](https://render.com/images/deploy-to-render-button.svg)](https://render.com/deploy?repo=https://github.com/huyb2507777-afk/YoruCoach)

1. Bấm link **Deploy to Render** ở trên (đăng nhập Render bằng GitHub nếu chưa đăng nhập).
2. Render tự đọc [render.yaml](render.yaml) và điền sẵn `TARGET_CHANNEL_ID` (`1584016597587198063`), `GEMINI_MODEL` (`gemini-4-hydrogen`), `PLAYER_RANK` (`Diamond 2`), `PORT` (`7860`).
3. Bạn chỉ cần dán 2 biến bí mật:
   - `DISCORD_BOT_TOKEN`
   - `GEMINI_API_KEY`
4. Bấm **Apply** → chờ build Docker xong (~2–3 phút).
5. Khi nào bot ngủ (sau 15 phút không dùng trên gói Free), chỉ cần bấm mở URL Render của bạn trên trình duyệt/điện thoại (chờ ~30 giây hiện `{"status": "ok"}`) là bot thức dậy nhận clip ngay!

---

## 1. Cấu hình Discord Bot trên Discord Developer Portal

1. Truy cập [Discord Developer Portal](https://discord.com/developers/applications) → **New Application** → đặt tên cho bot.
2. Vào mục **Bot**:
   - Bấm **Reset Token** để lấy `DISCORD_BOT_TOKEN` (lưu lại ngay).
   - Kéo xuống phần **Privileged Gateway Intents** và bật **Message Content Intent** (bắt buộc để bot đọc text ngữ cảnh kèm clip và câu hỏi trong Thread).
3. Vào mục **OAuth2 → URL Generator**:
   - **Scopes:** chọn `bot`.
   - **Bot Permissions:** chọn tối thiểu:
     - `View Channels`
     - `Send Messages`
     - `Send Messages in Threads`
     - `Create Public Threads`
     - `Read Message History`
     - `Add Reactions`
     - `Embed Links`
4. Mở link được tạo để mời bot vào server của bạn.
5. Bật **Developer Mode** trong Discord (*User Settings → Advanced → Developer Mode*), chuột phải vào kênh muốn gửi clip → **Copy Channel ID** để lấy `TARGET_CHANNEL_ID`.

---

## 2. Deploy lên Hugging Face Spaces (Docker SDK)

1. Tạo Space mới trên Hugging Face:
   - Chọn **SDK:** `Docker` → **Blank**.
2. Push hoặc upload các file sau lên repository của Space:
   - `Dockerfile`
   - `requirements.txt`
   - `bot.py`
   - `analyzer.py`
   - `prompts.py`
   - `README.md`
3. Vào **Settings → Variables and secrets → New secret** và điền các biến:
   - `DISCORD_BOT_TOKEN` — Token bot từ Discord Developer Portal.
   - `GEMINI_API_KEY` — API key lấy từ [Google AI Studio](https://aistudio.google.com/apikey).
   - `TARGET_CHANNEL_ID` — ID kênh Discord nhận clip.
   - `GEMINI_MODEL` — Tên model (mặc định `gemini-4-hydrogen`).
   - `PLAYER_RANK` — Rank của người chơi để coach chỉnh độ sâu phân tích (mặc định `Diamond`).
4. Hugging Face Spaces sẽ tự build Docker image (có cài sẵn `ffmpeg`) và kiểm tra health-check ở port `7860`.

---

## 3. Giữ bot sống 24/7 bằng UptimeRobot

1. Lấy URL công khai của Space (dạng `https://<username>-<space-name>.hf.space`).
2. Tạo monitor miễn phí trên **UptimeRobot** (loại `HTTP(s)`), trỏ tới URL trên (`/`), chu kỳ ping 5 phút.
3. Endpoint `/` trả về HTTP `200` với JSON `{"status": "ok"}`.

---

## 4. Chạy thử trên máy local

### Bằng Docker
```bash
cp .env.example .env
# Điền token/key vào .env
docker build -t valorant-vod-coach .
docker run --rm --env-file .env -p 7860:7860 valorant-vod-coach
```

### Bằng Python (cần cài sẵn `ffmpeg`)
```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env
# Điền token/key vào .env
python bot.py
```

---

## 5. Cách sử dụng trong Discord

1. Gửi clip (`.mp4`, `.mov`, `.webm`) vào kênh `TARGET_CHANNEL_ID` — có thể gõ kèm ngữ cảnh như `Jett trên Ascent, round full buy thủ A`.
2. Bot thả `⏳`, nén clip xuống 720p/12fps, gửi lên Gemini File API để phân tích, sau đó mở **Thread** mới chứa **Embed** đánh giá 4 mục + tag lỗi và đổi reaction sang `✅` (tự động xóa cả file tạm `/tmp/` lẫn file trên Gemini File API sau khi xong).
3. Nếu muốn hỏi sâu thêm (ví dụ *"Pha đó mình dash lùi thay vì re-peek thì sao?"*), chỉ cần nhắn trực tiếp bên trong **Thread** đó — coach sẽ đọc lại ngữ cảnh và trả lời 1-1.
