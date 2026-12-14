import os
SRC_DIR = os.path.dirname(os.path.abspath(__file__))
BASE_DIR = os.path.dirname(SRC_DIR)
ASSETS_DIR = os.path.join(BASE_DIR, "assets")

MPV_SOCKET = "/tmp/mpv.sock"
BG_IMAGE = os.path.join(ASSETS_DIR, "background.jpg")
LOG_FILE = os.path.join(BASE_DIR, "kiosk_error.log")

# Nguồn duy nhất cho đường dẫn led_mapping.json — mọi module (gui.py, marquee.lua
# thông qua đường dẫn tương đối script-directory) đều phải bám theo BASE_DIR này,
# KHÔNG được hard-code đường dẫn tuyệt đối riêng (đây là nguyên nhân bug chữ VJ
# không cập nhật khi đổi user/đường dẫn cài đặt).
JSON_FILE = os.path.join(BASE_DIR, "led_mapping.json")

# Giữ lại cho tương thích ngược (marquee.py cũ) — không dùng trong pipeline chính.
MARQUEE_TEXT_FILE = os.path.join(BASE_DIR, "marquee_text.txt")
