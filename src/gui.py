import os, tkinter as tk, logging, threading, json, urllib.parse, base64, shutil, re, tempfile, socket, subprocess, time, math, queue
import ctypes, ctypes.util, struct
from tkinter import messagebox
from http.server import BaseHTTPRequestHandler, HTTPServer, ThreadingHTTPServer
from usb_scan import find_usb_path, get_media_files_from_folder, IMAGE_EXTENSIONS, VIDEO_EXTENSIONS, CATEGORIES
from mpv_backend import MPVBackend
from qrcodegen import QrCode  # thư viện QR thuần Python (Project Nayuki, MIT), không cần cài thêm
from config import BASE_DIR, LOG_FILE, JSON_FILE, MPV_SOCKET  # 1 nguồn duy nhất, dùng chung với marquee.lua

APP_VERSION = "2.0"
HEX_COLOR_RE = re.compile(r"^#[0-9a-fA-F]{6}$")
MULTIPART_FILENAME_RE = re.compile(r'filename="([^"]*)"')
MULTIPART_NAME_RE = re.compile(r'name="([^"]*)"')

def is_supported_media_filename(filename):
    return bool(filename) and filename.lower().endswith(VIDEO_EXTENSIONS + IMAGE_EXTENSIONS)

# Tên service systemd chạy app này — dùng cho nút "Khởi động lại trình phát".
# Đổi lại đây nếu tên service thực tế trên máy khác.
PLAYER_SERVICE_NAME = "videoplayer-gui.service"

# Tên profile và thông tin mạng dùng cho trạm phát Wi-Fi dự phòng.
# Card Wi-Fi được phát hiện tự động; wlan0 chỉ dùng làm giá trị dự phòng.
WIFI_AP_PROFILE_NAME = "HaiTuEvent-Setup"
WIFI_AP_SSID = "HaiTuEvent"
WIFI_AP_PASSWORD = "12345678"
WIFI_INTERFACE = "wlan0"

# 3 chế độ hiển thị video (nút "SIZE" trên màn hình cảm ứng): (keepaspect, panscan, nhãn nút, màu nút)
SCALE_MODES = [
    ("yes", 0.0, "SIZE: GỐC", "#8b5cf6"),
    ("no", 0.0, "SIZE: TRÀN", "#d946ef"),
    ("yes", 1.0, "SIZE: ZOOM", "#0ea5e9"),
]

def clamp(value, lo, hi):
    return max(lo, min(hi, value))

def find_wifi_interface():
    """Tim card Wi-Fi dang duoc NetworkManager quan ly."""
    try:
        r = subprocess.run(
            ["nmcli", "-t", "-f", "DEVICE,TYPE,STATE", "device", "status"],
            capture_output=True, text=True, timeout=3
        )
        if r.returncode == 0:
            for line in r.stdout.splitlines():
                fields = line.split(":")
                if len(fields) >= 2 and fields[1] == "wifi":
                    return fields[0]
    except Exception:
        pass
    return WIFI_INTERFACE

def safe_int(raw, default, lo=None, hi=None):
    try:
        v = int(raw)
    except (TypeError, ValueError):
        v = default
    if lo is not None or hi is not None:
        v = clamp(v, lo if lo is not None else v, hi if hi is not None else v)
    return v

def safe_ratio_part(raw, default):
    """Một vế tỉ lệ màn dọc (vd 2 hoặc 2.5 trong 2:3). Cho phép số lẻ, giới hạn 0.1..100."""
    try:
        v = float(str(raw).replace(",", "."))
    except (TypeError, ValueError):
        return default
    if not math.isfinite(v) or v <= 0:
        return default
    return round(clamp(v, 0.1, 100.0), 3)

def normalize_mapping_geometry(raw_w, raw_h, raw_x, raw_y):
    """Keep Scale & Pad geometry inside the 1920x1080 output canvas."""
    w = safe_int(raw_w, 1920, lo=1, hi=1920)
    h = safe_int(raw_h, 1080, lo=1, hi=1080)
    x = safe_int(raw_x, 0, lo=0, hi=1920 - w)
    y = safe_int(raw_y, 0, lo=0, hi=1080 - h)
    return w, h, x, y

def get_wifi_mode():
    """Trả về 'ap' nếu card Wi-Fi đang phát trạm dự phòng,
    'client' nếu đang kết nối như bình thường vào 1 mạng khác,
    hoặc None nếu không xác định được."""
    try:
        iface = find_wifi_interface()
        r = subprocess.run(
            ["nmcli", "-t", "-f", "GENERAL.CONNECTION", "device", "show", iface],
            capture_output=True, text=True, timeout=2
        )
        if r.returncode != 0:
            return None
        conn_name = r.stdout.strip().split(":", 1)[-1].strip()
        if not conn_name or conn_name == "--":
            return None
        return "ap" if conn_name == WIFI_AP_PROFILE_NAME else "client"
    except Exception:
        return None

def activate_wifi_ap():
    """Bat trạm phát. Tu dong tao profile NetworkManager neu chua ton tai."""
    try:
        if shutil.which("nmcli") is None:
            return False, "Khong tim thay lenh nmcli — may co the khong dung NetworkManager."

        iface = find_wifi_interface()
        subprocess.run(["nmcli", "radio", "wifi", "on"], capture_output=True, text=True, timeout=5)

        profile = subprocess.run(
            ["nmcli", "-t", "-f", "NAME", "connection", "show"],
            capture_output=True, text=True, timeout=5
        )
        profile_names = set(profile.stdout.splitlines())

        if WIFI_AP_PROFILE_NAME in profile_names:
            r = subprocess.run(
                ["nmcli", "connection", "up", WIFI_AP_PROFILE_NAME, "ifname", iface],
                capture_output=True, text=True, timeout=15
            )
        else:
            r = subprocess.run(
                [
                    "nmcli", "device", "wifi", "hotspot",
                    "ifname", iface,
                    "con-name", WIFI_AP_PROFILE_NAME,
                    "ssid", WIFI_AP_SSID,
                    "password", WIFI_AP_PASSWORD,
                    "band", "bg",
                ],
                capture_output=True, text=True, timeout=15
            )
        return r.returncode == 0, (r.stdout + r.stderr).strip()
    except FileNotFoundError:
        return False, "Khong tim thay lenh nmcli — may co the khong dung NetworkManager."
    except Exception as e:
        return False, str(e)

def get_local_ip():
    """Ưu tiên lấy IP qua thủ thuật UDP-connect (chuẩn nhất khi máy có đường ra Internet
    thật, tự chọn đúng interface đang được dùng để ra ngoài).
    FIX: khi đang ở chế độ AP (trạm phát Wi-Fi dự phòng, ví dụ 10.42.0.1 của NetworkManager
    'shared' mode) thì KHÔNG có đường ra Internet -> thủ thuật trên luôn thất bại -> trước đây
    trả về "N/A", đúng lúc người dùng cần biết IP nhất (để gõ vào trình duyệt kết nối vào AP)
    thì lại không hiện gì. Giờ nếu cách đó lỗi, lấy thẳng IP đang gán cho wlan0/eth0 qua nmcli
    — cách này không cần Internet, luôn ra đúng IP dù đang ở chế độ AP hay client."""
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.settimeout(0.5)
        s.connect(("8.8.8.8", 80))
        ip = s.getsockname()[0]
        s.close()
        if ip and ip != "0.0.0.0":
            return ip
    except Exception:
        pass
    wifi_iface = find_wifi_interface()
    for iface in (wifi_iface, "eth0"):
        try:
            r = subprocess.run(["nmcli", "-g", "IP4.ADDRESS", "device", "show", iface],
                                capture_output=True, text=True, timeout=2)
            addr = r.stdout.strip().split("\n")[0].split("/")[0].strip()
            if addr:
                return addr
        except Exception:
            continue
    return "N/A"

def get_wifi_ap_ip():
    """IP của chính card Wi-Fi đang phát (thường 10.42.0.1). Không dùng get_local_ip() cho QR
    Wi-Fi: nếu máy đang cắm cả dây mạng, get_local_ip() trả IP cổng dây, điện thoại đang ở
    Wi-Fi dự phòng sẽ không mở được trang chỉnh."""
    try:
        r = subprocess.run(["nmcli", "-g", "IP4.ADDRESS", "device", "show", find_wifi_interface()],
                           capture_output=True, text=True, timeout=2)
        addr = r.stdout.strip().split("\n")[0].split("/")[0].strip()
        if addr:
            return addr
    except Exception:
        pass
    return None

def send_mpv_cmd(cmd_list, timeout=1.0):
    """Gửi 1 lệnh trực tiếp tới socket IPC của mpv, độc lập với luồng touchscreen
    (MPVBackend) — socket IPC của mpv hỗ trợ nhiều client kết nối đồng thời, nên trang
    web có thể tự mở kết nối riêng để chỉnh âm lượng mà không cần đi qua HMIApp.
    FIX: đọc đến đúng dòng trả lời có request_id của lệnh này (trước đây lấy dòng đầu tiên
    có chữ "data", có thể là event hoặc thiếu nếu trả lời đến chậm hơn 1 lần recv)."""
    if not os.path.exists(MPV_SOCKET):
        return None
    s = None
    try:
        s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        s.settimeout(timeout)
        s.connect(MPV_SOCKET)
        s.sendall((json.dumps({"command": cmd_list, "request_id": 1}) + "\n").encode("utf-8"))
        deadline = time.monotonic() + timeout
        buf = b""
        while time.monotonic() < deadline:
            while b"\n" in buf:
                line, buf = buf.split(b"\n", 1)
                try:
                    obj = json.loads(line.decode("utf-8", errors="ignore"))
                except ValueError:
                    continue
                if isinstance(obj, dict) and obj.get("request_id") == 1:
                    return obj.get("data") if obj.get("error") == "success" else None
            s.settimeout(max(0.01, deadline - time.monotonic()))
            chunk = s.recv(65536)
            if not chunk:
                break
            buf += chunk
    except OSError:
        pass
    finally:
        if s is not None:
            try: s.close()
            except OSError: pass
    return None

def get_volume():
    v = send_mpv_cmd(["get_property", "volume"])
    try:
        return int(round(float(v)))
    except (TypeError, ValueError):
        return None

def set_volume(v):
    v = int(clamp(v, 0, 100))
    send_mpv_cmd(["set_property", "volume", v])
    return v

BORDER_STYLES = ("thick_black", "outline_color", "outline_white", "outline_shadow", "soft_shadow",
                 "rainbow_outline", "pulse_outline", "double_edge", "contrast_outline", "glow",
                 "shadow_3d", "chunky_glow", "metal_chrome", "none")
BORDER_NAMES = {
    "thick_black": "ĐEN DÀY", "outline_color": "MÀU TỰ CHỌN", "outline_white": "TRẮNG DÀY",
    "outline_shadow": "VIỀN + BÓNG DÀI", "soft_shadow": "BÓNG MỀM", "rainbow_outline": "CẦU VỒNG",
    "pulse_outline": "THỞ CHẬM", "double_edge": "VIỀN KÉP", "contrast_outline": "TƯƠNG PHẢN",
    "glow": "PHÁT SÁNG", "shadow_3d": "BÓNG 3D", "chunky_glow": "CHUNKY", "metal_chrome": "CHROME",
    "none": "KHÔNG VIỀN",
}
BORDER_SIZE_MAX = 20  # cỡ viền tay 0..20 px; -1 = theo kiểu viền đã chọn

def border_tag_for(border, color, border_size=-1, border_color="#ff0000"):
    """Thẻ ASS của kiểu viền. border_size >= 0 thì ghi đè độ dày nét viền (\\bordN)."""
    bgr = f"&H{color[5:7]}{color[3:5]}{color[1:3]}&"
    borderTag = "\\bord5\\3c&H000000&"
    if border == "glow": borderTag = f"\\bord6\\blur10\\3c{bgr}"
    elif border == "pulse_outline": borderTag = "\\bord4\\3c&H000000&"
    elif border == "double_edge": borderTag = f"\\bord4\\3c&H101820&\\shad2\\4c{bgr}"
    elif border == "contrast_outline":
        r, g, blue = int(color[1:3], 16), int(color[3:5], 16), int(color[5:7], 16)
        luminance = (299 * r + 587 * g + 114 * blue) // 1000
        borderTag = "\\bord5\\3c&H000000&" if luminance > 140 else "\\bord5\\3c&HFFFFFF&"
    elif border == "shadow_3d": borderTag = "\\shad5\\4c&H000000&"
    elif border == "outline_white": borderTag = "\\bord4\\3c&HFFFFFF&"
    elif border == "chunky_glow": borderTag = f"\\bord7\\blur6\\3c&H000000&\\shad3\\4c{bgr}"
    elif border == "metal_chrome": borderTag = "\\bord3\\3c&H808080&\\shad4\\4c&H202020&\\blur1"
    elif border == "outline_color": borderTag = f"\\bord5\\3c{hex_to_ass_color(border_color, '#ff0000')}"
    elif border == "soft_shadow": borderTag = "\\bord2\\3c&H000000&\\shad5\\4c&H000000&\\4a&H60&\\blur3"
    elif border == "outline_shadow": borderTag = "\\bord4\\3c&H000000&\\shad8\\4c&H000000&\\4a&H40&"
    elif border == "none": borderTag = "\\bord0\\shad0"
    bs = safe_int(border_size, -1, lo=-1, hi=BORDER_SIZE_MAX)
    if bs >= 0 and border != "none":
        if re.search(r"\\bord\d+", borderTag):
            borderTag = re.sub(r"\\bord\d+", lambda _m: f"\\bord{bs}", borderTag)
        else:
            borderTag = f"\\bord{bs}\\3c&H000000&" + borderTag
    return borderTag

LETTER_SPACING_MIN, LETTER_SPACING_MAX = -10, 60  # khoảng cách chữ (\\fsp, px), 0 = mặc định của font

def build_ass_string(font, color, size, border, text_raw, border_size=-1, border_color="#ff0000",
                     letter_spacing=0):
    """Dựng chuỗi ASS override cho 1 dòng chữ VJ từ font/màu/cỡ/viền/nội dung — tách thành
    hàm dùng chung để do_POST (lưu từ form) và handle_reset_text_settings (nút Reset) luôn
    ra cùng 1 kết quả, không lặp code 2 chỗ dễ lệch nhau khi sửa sau này."""
    bgr = f"&H{color[5:7]}{color[3:5]}{color[1:3]}&"
    borderTag = border_tag_for(border, color, border_size, border_color)
    safe_text = (text_raw.replace("\\", "\\\\").replace("{", "｛").replace("}", "｝")
                 .replace("\r\n", "\\N").replace("\n", "\\N").replace(" ", "\\h"))
    sp = safe_int(letter_spacing, 0, lo=LETTER_SPACING_MIN, hi=LETTER_SPACING_MAX)
    spTag = f"\\fsp{sp}" if sp else ""
    return f"{{\\fn{font}\\c{bgr}{borderTag}\\fs{size}{spTag}}}{safe_text}{{\\r}}"

# ---------------------------------------------------------------------------------------------
# CHỮ VJ NÂNG CAO (v2.1): bố cục "tiêu đề nhỏ + tên to + dòng phụ", danh sách tên bấm Tiếp/Lùi.
# Python dựng sẵn chuỗi ASS cuối cùng ("ass") + danh sách dòng ("text_lines") rồi ghi vào JSON,
# marquee.lua chỉ việc vẽ — Pi không phải tính lại bố cục mỗi khung hình.
# ---------------------------------------------------------------------------------------------
TEXT_EFFECTS = ("static", "scroll_left", "scroll_right", "char_pop", "blink", "zoom",
                "bounce", "shake", "rainbow_cycle", "typewriter", "slide_in", "chase", "decode",
                "breathe", "neon_flicker", "sweep", "split_reveal", "flip", "glitch",
                "tracking_in", "stamp", "word_pop", "grow_up",
                "beat_pulse", "rgb_split", "letter_drop", "echo_trail", "color_wave", "blinds")
TEXT_EFFECT_NAMES = {
    "static": "TĨNH", "scroll_left": "CUỘN TRÁI", "scroll_right": "CUỘN PHẢI", "char_pop": "LƯỢN SÓNG",
    "blink": "NHẤP NHÁY", "zoom": "PHÓNG TO NHỎ", "bounce": "NẢY BÓNG", "shake": "RUNG LẮC",
    "rainbow_cycle": "CẦU VỒNG", "typewriter": "GÕ CHỮ", "slide_in": "TRƯỢT VÀO",
    "chase": "CHASE SÁNG", "decode": "GIẢI MÃ CHỮ",
    "breathe": "THỞ SÁNG", "neon_flicker": "NEON CHẬP CHỜN", "sweep": "QUÉT SÁNG",
    "split_reveal": "MỞ TỪ GIỮA", "flip": "LẬT CHỮ", "glitch": "NHIỄU GLITCH",
    "tracking_in": "GIÃN CHỮ VÀO", "stamp": "ĐÓNG DẤU", "word_pop": "TỪNG TỪ BẬT", "grow_up": "CHỮ MỌC LÊN",
    "beat_pulse": "ĐẬP THEO NHỊP", "rgb_split": "TÁCH MÀU RGB", "letter_drop": "RƠI TỪNG CHỮ",
    "echo_trail": "VỆT BÓNG", "color_wave": "SÓNG MÀU", "blinds": "CỬA CHỚP",
}
MAX_LIST_ITEMS = 60

def html_escape(text):
    import html as _html
    return _html.escape(str(text), quote=True)

def ass_escape(text):
    return (str(text).replace("\\", "\\\\").replace("{", "｛").replace("}", "｝")
            .replace("\r\n", "\\N").replace("\n", "\\N").replace(" ", "\\h"))

def hex_to_ass_color(color, fallback="#ffffff"):
    if not HEX_COLOR_RE.match(str(color or "")): color = fallback
    return f"&H{color[5:7]}{color[3:5]}{color[1:3]}&"

def parse_text_list(raw):
    items = [ln.strip()[:120] for ln in str(raw or "").replace("\r", "").split("\n")]
    return [x for x in items if x][:MAX_LIST_ITEMS]

def current_name(cfg):
    """Chữ chính đang hiện: mục đang chọn của danh sách (nếu bật), ngược lại là ô nội dung."""
    if cfg.get("list_enabled") == "on":
        items = parse_text_list(cfg.get("text_list", ""))
        if items:
            idx = safe_int(cfg.get("list_index", 0), 0, lo=0, hi=len(items) - 1)
            return items[idx]
    return str(cfg.get("text_raw", ""))

# Phông cưới: mỗi dòng tự chọn chữ, phông, cỡ (px) và màu. Phông "" = theo phông chung.
WEDDING_MAX_LINES = 8
WEDDING_SCALE_MIN, WEDDING_SCALE_MAX = 20, 300
WEDDING_OFFSET_X, WEDDING_OFFSET_Y = 1920, 1080   # dời vị trí hàng (px), ± tối đa
# Mặc định để trống chữ (tránh bật nhầm tên của đám trước); web hiện gợi ý mờ cho từng dòng.
# Tên chú rể, tim, tên cô dâu xếp ngang cùng 1 hàng.
DEFAULT_WEDDING_LINES = [
    {"t": "", "font": "", "size": 70, "color": "#ffffff", "join": False},
    {"t": "", "font": "", "size": 120, "color": "#ffd34d", "join": False},
    {"t": "", "font": "", "size": 90, "color": "#ff4d6d", "join": True},
    {"t": "", "font": "", "size": 120, "color": "#ffd34d", "join": True},
    {"t": "", "font": "", "size": 45, "color": "#ffffff", "join": False},
]

def clean_font_name(name):
    return str(name or "").replace("\\", "").replace("{", "").replace("}", "").strip()[:80]

def sanitize_wedding_lines(raw):
    """Danh sách dòng phông cưới hợp lệ (tối đa 8 dòng) từ list hoặc chuỗi JSON của form web."""
    if isinstance(raw, str):
        try: raw = json.loads(raw)
        except Exception: raw = None
    if not isinstance(raw, list): return [dict(x) for x in DEFAULT_WEDDING_LINES]
    out = []
    for item in raw[:WEDDING_MAX_LINES]:
        if not isinstance(item, dict): continue
        color = str(item.get("color", "#ffffff"))
        out.append({"t": str(item.get("t", ""))[:80].replace("\r", "").replace("\n", " "),
                    "font": clean_font_name(item.get("font", "")),
                    "size": safe_int(item.get("size", 80), 80, lo=10, hi=300),
                    "color": color if HEX_COLOR_RE.match(color) else "#ffffff",
                    # Co ngang / dọc riêng của dòng (%), bù màn LED sai tỉ lệ; nhân thêm co chung.
                    "sx": safe_int(item.get("sx", 100), 100, lo=WEDDING_SCALE_MIN, hi=WEDDING_SCALE_MAX),
                    "sy": safe_int(item.get("sy", 100), 100, lo=WEDDING_SCALE_MIN, hi=WEDDING_SCALE_MAX),
                    # Dời vị trí cả hàng (px, + là sang phải / xuống). Dòng "cùng hàng" đi theo hàng.
                    "ox": safe_int(item.get("ox", 0), 0, lo=-WEDDING_OFFSET_X, hi=WEDDING_OFFSET_X),
                    "oy": safe_int(item.get("oy", 0), 0, lo=-WEDDING_OFFSET_Y, hi=WEDDING_OFFSET_Y),
                    # Cùng hàng với dòng trên (xếp ngang), dòng đầu thì bỏ qua.
                    "join": bool(item.get("join")) and len(out) > 0})
    return out

# Bố cục "Tiêu đề + tên": 2 hàng, mỗi hàng tự chọn phông, cỡ (px), màu, co ngang/dọc, dời vị trí
# và hiệu ứng ("" = theo hiệu ứng chung ở phần Kiểu chữ). Hàng 1 là tiêu đề (ô Tiêu đề), hàng 2 là
# tên (ô Nội dung hoặc tên đang chọn trong danh sách).
TITLE_ROW_COUNT = 2
LIST_AUTO_STEPS = (5, 8, 10, 15, 20, 30, 45, 60)  # các mốc giây của Tự chuyển tên (nút AUTO bấm vòng qua)
LIST_AUTO_MIN, LIST_AUTO_MAX = LIST_AUTO_STEPS[0], LIST_AUTO_STEPS[-1]

# Màn khoá cảm ứng: để yên N giây thì hiện logo, bấm giữ logo vài giây mới mở (tránh chạm nhầm
# lúc đang chạy show). 0 = không tự khoá (vẫn khoá tay được trong Cài đặt).
HMI_LOCK_STEPS = (0, 15, 30, 60, 120, 300)
HMI_LOCK_DEFAULT = 30
HMI_UNLOCK_HOLD = 2.0
LOGO_NAMES = ("logo.png", "logo.gif", "logo.jpg", "logo.jpeg")

def snap_lock_sec(v):
    n = safe_int(v, HMI_LOCK_DEFAULT)
    return n if n in HMI_LOCK_STEPS else min(HMI_LOCK_STEPS, key=lambda x: abs(x - n))

def lock_sec_label(n):
    if not n: return "TẮT"
    return f"{n // 60} PHÚT" if n >= 60 else f"{n} GIÂY"

def find_logo_file():
    """Logo màn khoá: file logo.png (hoặc .gif/.jpg) ở gốc USB, không có thì assets/logo.png."""
    dirs = []
    try:
        usb = find_usb_path()
        if usb: dirs.append(usb)
    except Exception:
        pass
    dirs.append(os.path.join(BASE_DIR, "assets"))
    for d in dirs:
        try:
            names = {n.lower(): n for n in os.listdir(d)}
        except OSError:
            continue
        for want in LOGO_NAMES:
            if want in names:
                return os.path.join(d, names[want])
    return None

def load_logo_image(path, max_w, max_h):
    """Ảnh logo vừa khung max_w x max_h. Có Pillow thì đọc mọi định dạng + thu nhỏ mịn; không có thì
    tk tự đọc PNG/GIF và thu nhỏ theo bội số nguyên. Lỗi gì cũng trả None (màn khoá vẽ chữ thay)."""
    if not path: return None
    try:
        from PIL import Image, ImageTk
        im = Image.open(path)
        im.thumbnail((max_w, max_h))
        return ImageTk.PhotoImage(im.convert("RGBA"))
    except Exception:
        pass
    if not path.lower().endswith((".png", ".gif")): return None
    try:
        img = tk.PhotoImage(file=path)
        f = max(1, math.ceil(max(img.width() / max_w, img.height() / max_h)))
        return img.subsample(f, f) if f > 1 else img
    except Exception:
        return None

def snap_auto_sec(v):
    """Số giây Tự chuyển tên, làm tròn về mốc gần nhất (5 giây .. 1 phút)."""
    n = safe_int(v, LIST_AUTO_MIN, lo=LIST_AUTO_MIN, hi=LIST_AUTO_MAX)
    return min(LIST_AUTO_STEPS, key=lambda x: abs(x - n))

def auto_sec_label(sec):
    return "1 phút" if sec >= 60 else f"{sec} giây"

def default_title_rows(cfg):
    size = safe_int(cfg.get("size", 80), 80, lo=10, hi=300)
    pct = safe_int(cfg.get("title_size_pct", 45), 45, lo=20, hi=100)
    tcol = str(cfg.get("title_color", "#ffffff"))
    ncol = str(cfg.get("color", "#00ffff"))
    base = {"font": "", "sx": 100, "sy": 100, "ox": 0, "oy": 0, "effect": "", "border": ""}
    return [dict(base, size=max(10, round(size * pct / 100)), color=tcol if HEX_COLOR_RE.match(tcol) else "#ffffff"),
            dict(base, size=size, color=ncol if HEX_COLOR_RE.match(ncol) else "#00ffff")]

def sanitize_title_rows(raw, cfg):
    """2 hàng của bố cục Tiêu đề + tên, hợp lệ, từ list hoặc chuỗi JSON của form web."""
    if isinstance(raw, str):
        try: raw = json.loads(raw)
        except Exception: raw = None
    defs = default_title_rows(cfg)
    if not isinstance(raw, list): return defs
    out = []
    for i in range(TITLE_ROW_COUNT):
        item = raw[i] if i < len(raw) and isinstance(raw[i], dict) else {}
        d = defs[i]
        color = str(item.get("color", d["color"]))
        eff = str(item.get("effect", ""))
        bd = str(item.get("border", ""))
        out.append({"font": clean_font_name(item.get("font", d["font"])),
                    "size": safe_int(item.get("size", d["size"]), d["size"], lo=10, hi=300),
                    "color": color if HEX_COLOR_RE.match(color) else d["color"],
                    "sx": safe_int(item.get("sx", 100), 100, lo=WEDDING_SCALE_MIN, hi=WEDDING_SCALE_MAX),
                    "sy": safe_int(item.get("sy", 100), 100, lo=WEDDING_SCALE_MIN, hi=WEDDING_SCALE_MAX),
                    "ox": safe_int(item.get("ox", 0), 0, lo=-WEDDING_OFFSET_X, hi=WEDDING_OFFSET_X),
                    "oy": safe_int(item.get("oy", 0), 0, lo=-WEDDING_OFFSET_Y, hi=WEDDING_OFFSET_Y),
                    "effect": eff if eff in TEXT_EFFECTS else "",
                    "border": bd if bd in BORDER_STYLES else ""})
    return out

def compose_text_lines(cfg):
    """[(chữ, cỡ px, màu hex, phông hoặc "", cùng hàng dòng trên, co ngang %, co dọc %, dời x, dời y)]
    theo bố cục. Độ dời là của cả hàng (lấy từ dòng đầu hàng)."""
    name = current_name(cfg)
    color = cfg.get("color", "#00ffff")
    size = safe_int(cfg.get("size", 80), 80, lo=10, hi=300)
    if cfg.get("layout") == "wedding":
        lines, row_off = [], (0, 0)
        for x in sanitize_wedding_lines(cfg.get("wedding_lines")):
            if not x["join"]: row_off = (x["ox"], x["oy"])
            if x["t"].strip(): lines.append((x["t"], x["size"], x["color"], x["font"], x["join"] and bool(lines),
                                             x["sx"], x["sy"]) + row_off)
        return lines or [(" ", size, color, "", False, 100, 100, 0, 0)]
    if cfg.get("layout") == "title_name":
        r1, r2 = sanitize_title_rows(cfg.get("title_rows"), cfg)
        lines = []
        if str(cfg.get("title_text", "")).strip():
            lines.append((str(cfg["title_text"]).strip(), r1["size"], r1["color"], r1["font"], False,
                          r1["sx"], r1["sy"], r1["ox"], r1["oy"]))
        lines.append((name, r2["size"], r2["color"], r2["font"], False, r2["sx"], r2["sy"], r2["ox"], r2["oy"]))
        return lines
    return [(ln, size, color, "", False, 100, 100, 0, 0) for ln in name.replace("\r", "").split("\n")]

def compose_text_fields(cfg):
    """Tính lại các field dẫn xuất ("ass", "display_text", "text_lines") từ cấu hình chữ.
    Gọi mỗi khi lưu từ web hoặc đổi tên trên HMI, để mọi hiệu ứng cũ (dùng "ass") lẫn mới
    (chase/giải mã dùng "text_lines") đều vẽ đúng bố cục + đúng tên đang chọn."""
    size = safe_int(cfg.get("size", 80), 80, lo=10, hi=300)
    font = str(cfg.get("font", "Arial Black"))
    color = cfg.get("color", "#00ffff")
    if not HEX_COLOR_RE.match(str(color)): color = "#00ffff"
    lines = compose_text_lines(cfg)
    border = cfg.get("border", "thick_black")
    if border not in BORDER_STYLES: border = "thick_black"
    bsize = safe_int(cfg.get("border_size", -1), -1, lo=-1, hi=BORDER_SIZE_MAX)
    bcolor = cfg.get("border_color", "#ff0000")
    lsp = safe_int(cfg.get("letter_spacing", 0), 0, lo=LETTER_SPACING_MIN, hi=LETTER_SPACING_MAX)
    if len(lines) == 1 and lines[0][1] == size and not lines[0][3] and lines[0][5] == 100 and lines[0][6] == 100 \
            and not lines[0][7] and not lines[0][8]:
        ass = build_ass_string(font, color, size, border, lines[0][0], bsize, bcolor, lsp)
    else:
        head = build_ass_string(font, color, size, border, "", bsize, bcolor, lsp)
        head = head[:head.index("}") + 1]
        parts = []
        has_ls = any(x[5] != 100 or x[6] != 100 for x in lines)
        has_off = any(x[7] or x[8] for x in lines)
        for i, (txt, fs, col, fn, join, lsx, lsy, ox, oy) in enumerate(lines):
            # Mỗi dòng ghi rõ màu (ASS giữ màu dòng trước sang dòng sau). Màu chung của chữ được
            # marquee.lua thay bằng màu cầu vồng khi bật "cầu vồng tự động". Phông riêng của dòng
            # (phông cưới) ghi \\fn cho dòng đó; dòng không chọn phông ghi lại phông chung.
            ftag = f"\\fn{fn or font}" if any(x[3] for x in lines) else ""
            ctag = f"\\c{hex_to_ass_color(col, color)}"
            # Co ngang/dọc riêng: \\lsx\\lsy là thẻ riêng, marquee.lua đổi ra \\fscx\\fscy × co chung.
            if has_ls: ctag += f"\\lsx{lsx}\\lsy{lsy}"
            # Dời cả hàng: \\lpx\\lpy ở đầu hàng, marquee.lua tách hàng ra event riêng rồi cộng vào \\pos.
            if has_off and not join: ctag += f"\\lpx{ox}\\lpy{oy}"
            # Dòng "cùng hàng" nối ngang sau dòng trên, cách 1 khoảng trắng; còn lại xuống dòng.
            sep = "" if i == 0 else ("\\h" if join else "\\N")
            parts.append(f"{sep}{{{ftag}\\fs{fs}{ctag}}}{ass_escape(txt)}")
        ass = head + "".join(parts) + "{\\r}"
    cfg["ass"] = ass
    cfg["display_text"] = "".join(("" if i == 0 else (" " if x[4] else "\n")) + x[0] for i, x in enumerate(lines))
    has_fn = any(x[3] for x in lines)
    has_ls = any(x[5] != 100 or x[6] != 100 for x in lines)
    has_off = any(x[7] or x[8] for x in lines)
    cfg["text_lines"] = [dict({"t": t, "fs": fs, "c": hex_to_ass_color(c, color)},
                              **({"fn": fn or font} if has_fn else {}), **({"j": True} if join else {}),
                              **({"sx": lsx, "sy": lsy} if has_ls else {}),
                              **({"ox": ox, "oy": oy} if has_off else {}))
                         for t, fs, c, fn, join, lsx, lsy, ox, oy in lines]
    # Bố cục Tiêu đề + tên: mỗi hàng 1 event riêng với hiệu ứng riêng (marquee.lua vẽ từng hàng).
    if cfg.get("layout") == "title_name":
        rows_cfg = sanitize_title_rows(cfg.get("title_rows"), cfg)
        rows = []
        has_title = bool(str(cfg.get("title_text", "")).strip())
        for k, (t, fs, col, fn, join, lsx, lsy, ox, oy) in enumerate(lines):
            rc = rows_cfg[k if has_title else 1]
            f = fn or font
            rb = rc["border"] or border  # kiểu viền riêng của hàng, "" = theo kiểu viền chung
            head = build_ass_string(f, col if HEX_COLOR_RE.match(str(col)) else color, fs, rb, "", bsize, bcolor, lsp)
            head = head[:head.index("}") + 1]
            scaled = lsx != 100 or lsy != 100
            ls = f"{{\\lsx{lsx}\\lsy{lsy}}}" if scaled else ""
            tl = dict({"t": t, "fs": fs, "c": hex_to_ass_color(col, color), "fn": f}, **({"sx": lsx, "sy": lsy} if scaled else {}))
            rows.append({"ass": head + ls + ass_escape(t) + "{\\r}", "text_lines": [tl], "display_text": t,
                         "fs": fs, "sy": lsy, "ox": ox, "oy": oy, "effect": rc["effect"], "border": rb, "color": col, "font": f})
        cfg["rows"] = rows
    else:
        cfg.pop("rows", None)
    return cfg

def save_config_fields(updates, recompose=False, persist=True):
    """Như save_config_field nhưng ghi nhiều field 1 lần (atomic), có thể dựng lại chữ.
    persist=False: chỉ ghi file đang chạy, không ghi USB (tự chuyển tên vài giây 1 lần, đỡ mòn USB)."""
    cfg = load_config()
    cfg.update(updates)
    if recompose:
        compose_text_fields(cfg)
    atomic_write_json(JSON_FILE, cfg)
    if not persist:
        return cfg
    try:
        usb_path = find_usb_path()
        if usb_path:
            atomic_write_json(os.path.join(usb_path, "haituevent_config.json"), cfg)
    except Exception:
        pass
    return cfg

# ------------------------------------------------------------------ căn chỉnh cảm ứng
# Màn 3.5" (tft35a, chip ADS7846) đi qua X bằng driver evdev. Căn bằng thuộc tính chuẩn của X
# "Coordinate Transformation Matrix" (evdev lẫn libinput đều có), đặt bằng cách gọi thẳng libXi
# qua ctypes (Pi không cần cài lệnh xinput); có lệnh xinput thì dùng làm dự phòng.
# Ma trận được lưu trong cấu hình (key "touch_cal") nên đi kèm file haituevent_config.json trên
# USB: phân vùng hệ thống bị khoá chỉ đọc vẫn không mất, mỗi lần khởi động app tự áp lại.
TOUCH_PROP = "Coordinate Transformation Matrix"
TOUCH_IDENTITY = [1.0, 0.0, 0.0, 0.0, 1.0, 0.0, 0.0, 0.0, 1.0]
TOUCH_NAME_RE = re.compile(r"ads7846|xpt2046|touch|stmpe|ft5x|goodix|ili2|tsc2007", re.I)

# ---- bản ctypes (không cần lệnh xinput): gọi thẳng libX11 + libXi ----

class _XIDeviceInfo(ctypes.Structure):
    _fields_ = [("deviceid", ctypes.c_int), ("name", ctypes.c_char_p), ("use", ctypes.c_int),
                ("attachment", ctypes.c_int), ("enabled", ctypes.c_int), ("num_classes", ctypes.c_int),
                ("classes", ctypes.c_void_p)]

_XI_LIBS = None

def _xi_libs():
    """(libX11, libXi) hoặc None nếu máy không có thư viện."""
    global _XI_LIBS
    if _XI_LIBS is None:
        try:
            x11 = ctypes.CDLL(ctypes.util.find_library("X11") or "libX11.so.6")
            xi = ctypes.CDLL(ctypes.util.find_library("Xi") or "libXi.so.6")
            x11.XOpenDisplay.restype = ctypes.c_void_p
            x11.XOpenDisplay.argtypes = [ctypes.c_char_p]
            x11.XCloseDisplay.argtypes = [ctypes.c_void_p]
            x11.XSync.argtypes = [ctypes.c_void_p, ctypes.c_int]
            x11.XInternAtom.restype = ctypes.c_ulong
            x11.XInternAtom.argtypes = [ctypes.c_void_p, ctypes.c_char_p, ctypes.c_int]
            x11.XFree.argtypes = [ctypes.c_void_p]
            xi.XIQueryVersion.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.c_int), ctypes.POINTER(ctypes.c_int)]
            xi.XIQueryDevice.restype = ctypes.POINTER(_XIDeviceInfo)
            xi.XIQueryDevice.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.POINTER(ctypes.c_int)]
            xi.XIFreeDeviceInfo.argtypes = [ctypes.POINTER(_XIDeviceInfo)]
            xi.XIGetProperty.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_ulong, ctypes.c_long, ctypes.c_long,
                                         ctypes.c_int, ctypes.c_ulong, ctypes.POINTER(ctypes.c_ulong),
                                         ctypes.POINTER(ctypes.c_int), ctypes.POINTER(ctypes.c_ulong),
                                         ctypes.POINTER(ctypes.c_ulong), ctypes.POINTER(ctypes.c_void_p)]
            xi.XIChangeProperty.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_ulong, ctypes.c_ulong,
                                            ctypes.c_int, ctypes.c_int, ctypes.c_void_p, ctypes.c_int]
            _XI_LIBS = (x11, xi)
        except (OSError, AttributeError):
            _XI_LIBS = False
    return _XI_LIBS or None

class _XDisplay:
    def __enter__(self):
        libs = _xi_libs()
        if not libs:
            raise OSError("no libXi")
        self.x11, self.xi = libs
        self.dpy = self.x11.XOpenDisplay(None)
        if not self.dpy:
            raise OSError("cannot open display")
        major, minor = ctypes.c_int(2), ctypes.c_int(0)
        if self.xi.XIQueryVersion(self.dpy, ctypes.byref(major), ctypes.byref(minor)) != 0:
            self.x11.XCloseDisplay(self.dpy)
            raise OSError("no XInput2")
        return self
    def __exit__(self, *exc):
        self.x11.XCloseDisplay(self.dpy)
        return False
    def devices(self):
        """[(id, tên)] các thiết bị trỏ con (slave pointer) đang bật."""
        n = ctypes.c_int(0)
        info = self.xi.XIQueryDevice(self.dpy, 0, ctypes.byref(n))  # 0 = XIAllDevices
        out = []
        try:
            for i in range(n.value):
                d = info[i]
                if d.use == 3 and d.enabled:  # 3 = XISlavePointer
                    out.append((d.deviceid, (d.name or b"").decode("utf-8", "replace")))
        finally:
            if info:
                self.xi.XIFreeDeviceInfo(info)
        return out
    def device_id(self, name):
        for did, dname in self.devices():
            if dname == name:
                return did
        return None
    def get_matrix(self, did):
        prop = self.x11.XInternAtom(self.dpy, TOUCH_PROP.encode(), 1)
        if not prop:
            return None
        t, fmt, n, after, data = ctypes.c_ulong(), ctypes.c_int(), ctypes.c_ulong(), ctypes.c_ulong(), ctypes.c_void_p()
        if self.xi.XIGetProperty(self.dpy, did, prop, 0, 9, 0, 0, ctypes.byref(t), ctypes.byref(fmt),
                                 ctypes.byref(n), ctypes.byref(after), ctypes.byref(data)) != 0:
            return None
        try:
            if fmt.value != 32 or n.value != 9 or not data.value:
                return None
            # Với XI2, dữ liệu format 32 nằm liền 32 bit một (không phải long như Xlib cổ điển).
            raw = ctypes.string_at(data.value, 9 * 4)
            return list(struct.unpack("=9f", raw))
        finally:
            if data.value:
                self.x11.XFree(data)
    def set_matrix(self, did, m):
        prop = self.x11.XInternAtom(self.dpy, TOUCH_PROP.encode(), 0)
        ftype = self.x11.XInternAtom(self.dpy, b"FLOAT", 0)
        buf = ctypes.create_string_buffer(struct.pack("=9f", *[float(v) for v in m]), 9 * 4)
        self.xi.XIChangeProperty(self.dpy, did, prop, ftype, 32, 0, buf, 9)  # 0 = PropModeReplace
        self.x11.XSync(self.dpy, 0)
        return self.get_matrix(did) is not None

def _xinput(args, timeout=3):
    try:
        r = subprocess.run(["xinput"] + args, capture_output=True, text=True, timeout=timeout)
        return r.returncode, r.stdout
    except (OSError, subprocess.SubprocessError):
        return None, ""  # máy chưa có lệnh xinput

def list_pointer_devices():
    """Tên các thiết bị trỏ trong X. Ưu tiên gọi thẳng libXi; máy nào có lệnh xinput thì dùng làm dự phòng."""
    try:
        with _XDisplay() as d:
            return [n for _, n in d.devices()]
    except OSError:
        pass
    code, out = _xinput(["list", "--name-only"])
    return [n.strip() for n in out.splitlines() if n.strip()] if code == 0 else []

def find_touch_device(preferred=None):
    """Tên thiết bị cảm ứng trong X, None nếu không thấy."""
    names = list_pointer_devices()
    if preferred and preferred in names:
        return preferred
    for n in names:
        if TOUCH_NAME_RE.search(n) and "xtest" not in n.lower():
            return n
    # Máy kiosk chỉ có 1 thiết bị trỏ thật (màn cảm ứng) thì lấy luôn nó.
    real = [n for n in names if "xtest" not in n.lower() and "virtual core" not in n.lower()
            and not re.search(r"keyboard|mouse|consumer|system control|power button", n, re.I)]
    return real[0] if len(real) == 1 else None

def get_touch_matrix(dev):
    try:
        with _XDisplay() as d:
            did = d.device_id(dev)
            if did is not None:
                return d.get_matrix(did)
    except OSError:
        pass
    code, out = _xinput(["list-props", dev])
    if code != 0:
        return None
    for line in out.splitlines():
        if TOUCH_PROP in line and ":" in line:
            try:
                vals = [float(v) for v in line.split(":", 1)[1].split(",")]
            except ValueError:
                return None
            return vals if len(vals) == 9 else None
    return None

def set_touch_matrix(dev, m):
    try:
        with _XDisplay() as d:
            did = d.device_id(dev)
            if did is not None:
                return d.set_matrix(did, m)
    except OSError:
        pass
    code, _ = _xinput(["set-prop", dev, TOUCH_PROP] + [f"{float(v):.6f}" for v in m])
    return code == 0

def valid_touch_matrix(m):
    try:
        m = [float(v) for v in m]
    except (TypeError, ValueError):
        return False
    if len(m) != 9 or any(math.isnan(v) or math.isinf(v) for v in m):
        return False
    if m[6:] != [0.0, 0.0, 1.0]:
        return False
    # Ma trận hợp lý chỉ co giãn/xê dịch/xoay nhẹ quanh màn; số quá lớn = căn hỏng.
    det = m[0] * m[4] - m[1] * m[3]
    return abs(det) > 0.2 and all(abs(v) <= 3.0 for v in m[:6])

def _solve3(a, b):
    """Giải hệ 3x3 a·x = b (khử Gauss có chọn trụ). None nếu suy biến."""
    a = [row[:] + [b[i]] for i, row in enumerate(a)]
    for col in range(3):
        piv = max(range(col, 3), key=lambda r: abs(a[r][col]))
        if abs(a[piv][col]) < 1e-12:
            return None
        a[col], a[piv] = a[piv], a[col]
        for r in range(3):
            if r != col:
                f = a[r][col] / a[col][col]
                a[r] = [x - f * y for x, y in zip(a[r], a[col])]
    return [a[i][3] / a[i][i] for i in range(3)]

def fit_touch_matrix(raw, target):
    """Tìm ma trận biến đổi (toạ độ chuẩn hoá 0..1) đưa điểm chạm `raw` về đúng `target`
    theo bình phương nhỏ nhất. Trả (ma trận 9 số, sai số lớn nhất) hoặc (None, None)."""
    if len(raw) < 3 or len(raw) != len(target):
        return None, None
    ata = [[0.0] * 3 for _ in range(3)]
    atx = [0.0] * 3
    aty = [0.0] * 3
    for (rx, ry), (tx, ty) in zip(raw, target):
        v = (rx, ry, 1.0)
        for i in range(3):
            for j in range(3):
                ata[i][j] += v[i] * v[j]
            atx[i] += v[i] * tx
            aty[i] += v[i] * ty
    row_x, row_y = _solve3(ata, atx), _solve3(ata, aty)
    if row_x is None or row_y is None:
        return None, None
    m = row_x + row_y + [0.0, 0.0, 1.0]
    err = max(math.hypot(row_x[0] * rx + row_x[1] * ry + row_x[2] - tx,
                         row_y[0] * rx + row_y[1] * ry + row_y[2] - ty)
              for (rx, ry), (tx, ty) in zip(raw, target))
    return m, err

def apply_saved_touch_calibration(cfg):
    """Áp ma trận đã lưu (nếu có). Trả True khi đã áp."""
    cal = cfg.get("touch_cal") if isinstance(cfg, dict) else None
    if not isinstance(cal, dict) or not valid_touch_matrix(cal.get("matrix")):
        return False
    dev = find_touch_device(cal.get("device"))
    if not dev:
        logging.warning("Khong tim thay thiet bi cam ung de ap can chinh")
        return False
    return set_touch_matrix(dev, cal["matrix"])

# Bộ giá trị mặc định của TOÀN BỘ phần "chữ VJ" (không đụng tới mode/w/h/x/y/scale_mode —
# những field đó thuộc phần Mapping video, nút Reset không nên xoá luôn cấu hình mapping
# đã căn chỉnh công phu cho từng màn LED). Dùng cho nút "↺ Reset cài đặt chữ".
DEFAULT_TEXT_FIELDS = {
    "effect": "static", "speed": 5, "text_raw": "Màn Hình Led Hải Tú",
    "font": "Arial Black", "color": "#00ffff", "size": 80, "border": "thick_black",
    "border_size": -1, "border_color": "#ff0000", "letter_spacing": 0,
    "text_color_mode": "fixed", "color_cycle_seconds": 24,
    "pos_mode": "anchor", "pos_v": "bottom", "pos_h": "center", "pos_margin": 80,
    "text_pos_x": 960, "text_pos_y": 1000,
    "fade": "on", "fade_duration": 0.3,
    "text_x1": 0, "text_y1": 0, "text_x2": 1920, "text_y2": 1080,
    "text_scale_x": 100, "text_scale_y": 100,
    "text_auto_fit": "on",
    "chase_width": 2, "show_mode": "always", "text_live": "in",
    "layout": "single", "title_text": "", "sub_text": "", "title_size_pct": 45, "title_color": "#ffffff",
    "wedding_lines": DEFAULT_WEDDING_LINES,
    "list_enabled": "off", "text_list": "", "list_index": 0,
    "list_auto": "off", "list_auto_sec": 5,
}

def get_network_info():
    """Lấy IP LAN thật (không phải 127.0.0.1), hostname, và SSID Wi-Fi nếu có."""
    info = {"hostname": "N/A", "ip": "N/A", "ssid": None}
    try:
        info["hostname"] = socket.gethostname()
    except Exception:
        pass
    info["ip"] = get_local_ip()
    try:
        r = subprocess.run(["iwgetid", "-r"], capture_output=True, text=True, timeout=1)
        ssid = r.stdout.strip()
        if ssid:
            info["ssid"] = ssid
    except Exception:
        pass
    return info

def _read_cpu_times():
    try:
        with open("/proc/stat", "r", encoding="ascii") as f:
            fields = f.readline().split()
        if not fields or fields[0] != "cpu":
            return None
        values = [int(value) for value in fields[1:9]]
        if len(values) < 4:
            return None
        return sum(values), values[3] + (values[4] if len(values) > 4 else 0)
    except (OSError, ValueError):
        return None

def _cpu_percent_from_samples(before, after):
    total_delta = after[0] - before[0]
    idle_delta = after[1] - before[1]
    if total_delta <= 0:
        return None
    return round(clamp((total_delta - idle_delta) * 100 / total_delta, 0, 100), 1)

def get_system_cpu_percent():
    before = _read_cpu_times()
    if before is None:
        return None
    time.sleep(0.2)
    after = _read_cpu_times()
    if after is None:
        return None
    return _cpu_percent_from_samples(before, after)

def get_mpv_fps():
    if not hasattr(socket, "AF_UNIX"):
        return None
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
            client.settimeout(0.3)
            client.connect(MPV_SOCKET)
            request = json.dumps({
                "command": ["get_property", "estimated-vf-fps"],
                "request_id": 1,
            }) + "\n"
            client.sendall(request.encode("utf-8"))
            response = b""
            while b"\n" not in response:
                chunk = client.recv(4096)
                if not chunk:
                    return None
                response += chunk
    except (OSError, socket.timeout):
        return None

    for line in response.splitlines():
        try:
            message = json.loads(line.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            continue
        if message.get("request_id") == 1 and message.get("error") == "success":
            try:
                fps = float(message.get("data"))
            except (TypeError, ValueError):
                return None
            return round(fps, 1) if math.isfinite(fps) and fps > 0 else None
    return None

def atomic_write_json(path, data):
    """Ghi JSON an toàn: ghi ra file tạm rồi rename, tránh marquee.lua đọc
    trúng file đang ghi dở (torn read) khi nó poll file mỗi giây."""
    d = os.path.dirname(path) or "."
    fd, tmp_path = tempfile.mkstemp(dir=d, prefix=".led_mapping_", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(data, f)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp_path, path)
    except Exception:
        try: os.remove(tmp_path)
        except OSError: pass
        raise

def load_config():
    """Đọc toàn bộ cấu hình hiện tại từ led_mapping.json, trả về {} nếu chưa có/lỗi."""
    try:
        if os.path.exists(JSON_FILE):
            with open(JSON_FILE, "r", encoding="utf-8") as f:
                return json.load(f)
    except Exception:
        pass
    return {}

def save_config_field(key, value):
    """Cập nhật 1 field trong led_mapping.json mà KHÔNG làm mất các field khác (đọc-sửa-ghi
    atomic) — dùng cho các cài đặt lưu từ màn hình cảm ứng (ví dụ nút SIZE) thay vì từ form
    web đầy đủ. Đồng thời lưu bản dự phòng ra USB nếu đang có USB cắm, để không mất khi mất điện."""
    cfg = load_config()
    cfg[key] = value
    atomic_write_json(JSON_FILE, cfg)
    try:
        usb_path = find_usb_path()
        if usb_path:
            atomic_write_json(os.path.join(usb_path, "haituevent_config.json"), cfg)
    except Exception:
        pass

def probe_video(path):
    """Lấy codec video, thời lượng (giây), dung lượng (byte) của 1 file video qua ffprobe.
    An toàn tuyệt đối: bất kỳ lỗi gì (file hỏng, thiếu ffprobe, timeout...) đều trả về giá
    trị mặc định thay vì làm crash cả danh sách file."""
    info = {"codec": "?", "duration": 0.0, "size": 0}
    try:
        info["size"] = os.path.getsize(path)
    except OSError:
        pass
    try:
        r = subprocess.run(
            ["ffprobe", "-v", "error", "-select_streams", "v:0",
             "-show_entries", "stream=codec_name:format=duration",
             "-of", "json", path],
            capture_output=True, text=True, timeout=5
        )
        data = json.loads(r.stdout)
        streams = data.get("streams", [])
        if streams:
            info["codec"] = streams[0].get("codec_name") or "?"
        fmt = data.get("format", {})
        if fmt.get("duration"):
            info["duration"] = float(fmt["duration"])
    except Exception:
        pass
    return info

def list_files_with_info():
    """Liệt kê toàn bộ video/ảnh theo từng danh mục kèm thông tin — dùng cho
    tab Quản Lý File trên web. CHỈ gọi khi người dùng thực sự mở tab đó (qua AJAX riêng),
    KHÔNG gọi trong luồng render trang chính, vì probe từng file bằng ffprobe có thể mất
    vài trăm ms/file — gọi trong do_GET chính sẽ làm chậm MỌI lần load trang, kể cả khi
    chỉ lưu chữ VJ, không liên quan gì tới video."""
    usb_path = find_usb_path()
    result = {}
    if not usb_path:
        return result
    for cat in CATEGORIES:
        media_files = get_media_files_from_folder(usb_path, cat, include_images=True)
        items = []
        for v in media_files:
            if v.lower().endswith(IMAGE_EXTENSIONS):
                try:
                    size = os.path.getsize(v)
                except OSError:
                    size = 0
                info = {"codec": "Ảnh", "duration": 10.0, "size": size}
            else:
                info = probe_video(v)
            items.append({
                "name": os.path.basename(v),
                "codec": info["codec"],
                "duration": info["duration"],
                "size": info["size"],
            })
        result[cat] = items
    return result

class ChunkedBodyReader:
    """Bọc rfile để tự giải mã HTTP Transfer-Encoding: chunked, cho phép dùng chung logic
    .read(n) như trường hợp có Content-Length cố định.
    FIX BUG (nguyên nhân "ERR_CONNECTION_RESET" khi upload video): 1 số trình duyệt gửi
    form-data file lớn bằng chunked encoding thay vì tính Content-Length trước. Python
    http.server KHÔNG tự giải mã chunked cho request đến — nếu code chỉ đọc theo
    Content-Length (lúc đó là 0 hoặc thiếu), server dừng đọc ngay trong khi trình duyệt
    vẫn đang gửi dữ liệu dở dang -> trình duyệt phát hiện bất thường và tự RESET kết nối.
    Đã kiểm thử độc lập với nhiều kích thước chunk khác nhau trước khi tích hợp."""
    def __init__(self, rfile):
        self.rfile = rfile
        self._chunk_remaining = 0
        self._done = False

    def read(self, n):
        if self._done or n <= 0:
            return b""
        out = b""
        while len(out) < n:
            if self._chunk_remaining == 0:
                size_line = self.rfile.readline()
                if not size_line:
                    self._done = True
                    break
                size_line = size_line.split(b";")[0].strip()
                if not size_line:
                    continue
                try:
                    self._chunk_remaining = int(size_line, 16)
                except ValueError:
                    self._done = True
                    break
                if self._chunk_remaining == 0:
                    self.rfile.readline()
                    self._done = True
                    break
            to_read = min(n - len(out), self._chunk_remaining)
            data = self.rfile.read(to_read)
            if not data:
                self._done = True
                break
            out += data
            self._chunk_remaining -= len(data)
            if self._chunk_remaining == 0:
                self.rfile.read(2)  # bỏ \r\n cuối mỗi chunk
        return out

def stream_multipart_upload(rfile, content_length, boundary, dest_path_fn,
                             field_name="video_file", capture_fields=None, max_bytes=500_000_000,
                             chunk_size=256 * 1024):
    """Đọc 1 request multipart/form-data theo dòng chảy (KHÔNG load hết vào RAM) — bắt buộc
    cho upload video vì file có thể vài trăm MB, load hết vào RAM trên Pi dễ gây tràn bộ nhớ.
    - Field text nhỏ có tên nằm trong `capture_fields` (vd "category") được đọc và giữ lại
      trong bộ nhớ (rất nhỏ, không sao) — PHẢI được gửi TRƯỚC field file trong form HTML để
      dest_path_fn biết đường dẫn đích khi tới lượt field file.
    - Field file đích (tên = `field_name`) được ghi thẳng ra đĩa từng khối nhỏ.
    Đã kiểm thử độc lập với nhiều kích thước chunk (kể cả đọc từng 1 byte), tên file có dấu
    tiếng Việt, và giới hạn max_bytes. Trả về (filename, bytes_written, error, captured_fields,
    total_read) — total_read là số byte ĐÃ đọc từ rfile, bắt buộc phải dùng để xả (drain) hết
    phần dữ liệu còn sót lại (content_length - total_read) trước khi gửi response, nếu hàm này
    dừng đọc sớm (ví dụ phát hiện lỗi ngay sau khi đọc headers, trước khi đọc hết file) — nếu
    không, client (trình duyệt) vẫn còn đang gửi dở dữ liệu trong khi server đã đóng kết nối,
    gây lỗi ERR_CONNECTION_RESET phía trình duyệt."""
    boundary_bytes = b"--" + boundary.encode("utf-8")
    buf = b""
    total_read = 0
    state = "seek_part"
    filename = None
    out_f = None
    dest_path = None
    bytes_written = 0
    error = None
    captured = {}
    cur_name = None
    cur_is_target = False
    cur_capture = False
    capture_buf = b""

    try:
        while total_read < content_length:
            to_read = min(chunk_size, content_length - total_read)
            chunk = rfile.read(to_read)
            if not chunk:
                break
            total_read += len(chunk)
            buf += chunk

            progressed = True
            while progressed:
                progressed = False

                if state == "seek_part":
                    idx = buf.find(boundary_bytes)
                    if idx == -1:
                        if len(buf) > len(boundary_bytes):
                            buf = buf[-len(boundary_bytes):]
                        break
                    buf = buf[idx + len(boundary_bytes):]
                    state = "headers"
                    progressed = True

                elif state == "headers":
                    hdr_end = buf.find(b"\r\n\r\n")
                    if hdr_end == -1:
                        break
                    headers_blob = buf[:hdr_end].decode("utf-8", errors="replace")
                    buf = buf[hdr_end + 4:]
                    m_name = MULTIPART_NAME_RE.search(headers_blob)
                    cur_name = m_name.group(1) if m_name else None
                    m_file = MULTIPART_FILENAME_RE.search(headers_blob)
                    part_filename = m_file.group(1) if m_file else None

                    if cur_name == field_name and part_filename:
                        filename = part_filename
                        dest_path = dest_path_fn(filename, captured)
                        if not dest_path:
                            error = "khong xac dinh duoc noi luu file"
                            state = "done"
                        else:
                            out_f = open(dest_path, "wb")
                            cur_is_target = True
                            cur_capture = False
                            state = "body"
                    elif capture_fields and cur_name in capture_fields:
                        cur_is_target = False
                        cur_capture = True
                        capture_buf = b""
                        state = "body"
                    else:
                        cur_is_target = False
                        cur_capture = False
                        state = "body"
                    progressed = True

                elif state == "body":
                    idx = buf.find(boundary_bytes)
                    if idx == -1:
                        keep = len(boundary_bytes) + 4
                        if len(buf) > keep:
                            data = buf[:-keep]
                            if cur_is_target and out_f:
                                out_f.write(data)
                                bytes_written += len(data)
                                if bytes_written > max_bytes:
                                    raise ValueError("File qua lon (vuot gioi han cho phep)")
                            elif cur_capture:
                                capture_buf += data
                            buf = buf[-keep:]
                        break
                    else:
                        data = buf[:idx]
                        if data.endswith(b"\r\n"):
                            data = data[:-2]
                        if cur_is_target and out_f:
                            out_f.write(data)
                            bytes_written += len(data)
                            if bytes_written > max_bytes:
                                raise ValueError("File qua lon (vuot gioi han cho phep)")
                        elif cur_capture:
                            capture_buf += data
                            captured[cur_name] = capture_buf.decode("utf-8", errors="replace")
                        buf = buf[idx + len(boundary_bytes):]
                        if cur_is_target:
                            state = "done"
                        else:
                            state = "headers_or_end"
                        progressed = True

                elif state == "headers_or_end":
                    if buf.startswith(b"--"):
                        state = "done"
                        progressed = True
                    elif buf.startswith(b"\r\n"):
                        buf = buf[2:]
                        state = "headers"
                        progressed = True
                    elif len(buf) < 2:
                        break
                    else:
                        state = "headers"
                        progressed = True

                elif state == "done":
                    break
            if state == "done":
                break
    except Exception as e:
        error = str(e)
    finally:
        if out_f:
            out_f.close()

    if state != "done" and not error:
        error = "khong tim thay file trong du lieu upload (thieu field hoac sai dinh dang)"
        filename = None

    return filename, bytes_written, error, captured, total_read

def parse_multipart_file(content_type, body, field_name):
    """Parser multipart/form-data tự viết tối giản, chỉ để lấy 1 file field.
    Không dùng module cgi vì cgi.FieldStorage ĐÃ BỊ GỠ BỎ HOÀN TOÀN khỏi Python 3.13
    (PEP 594) — thiết bị đang chạy 3.13 (thấy trong __pycache__/*cpython-313*) nên
    cgi.FieldStorage sẽ ImportError ngay lập tức nếu dùng."""
    if not content_type or "multipart/form-data" not in content_type:
        return None, None
    boundary = None
    for part in content_type.split(";"):
        part = part.strip()
        if part.startswith("boundary="):
            boundary = part[len("boundary="):].strip('"')
    if not boundary:
        return None, None
    boundary_bytes = ("--" + boundary).encode("utf-8")
    for chunk in body.split(boundary_bytes):
        if not chunk or chunk in (b"--\r\n", b"--", b"\r\n"):
            continue
        if chunk.startswith(b"\r\n"):
            chunk = chunk[2:]
        header_end = chunk.find(b"\r\n\r\n")
        if header_end == -1:
            continue
        headers_blob = chunk[:header_end].decode("utf-8", errors="replace")
        content = chunk[header_end + 4:]
        if content.endswith(b"\r\n"):
            content = content[:-2]
        if f'name="{field_name}"' in headers_blob:
            m = MULTIPART_FILENAME_RE.search(headers_blob)
            filename = m.group(1) if m else None
            return filename, content
    return None, None

logging.basicConfig(filename=LOG_FILE, level=logging.INFO, format='%(asctime)s - %(levelname)s - %(message)s')
AUTH_KEY = "Basic " + base64.b64encode(b"admin:123456").decode("utf-8")

def get_available_fonts():
    # Quét font từ thư mục hệ thống và thư mục Font trong USB.
    # Ưu tiên các font đậm/nổi khối phù hợp hiển thị LED, kèm vài font Linux
    # gần như chắc chắn có sẵn (DejaVu/Liberation/Noto) để không bị libass
    # âm thầm fallback về font mặc định khi font Windows không tồn tại trên máy.
    fonts = [
        "Arial Black", "Arial", "Impact", "Tahoma", "Verdana", "Comic Sans MS",
        "Bebas Neue", "Oswald", "Anton", "Montserrat", "Roboto", "Open Sans",
        "DejaVu Sans Bold", "Liberation Sans Bold", "FreeSans Bold", "Noto Sans Bold",
    ]
    usb_path = find_usb_path()
    if usb_path:
        usb_fonts = os.path.join(usb_path, "Fonts")
        if os.path.exists(usb_fonts):
            for f in os.listdir(usb_fonts):
                if f.lower().endswith((".ttf", ".otf")):
                    name = os.path.splitext(f)[0]
                    if name not in fonts: fonts.append(name)
    return fonts

def sync_usb_config():
    usb_path = find_usb_path()
    if usb_path:
        usb_cfg = os.path.join(usb_path, "haituevent_config.json")
        if os.path.exists(usb_cfg):
            try:
                tmp_path = JSON_FILE + ".tmp"
                shutil.copy(usb_cfg, tmp_path)
                os.replace(tmp_path, JSON_FILE)  # atomic, tránh marquee.lua đọc file dở
            except Exception:
                pass

HTML_TEMPLATE = """<!DOCTYPE html>
<html lang="vi">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>VJ Text Studio - HaiTuEvent.com</title>
<style>
    * { box-sizing: border-box; } /* màu viết thẳng (không dùng biến CSS) để chạy cả trình duyệt cũ */
    body { font-family: -apple-system, 'Segoe UI', Roboto, 'Helvetica Neue', Arial, sans-serif; background: #0b1020; color: #e6edf7;
           margin: 0; padding: 0 0 96px; font-size: 15px; -webkit-text-size-adjust: 100%; }
    .topbar { position: sticky; top: 0; z-index: 50; background: rgba(11,16,32,.96); border-bottom: 1px solid #26324d; }
    .brand { max-width: 760px; margin: 0 auto; display: flex; align-items: center; gap: 10px; padding: 12px 14px 8px; }
    .brand-logo { width: 34px; height: 34px; border-radius: 10px; background: #0ea5e9; color: #fff; font-weight: 800;
                  display: flex; align-items: center; justify-content: center; font-size: 15px; letter-spacing: .5px; }
    .brand-name { font-weight: 800; font-size: 16px; line-height: 1.1; }
    .brand-sub { color: #8b9bb8; font-size: 12px; }
    .version-tag { margin-left: auto; padding: 3px 9px; border: 1px solid #26324d; border-radius: 999px; color: #8b9bb8; font-size: 12px; font-weight: 700; }
    .tabs { max-width: 760px; margin: 0 auto; display: flex; gap: 6px; padding: 0 12px 10px; overflow-x: auto; }
    .tab { flex: 1; min-width: 78px; text-align: center; padding: 9px 6px; border-radius: 10px; font-weight: 700; font-size: 13px;
           color: #8b9bb8; background: #121a2e; border: 1px solid #26324d; cursor: pointer; white-space: nowrap; }
    .tab .ico { display: block; font-size: 17px; line-height: 1.2; }
    .tab.active { color: #04131a; background: #22d3ee; border-color: #22d3ee; }
    .panel-container { max-width: 760px; margin: 0 auto; padding: 14px 12px; }
    .panel { display: none; }
    .panel.active { display: block; }
    .card { background: #121a2e; border: 1px solid #26324d; border-radius: 14px; margin-bottom: 14px; overflow: hidden; }
    .card-head { display: flex; align-items: center; gap: 10px; padding: 13px 16px; border-bottom: 1px solid #26324d; }
    .card-head h3 { margin: 0; font-size: 15px; font-weight: 800; letter-spacing: .2px; }
    .card-head p { margin: 2px 0 0; color: #8b9bb8; font-size: 12px; font-weight: 500; }
    .card-head .num { width: 26px; height: 26px; border-radius: 8px; background: #18223a; color: #22d3ee;
                      display: flex; align-items: center; justify-content: center; font-weight: 800; font-size: 13px; flex: 0 0 26px; }
    .card-body { padding: 14px 16px 4px; }
    .card.fold .card-head { cursor: pointer; border-bottom-color: transparent; }
    .card.fold .card-head:after { content: '▾'; margin-left: auto; color: #8b9bb8; font-size: 16px; }
    .card.fold.open .card-head { border-bottom-color: #26324d; }
    .card.fold.open .card-head:after { content: '▴'; }
    .card.fold .card-body { display: none; }
    .card.fold.open .card-body { display: block; }
    .card.master { border-left: 4px solid; }
    label { font-size: 12px; font-weight: 700; color: #8b9bb8; display: block; margin-bottom: 6px; text-transform: uppercase; letter-spacing: .3px; }
    input, select, textarea { width: 100%; min-height: 44px; padding: 10px 12px; margin-bottom: 14px; border-radius: 10px; border: 1px solid #26324d;
                    background: #0b1224; color: #e6edf7; font-weight: 600; font-size: 15px; font-family: inherit; }
    input:focus, select:focus, textarea:focus { outline: none; border-color: #22d3ee; }
    input[type="color"] { height: 44px; padding: 3px; cursor: pointer; }
    input[type="file"] { padding: 9px; font-size: 13px; }
    textarea { line-height: 1.5; }
    .row { display: flex; gap: 12px; flex-wrap: wrap; }
    .row > div { flex: 1; min-width: 140px; }
    .hint { margin: -6px 0 14px; color: #8b9bb8; font-size: 12.5px; line-height: 1.45; }
    .sub { background: #18223a; border: 1px solid #26324d; border-radius: 12px; padding: 12px 12px 0; margin-bottom: 14px; }
    .btn { display: inline-block; width: 100%; min-height: 46px; padding: 12px; border: 0; border-radius: 10px; font-weight: 800; font-size: 14px;
           cursor: pointer; color: #fff; background: #18223a; font-family: inherit; }
    .btn-accent { background: #0ea5e9; }
    .btn-ok { background: #15803d; }
    .btn-warn { background: #c2410c; }
    .btn-danger { background: transparent; border: 1px solid #7f1d1d; color: #fca5a5; }
    .btn-ghost { background: #18223a; border: 1px solid #26324d; color: #e6edf7; }
    .btn-step { flex: 1; min-height: 44px; border: 1px solid #26324d; border-radius: 10px; background: #18223a; color: #e6edf7;
                font-weight: 800; font-size: 15px; cursor: pointer; }
    .steps { display: flex; gap: 6px; margin-bottom: 8px; }
    .stat-grid { display: flex; flex-wrap: wrap; gap: 10px; margin-bottom: 14px; }
    .stat { flex: 1 1 160px; background: #18223a; border: 1px solid #26324d; border-radius: 12px; padding: 10px 12px; }
    .stat small { display: block; color: #8b9bb8; font-size: 11px; font-weight: 700; text-transform: uppercase; letter-spacing: .3px; }
    .stat b { display: block; margin-top: 3px; font-size: 16px; word-break: break-all; }
    .pill { display: inline-block; padding: 2px 9px; border-radius: 999px; font-size: 12px; font-weight: 800; }
    .vol-big { text-align: center; font-size: 40px; font-weight: 800; margin: 2px 0 10px; color: #22c55e; }
    .savebar { position: fixed; left: 0; right: 0; bottom: 0; z-index: 99; background: rgba(18,26,46,.97); border-top: 1px solid #26324d; padding: 10px 12px 12px; }
    .savebar-inner { max-width: 760px; margin: 0 auto; display: flex; align-items: center; gap: 12px; }
    .savebar-hint { color: #8b9bb8; font-size: 12px; line-height: 1.35; flex: 1; }
    button.save { flex: 0 0 auto; min-width: 210px; min-height: 50px; padding: 0 22px; border: 0; border-radius: 12px; background: #0ea5e9;
                  color: #fff; font-weight: 800; font-size: 16px; cursor: pointer; font-family: inherit; }
    @media (max-width: 520px) { .savebar-hint { display: none; } button.save { width: 100%; } .row > div { min-width: 120px; } }
    body[data-active-tab="4"] .savebar { display: none; }
    .file-manager-toolbar { display:flex; gap:10px; align-items:center; margin:0 0 12px; }
    .file-search { flex:1; min-width:0; margin:0; }
    .file-refresh { border:1px solid #26324d; border-radius:10px; min-height:44px; padding:0 14px; background:#18223a; color:#e6edf7; font-weight:bold; cursor:pointer; white-space:nowrap; }
    .file-summary { margin:0 0 12px; color:#8b9bb8; font-size:13px; }
    .file-category-card { background:#18223a; border:1px solid #26324d; border-radius:12px; padding:12px; margin:0 0 12px; }
    .file-category-head { display:flex; justify-content:space-between; align-items:center; gap:10px; padding-bottom:10px; border-bottom:1px solid #26324d; }
    .file-category-name { display:flex; align-items:center; gap:10px; min-width:0; }
    .file-category-icon { width:38px; height:38px; display:flex; align-items:center; justify-content:center; border-radius:10px; background:#121a2e; font-size:20px; }
    .file-category-name h4 { margin:0; color:#e6edf7; font-size:15px; }
    .file-category-name small { color:#8b9bb8; font-size:11px; }
    .file-count { padding:5px 9px; border-radius:999px; background:#121a2e; color:#22d3ee; font-size:12px; font-weight:bold; }
    .file-items { display:grid; gap:8px; padding-top:10px; }
    .file-item { display:grid; grid-template-columns:42px minmax(0,1fr) auto; align-items:center; gap:11px; padding:10px; border:1px solid #26324d; border-radius:10px; background:#121a2e; }
    .file-item-icon { width:42px; height:42px; display:grid; place-items:center; border-radius:9px; font-size:20px; }
    .file-item-icon.image { background:#3b1d3d; }
    .file-item-icon.video { background:#142c49; }
    .file-item-name { overflow:hidden; color:#e6edf7; font-size:13px; font-weight:600; text-overflow:ellipsis; white-space:nowrap; }
    .file-item-meta { display:flex; flex-wrap:wrap; gap:6px; margin-top:5px; color:#8b9bb8; font-size:11px; }
    .file-meta-chip { padding:3px 7px; border-radius:999px; background:#18223a; }
    .file-delete { border:1px solid #7f1d1d; border-radius:8px; padding:8px 10px; background:transparent; color:#fca5a5; font-weight:bold; cursor:pointer; }
    .file-delete:hover { background:#991b1b; color:white; }
    .file-empty { padding:18px; border:1px dashed #26324d; border-radius:10px; color:#8b9bb8; text-align:center; }
    @media (max-width:520px) { .file-item { grid-template-columns:36px minmax(0,1fr) auto; gap:8px; padding:8px; } .file-item-icon { width:36px; height:36px; } }
    .stepper { display:flex; gap:6px; align-items:stretch; margin-bottom:14px; }
    .tn-row .tn-cap { font-size:15px; color:#e6edf7; }
    .tn-row .tn-txt { font-size:17px; margin:0 0 8px; }
    .tn-row .tn-note { margin:0 0 8px; }
    .tn-eff { display:flex; gap:8px; align-items:center; margin-top:8px; }
    .tn-eff span { font-size:13px; color:#8b9bb8; flex:0 0 auto; }
    .tn-eff select { margin:0; flex:1; }
    .wd-row { background:#0f1730; border:1px solid #26324d; border-radius:12px; padding:10px; margin-bottom:10px; }
    .wd-row .wd-top { display:flex; gap:6px; align-items:center; margin-bottom:8px; }
    .wd-row .wd-top .wd-n { width:26px; height:26px; flex:0 0 26px; border-radius:50%; background:#22d3ee; color:#0b1224; font-weight:900; font-size:13px; display:flex; align-items:center; justify-content:center; }
    .wd-row .wd-top input { margin:0; flex:1; font-size:17px; }
    .wd-row .wd-top button { width:40px; flex:0 0 40px; min-height:44px; border:1px solid #26324d; border-radius:10px; background:#18223a; color:#e6edf7; font-size:16px; font-weight:bold; cursor:pointer; }
    .wd-row .wd-top button.del { color:#fb7185; }
    .wd-row .wd-grid { display:flex; flex-wrap:wrap; gap:8px; align-items:center; }
    .wd-row .wd-grid select, .wd-row .wd-grid input { margin:0; }
    .wd-row .wd-grid .wd-f { order:1; flex:1 1 0; min-width:0; }
    .wd-row .wd-grid .wd-c { order:2; flex:0 0 56px; width:56px; }
    .wd-row .wd-grid .stepper { order:3; flex:1 1 100%; margin:0; }
    .wd-row .wd-grid .stepper button { width:40px; flex:0 0 40px; }
    .wd-add { margin:2px 0 14px; background:#0e7490; }
    .wd-row .wd-jl { display:flex; align-items:center; gap:8px; margin:10px 0 0; text-transform:none; font-size:13.5px; color:#c7d2e6; letter-spacing:0; cursor:pointer; }
    .wd-row .wd-jl input { width:22px; height:22px; min-height:0; margin:0; flex:0 0 22px; accent-color:#22d3ee; }
    .wd-row .wd-sc { display:flex; gap:8px; margin-top:8px; }
    .wd-row .wd-sc > div { flex:1 1 0; min-width:0; }
    .wd-row .wd-sc span { display:block; font-size:11.5px; font-weight:700; color:#8b9bb8; margin-bottom:4px; }
    .wd-row .wd-sc .stepper { margin:0; }
    .wd-row .wd-sc .stepper button { width:38px; flex:0 0 38px; }
    .wd-row .wd-sc .stepper input { min-width:0; font-size:16px; padding:8px 4px; }
    .wd-row .wd-pos span { color:#67e8f9; }
    .wd-row .wd-pos-note { display:none; font-size:12px; color:#8b9bb8; margin-top:8px; }
    .wd-row.joined .wd-pos { display:none; }
    .wd-row.joined .wd-pos-note { display:block; }
    .wd-clear { background:#3b2433; color:#fda4af; }
    .wd-row.joined { border-left:4px solid #22d3ee; margin-left:14px; }
    .stepper input { margin:0; text-align:center; font-size:18px; }
    .stepper button { width:50px; flex:0 0 50px; border:1px solid #26324d; border-radius:10px; background:#18223a; color:#e6edf7; font-size:22px; font-weight:bold; cursor:pointer; }
    .chips { display:flex; gap:8px; flex-wrap:wrap; margin:-4px 0 12px; }
    .ratio-chip { flex:1; min-width:64px; min-height:40px; padding:8px 6px; border:1px solid #26324d; border-radius:10px; background:#18223a; color:#e6edf7; font-weight:bold; cursor:pointer; }
    .save-notice { margin:0 0 12px; padding:11px 14px; border-radius:12px; font-size:13px; font-weight:700; }
    .release-notes ul { margin:0 0 12px; padding-left:20px; color:#cbd5e1; line-height:1.6; font-size:14px; }
    .preview { margin:0 0 14px; color:#22d3ee; font-size:13px; font-weight:600; }
    /* ---- tab Điều khiển (giống màn cảm ứng) ---- */
    body[data-active-tab="0"] .savebar { display: none; }
    .rc-offline { display: none; margin: 0 0 12px; padding: 11px 14px; border-radius: 12px; background: #3b1212; color: #fca5a5; font-size: 13px; font-weight: 700; }
    .rc-now { padding: 14px 16px 12px; }
    .rc-top { display: flex; align-items: center; gap: 8px; margin-bottom: 8px; }
    .rc-dot { width: 9px; height: 9px; border-radius: 50%; background: #8b9bb8; flex: 0 0 9px; }
    .rc-status { font-size: 12px; font-weight: 800; letter-spacing: .3px; color: #8b9bb8; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
    .rc-usb { margin-left: auto; font-size: 11px; font-weight: 800; padding: 3px 9px; border-radius: 999px; background: #18223a; color: #8b9bb8; white-space: nowrap; }
    .rc-title { font-size: 19px; font-weight: 800; line-height: 1.3; word-break: break-word; min-height: 25px; }
    .rc-meta { color: #8b9bb8; font-size: 13px; font-weight: 600; margin-top: 2px; }
    .rc-bar { position: relative; height: 10px; border-radius: 999px; background: #0b1224; border: 1px solid #26324d; margin: 14px 0 6px; cursor: pointer; overflow: hidden; }
    .rc-bar i { position: absolute; left: 0; top: 0; bottom: 0; width: 0; background: #22d3ee; border-radius: 999px; }
    .rc-time { display: flex; justify-content: space-between; color: #8b9bb8; font-size: 12px; font-weight: 700; }
    .rc-transport { display: flex; gap: 8px; padding: 0 16px 16px; }
    .rc-transport button { flex: 1; min-height: 58px; border: 1px solid #26324d; border-radius: 14px; background: #18223a; color: #e6edf7; font-size: 22px; font-weight: 800; cursor: pointer; }
    .rc-transport button.rc-play { flex: 1.6; background: #f59e0b; border-color: #f59e0b; color: #111827; }
    .rc-transport button:disabled { opacity: .35; cursor: default; }
    .rc-transport button.rc-play.paused { background: #16a34a; border-color: #16a34a; color: #fff; }
    .rc-cats { display: flex; gap: 8px; margin-bottom: 14px; }
    .rc-cat { flex: 1; min-height: 52px; border-radius: 12px; border: 2px solid; background: #121a2e; font-weight: 800; font-size: 13px; cursor: pointer; padding: 4px; }
    .rc-tiles { display: flex; flex-wrap: wrap; gap: 8px; margin-bottom: 14px; }
    .rc-tile { flex: 1 1 30%; min-width: 98px; min-height: 66px; padding: 9px 10px 8px 14px; position: relative; border: 1px solid #26324d; border-radius: 12px;
               background: #18223a; color: #e6edf7; text-align: left; cursor: pointer; font-family: inherit; overflow: hidden; }
    .rc-tile i { position: absolute; left: 0; top: 0; bottom: 0; width: 5px; background: #22d3ee; }
    .rc-tile small { display: block; color: #8b9bb8; font-size: 11px; font-weight: 800; letter-spacing: .3px; }
    .rc-tile b { display: block; margin-top: 4px; font-size: 16px; white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
    .rc-vol { display: flex; align-items: center; gap: 6px; }
    .rc-voltile { flex: 1 1 100%; cursor: default; }
    .rc-vol { margin-top: 4px; }
    .rc-vol button { flex: 1; height: 40px; border: 1px solid #26324d; border-radius: 9px; background: #121a2e; color: #e6edf7; font-size: 18px; font-weight: 800; cursor: pointer; }
    .rc-vol b { flex: 1.2; text-align: center; margin: 0; font-size: 20px; color: #4ade80; }
    .rc-modes { display: none; gap: 8px; margin: -6px 0 14px; }
    .rc-modes.open { display: flex; }
    .rc-modes button { flex: 1; min-height: 48px; border: 1px solid #26324d; border-radius: 10px; background: #18223a; color: #e6edf7; font-weight: 800; font-size: 13px; cursor: pointer; }
    .rc-modes button.on { background: #22d3ee; border-color: #22d3ee; color: #04131a; }
    .rc-row { display: flex; gap: 8px; margin-bottom: 10px; }
    .rc-row button { flex: 1; min-height: 50px; border: 1px solid #26324d; border-radius: 12px; background: #18223a; color: #e6edf7; font-weight: 800; font-size: 14px; cursor: pointer; }
    .rc-row button.on { background: #22d3ee; border-color: #22d3ee; color: #04131a; }
    .rc-row button.big { min-height: 64px; font-size: 18px; }
    .rc-row button.in-on { background: #16a34a; border-color: #16a34a; color: #fff; }
    .rc-row button.out-on { background: #d97706; border-color: #d97706; color: #fff; }
    .rc-row button:disabled { opacity: .35; cursor: default; }
    .rc-step { display: flex; align-items: center; gap: 8px; margin-bottom: 10px; }
    .rc-step button { flex: 0 0 56px; min-height: 50px; border: 1px solid #26324d; border-radius: 12px; background: #1d4ed8; color: #fff; font-size: 20px; font-weight: 800; cursor: pointer; }
    .rc-step button:disabled { background: #18223a; color: #56688a; cursor: default; }
    .rc-step div { flex: 1; min-height: 50px; display: flex; flex-direction: column; justify-content: center; text-align: center; background: #0b1224;
                   border: 1px solid #26324d; border-radius: 12px; padding: 4px 8px; }
    .rc-step div small { color: #8b9bb8; font-size: 11px; font-weight: 800; }
    .rc-step div b { font-size: 15px; word-break: break-word; }
    .rc-list { max-height: 420px; overflow-y: auto; -webkit-overflow-scrolling: touch; }
    .rc-item { display: flex; align-items: center; gap: 10px; padding: 11px 14px; border-top: 1px solid #1c2740; cursor: pointer; }
    .rc-item:first-child { border-top: 0; }
    .rc-item span { width: 30px; flex: 0 0 30px; margin-right: 4px; color: #56688a; font-weight: 800; font-size: 12px; text-align: right; }
    .rc-item b { flex: 1; font-size: 14px; font-weight: 600; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
    .rc-item.cur { background: #0e2a35; }
    .rc-item.cur span, .rc-item.cur b { color: #22d3ee; font-weight: 800; }
    .rc-empty { padding: 18px; color: #8b9bb8; text-align: center; font-size: 13px; }
</style>
<script>
    function switchTab(id) {
        document.querySelectorAll('.tab').forEach(t => t.classList.remove('active'));
        document.querySelectorAll('.panel').forEach(p => p.classList.remove('active'));
        document.getElementById('tab-' + id).classList.add('active');
        document.getElementById('panel-' + id).classList.add('active');
        document.body.dataset.activeTab = String(id);
        if (id === 0 && typeof rcPoll === 'function') rcPoll();
    }
    async function showPerformance() {
        const button = document.getElementById('performance_button');
        const result = document.getElementById('performance_result');
        button.disabled = true;
        result.textContent = 'Đang đo...';
        try {
            const response = await fetch('/api/performance', {cache: 'no-store'});
            if (!response.ok) throw new Error('HTTP ' + response.status);
            const stats = await response.json();
            const fps = Number.isFinite(stats.fps) ? stats.fps.toFixed(1) + ' FPS' : 'FPS: —';
            const cpu = Number.isFinite(stats.cpu_percent) ? 'CPU: ' + stats.cpu_percent.toFixed(1) + '%' : 'CPU: không khả dụng';
            result.textContent = fps + ' · ' + cpu;
        } catch (error) {
            result.textContent = 'Không đọc được thông số.';
        } finally {
            button.disabled = false;
        }
    }
    function handleMappingModeChange() {
        const portrait = document.getElementById('video_mode').value === 'portrait_crop';
        document.getElementById('map_box').style.display = portrait ? 'none' : '';
        document.getElementById('portrait_crop_help').style.display = portrait ? 'block' : 'none';
        document.getElementById('portrait_ratio_box').style.display = portrait ? 'block' : 'none';
        updatePortraitPreview();
    }
    function readRatioPart(id, fallback) {
        const v = parseFloat(String(document.getElementById(id).value).replace(',', '.'));
        return (isFinite(v) && v > 0) ? Math.min(100, Math.max(0.1, v)) : fallback;
    }
    function stepBorder(delta) {
        const el = document.getElementById('border_size');
        let v = parseInt(el.value, 10);
        if (isNaN(v)) v = -1;
        v = Math.max(-1, Math.min(___BSIZE_MAX___, v + delta));
        el.value = v;
        document.getElementById('border_size_view').value = v < 0 ? 'Theo kiểu' : String(v);
    }
    function stepSpacing(delta) {
        const el = document.getElementById('letter_spacing');
        let v = parseInt(el.value, 10);
        if (isNaN(v)) v = 0;
        v = Math.max(___LSP_MIN___, Math.min(___LSP_MAX___, v + delta));
        el.value = v;
        document.getElementById('letter_spacing_view').value = String(v);
    }
    function stepRatio(id, delta) {
        const el = document.getElementById(id);
        const v = readRatioPart(id, id === 'portrait_rw' ? 9 : 16);
        el.value = Math.round(Math.min(100, Math.max(0.5, v + delta)) * 10) / 10;
        updatePortraitPreview();
    }
    function setPortraitRatio(w, h) {
        document.getElementById('portrait_rw').value = w;
        document.getElementById('portrait_rh').value = h;
        updatePortraitPreview();
    }
    function updatePortraitPreview() {
        const rw = readRatioPart('portrait_rw', 9), rh = readRatioPart('portrait_rh', 16);
        let r = Math.min(1920 / 1080, rw / rh);
        let cw = Math.round(1080 * r), ch = 1080;
        if (cw > 1920) { cw = 1920; ch = Math.round(1920 / r); }
        document.getElementById('portrait_ratio_preview').textContent =
            'Vùng cắt từ nguồn: ' + cw + '×' + ch + ' (tỉ lệ ' + rw + ':' + rh + ') → kéo ra 1920×1080 gửi processor.';
    }
    function constrainMappingGeometry() {
        const w = document.getElementById('map_w');
        const h = document.getElementById('map_h');
        const x = document.getElementById('map_x');
        const y = document.getElementById('map_y');
        const width = Math.max(1, Math.min(1920, parseInt(w.value, 10) || 1920));
        const height = Math.max(1, Math.min(1080, parseInt(h.value, 10) || 1080));
        w.value = width;
        h.value = height;
        x.min = 0;
        x.max = 1920 - width;
        y.min = 0;
        y.max = 1080 - height;
        x.value = Math.max(0, Math.min(Number(x.max), parseInt(x.value, 10) || 0));
        y.value = Math.max(0, Math.min(Number(y.max), parseInt(y.value, 10) || 0));
    }
    window.addEventListener('load', function() {
        togglePosMode();
        handleMappingModeChange();
        constrainMappingGeometry();
        const m = location.hash.match(/^#tab(\\d)$/);
        if (m) {
            switchTab(parseInt(m[1], 10));
            if (m[1] === '4' && !fileListLoaded) loadFileList();
        }
    });
    
    // ---- Phông cưới: mỗi dòng tự chọn chữ, phông, cỡ, màu ----
    const WD_MAX = ___WD_MAX___;
    function wdFontOptions(sel) {
        const src = document.querySelector('.font');
        let h = '<option value="">Theo phông chung</option>';
        const names = src ? Array.from(src.options).map(o => o.value) : [];
        if (sel && names.indexOf(sel) < 0) {  // phông đã lưu nhưng không còn trong danh sách: vẫn giữ
            const v = sel.replace(/"/g, '&quot;').replace(/</g, '&lt;');
            h += '<option value="' + v + '" selected>' + v + '</option>';
        }
        if (src) Array.from(src.options).forEach(o => {
            const v = o.value.replace(/"/g, '&quot;');
            h += '<option value="' + v + '"' + (o.value === sel ? ' selected' : '') + '>' + o.textContent + '</option>';
        });
        return h;
    }
    function wdClamp(v) { return Math.max(___WD_SMIN___, Math.min(___WD_SMAX___, parseInt(v, 10) || 100)); }
    function wdScale(btn, delta) {
        const el = btn.parentNode.querySelector('input');
        el.value = wdClamp((parseInt(el.value, 10) || 100) + delta);
    }
    function wdOff(v, lim) { return Math.max(-lim, Math.min(lim, parseInt(v, 10) || 0)); }
    function wdNudge(btn, delta) {  // dời vị trí: bước 10 px
        const el = btn.parentNode.querySelector('input');
        const lim = parseInt(el.getAttribute('max'), 10) || 1920;
        el.value = wdOff((parseInt(el.value, 10) || 0) + delta, lim);
    }
    function wdRead() {
        return Array.from(document.querySelectorAll('#wd_rows .wd-row')).map(r => ({
            t: r.querySelector('.wd-t').value,
            font: r.querySelector('.wd-f').value,
            size: Math.max(10, Math.min(300, parseInt(r.querySelector('.wd-s').value, 10) || 80)),
            color: r.querySelector('.wd-c').value,
            join: r.querySelector('.wd-j').checked,
            sx: wdClamp(r.querySelector('.wd-sx').value),
            sy: wdClamp(r.querySelector('.wd-sy').value),
            ox: wdOff(r.querySelector('.wd-ox').value, ___WD_OX___),
            oy: wdOff(r.querySelector('.wd-oy').value, ___WD_OY___)
        }));
    }
    const WD_HINTS = ['Lễ Thành Hôn', 'Tên chú rể', 'ღ', 'Tên cô dâu', 'Ngày cưới'];
    function wdHint(i) { return WD_HINTS[i] || ('Chữ dòng ' + (i + 1)); }
    function wdRender(lines) {
        const box = document.getElementById('wd_rows');
        if (!box) return;
        box.innerHTML = '';
        lines.forEach((ln, i) => {
            const d = document.createElement('div');
            d.className = 'wd-row';
            d.innerHTML = '<div class="wd-top"><span class="wd-n">' + (i + 1) + '</span>'
                + '<input type="text" class="wd-t" maxlength="80" placeholder="' + wdHint(i) + '">'
                + '<button type="button" title="Lên" onclick="wdMove(' + i + ',-1)">↑</button>'
                + '<button type="button" title="Xuống" onclick="wdMove(' + i + ',1)">↓</button>'
                + '<button type="button" class="del" title="Xoá dòng" onclick="wdDel(' + i + ')">✕</button></div>'
                + '<div class="wd-grid"><select class="wd-f">' + wdFontOptions(ln.font || '') + '</select>'
                + '<div class="stepper"><button type="button" onclick="wdStep(' + i + ',-5)">−</button>'
                + '<input type="number" class="wd-s" min="10" max="300"><button type="button" onclick="wdStep(' + i + ',5)">+</button></div>'
                + '<input type="color" class="wd-c" title="Màu dòng"></div>'
                + '<div class="wd-sc"><div><span>Ngang %</span><div class="stepper"><button type="button" onclick="wdScale(this,-5)">−</button>'
                + '<input type="number" class="wd-sx" min="___WD_SMIN___" max="___WD_SMAX___"><button type="button" onclick="wdScale(this,5)">+</button></div></div>'
                + '<div><span>Dọc %</span><div class="stepper"><button type="button" onclick="wdScale(this,-5)">−</button>'
                + '<input type="number" class="wd-sy" min="___WD_SMIN___" max="___WD_SMAX___"><button type="button" onclick="wdScale(this,5)">+</button></div></div></div>'
                + '<div class="wd-sc wd-pos"><div><span>Dời ngang (px)</span><div class="stepper"><button type="button" onclick="wdNudge(this,-10)">←</button>'
                + '<input type="number" class="wd-ox" min="-___WD_OX___" max="___WD_OX___"><button type="button" onclick="wdNudge(this,10)">→</button></div></div>'
                + '<div><span>Dời dọc (px)</span><div class="stepper"><button type="button" onclick="wdNudge(this,-10)">↑</button>'
                + '<input type="number" class="wd-oy" min="-___WD_OY___" max="___WD_OY___"><button type="button" onclick="wdNudge(this,10)">↓</button></div></div></div>'
                + '<div class="wd-pos-note">Vị trí dời theo cả hàng (chỉnh ở dòng đầu hàng).</div>'
                + (i > 0 ? '<label class="wd-jl"><input type="checkbox" class="wd-j" onchange="this.closest(\\'.wd-row\\').classList.toggle(\\'joined\\', this.checked)"> Cùng hàng với dòng trên (xếp ngang)</label>'
                         : '<input type="checkbox" class="wd-j" style="display:none">');
            d.querySelector('.wd-t').value = ln.t || '';
            d.querySelector('.wd-s').value = ln.size || 80;
            d.querySelector('.wd-j').checked = i > 0 && !!ln.join;
            d.querySelector('.wd-sx').value = ln.sx || 100;
            d.querySelector('.wd-sy').value = ln.sy || 100;
            d.querySelector('.wd-ox').value = ln.ox || 0;
            d.querySelector('.wd-oy').value = ln.oy || 0;
            if (i > 0 && ln.join) d.classList.add('joined');
            d.querySelector('.wd-c').value = /^#[0-9a-fA-F]{6}$/.test(ln.color || '') ? ln.color : '#ffffff';
            box.appendChild(d);
        });
        const add = document.getElementById('wd_add');
        if (add) add.style.display = lines.length >= WD_MAX ? 'none' : 'block';
    }
    function wdStep(i, delta) {
        const el = document.querySelectorAll('#wd_rows .wd-s')[i];
        el.value = Math.max(10, Math.min(300, (parseInt(el.value, 10) || 80) + delta));
    }
    function wdMove(i, dir) {
        const l = wdRead(); const j = i + dir;
        if (j < 0 || j >= l.length) return;
        [l[i], l[j]] = [l[j], l[i]]; wdRender(l);
    }
    function wdDel(i) { const l = wdRead(); l.splice(i, 1); wdRender(l); }
    function wdAdd() {
        const l = wdRead();
        if (l.length >= WD_MAX) return;
        const last = l[l.length - 1] || {font: '', size: 80, color: '#ffffff'};
        l.push({t: '', font: last.font, size: last.size, color: last.color, join: false, sx: last.sx || 100, sy: last.sy || 100, ox: 0, oy: 0});
        wdRender(l);
        const ts = document.querySelectorAll('#wd_rows .wd-t'); if (ts.length) ts[ts.length - 1].focus();
    }
    function wdClearText() {  // xoá chữ mọi dòng (đổi đám cưới mới), giữ phông/cỡ/màu/xếp ngang
        if (!confirm('Xoá chữ của tất cả các dòng? Phông, cỡ, màu vẫn giữ.')) return;
        document.querySelectorAll('#wd_rows .wd-t').forEach(t => t.value = '');
    }
    function wdInit() {
        let l = [];
        try { l = JSON.parse(document.getElementById('wedding_lines').value || '[]'); } catch (e) { l = []; }
        if (!Array.isArray(l)) l = [];
        wdRender(l);
    }
    const TN_EFFECTS = ___TN_EFFECTS___;
    const TN_BORDERS = ___TN_BORDERS___;
    function tnBdOptions(sel) {
        let h = '<option value="">Theo kiểu viền chung</option>';
        TN_BORDERS.forEach(e => { h += '<option value="' + e[0] + '"' + (e[0] === sel ? ' selected' : '') + '>' + e[1] + '</option>'; });
        return h;
    }
    function tnEffOptions(sel) {
        let h = '<option value="">Theo hiệu ứng chung</option>';
        TN_EFFECTS.forEach(e => { h += '<option value="' + e[0] + '"' + (e[0] === sel ? ' selected' : '') + '>' + e[1] + '</option>'; });
        return h;
    }
    function tnStep(btn, delta) {
        const el = btn.parentNode.querySelector('input');
        el.value = Math.max(10, Math.min(300, (parseInt(el.value, 10) || 80) + delta));
    }
    function tnRender(rows) {
        for (let i = 0; i < 2; i++) {
            const box = document.getElementById('tn_r' + i);
            if (!box) continue;
            const r = rows[i] || {};
            box.innerHTML = '<div class="wd-grid"><select class="wd-f">' + wdFontOptions(r.font || '') + '</select>'
                + '<div class="stepper"><button type="button" onclick="tnStep(this,-5)">−</button>'
                + '<input type="number" class="wd-s" min="10" max="300"><button type="button" onclick="tnStep(this,5)">+</button></div>'
                + '<input type="color" class="wd-c" title="Màu hàng"></div>'
                + '<div class="tn-eff"><span>Hiệu ứng hàng ' + (i + 1) + '</span><select class="tn-e">' + tnEffOptions(r.effect || '') + '</select></div>'
                + '<div class="tn-eff"><span>Kiểu viền hàng ' + (i + 1) + '</span><select class="tn-b">' + tnBdOptions(r.border || '') + '</select></div>'
                + '<div class="wd-sc"><div><span>Ngang %</span><div class="stepper"><button type="button" onclick="wdScale(this,-5)">−</button>'
                + '<input type="number" class="wd-sx" min="___WD_SMIN___" max="___WD_SMAX___"><button type="button" onclick="wdScale(this,5)">+</button></div></div>'
                + '<div><span>Dọc %</span><div class="stepper"><button type="button" onclick="wdScale(this,-5)">−</button>'
                + '<input type="number" class="wd-sy" min="___WD_SMIN___" max="___WD_SMAX___"><button type="button" onclick="wdScale(this,5)">+</button></div></div></div>'
                + '<div class="wd-sc"><div><span>Dời ngang (px)</span><div class="stepper"><button type="button" onclick="wdNudge(this,-10)">←</button>'
                + '<input type="number" class="wd-ox" min="-___WD_OX___" max="___WD_OX___"><button type="button" onclick="wdNudge(this,10)">→</button></div></div>'
                + '<div><span>Dời dọc (px)</span><div class="stepper"><button type="button" onclick="wdNudge(this,-10)">↑</button>'
                + '<input type="number" class="wd-oy" min="-___WD_OY___" max="___WD_OY___"><button type="button" onclick="wdNudge(this,10)">↓</button></div></div></div>';
            box.querySelector('.wd-s').value = r.size || 80;
            box.querySelector('.wd-c').value = /^#[0-9a-fA-F]{6}$/.test(r.color || '') ? r.color : '#ffffff';
            box.querySelector('.wd-sx').value = r.sx || 100;
            box.querySelector('.wd-sy').value = r.sy || 100;
            box.querySelector('.wd-ox').value = r.ox || 0;
            box.querySelector('.wd-oy').value = r.oy || 0;
        }
    }
    function tnRead() {
        const out = [];
        for (let i = 0; i < 2; i++) {
            const b = document.getElementById('tn_r' + i);
            if (!b || !b.querySelector('.wd-s')) return null;
            out.push({font: b.querySelector('.wd-f').value,
                size: Math.max(10, Math.min(300, parseInt(b.querySelector('.wd-s').value, 10) || 80)),
                color: b.querySelector('.wd-c').value,
                sx: wdClamp(b.querySelector('.wd-sx').value), sy: wdClamp(b.querySelector('.wd-sy').value),
                ox: wdOff(b.querySelector('.wd-ox').value, ___WD_OX___), oy: wdOff(b.querySelector('.wd-oy').value, ___WD_OY___),
                effect: b.querySelector('.tn-e').value, border: b.querySelector('.tn-b').value});
        }
        return out;
    }
    function tnInit() {
        let r = [];
        try { r = JSON.parse(document.getElementById('title_rows').value || '[]'); } catch (e) { r = []; }
        tnRender(Array.isArray(r) ? r : []);
    }
    window.addEventListener('DOMContentLoaded', tnInit);
    function layoutChanged() {
        const v = document.getElementById('layout').value;
        document.getElementById('layout_box').style.display = v === 'title_name' ? 'block' : 'none';
        document.getElementById('wedding_box').style.display = v === 'wedding' ? 'block' : 'none';
        document.getElementById('text_main_box').style.display = v === 'wedding' ? 'none' : 'block';
    }
    window.addEventListener('DOMContentLoaded', wdInit);

    function saveData() {
        constrainMappingGeometry();
        if (document.getElementById('wd_rows')) document.getElementById('wedding_lines').value = JSON.stringify(wdRead());
        const tnRows = tnRead(); if (tnRows) document.getElementById('title_rows').value = JSON.stringify(tnRows);
        document.getElementById('post_mode').value = document.getElementById('video_mode').value;
        ['w', 'h', 'x', 'y'].forEach(k => document.getElementById('post_'+k).value = document.getElementById('map_'+k).value);
        document.getElementById('post_scale_mode').value = document.getElementById('scale_mode').value;
        document.getElementById('post_portrait_rw').value = readRatioPart('portrait_rw', 9);
        document.getElementById('post_portrait_rh').value = readRatioPart('portrait_rh', 16);
        document.getElementById('post_effect').value = document.getElementById('global_effect').value;
        document.getElementById('post_speed').value = document.getElementById('global_speed').value;
        document.getElementById('post_text_raw').value = document.querySelector('.text').value;
        document.getElementById('post_color').value = document.querySelector('.color').value;
        document.getElementById('post_text_color_mode').value = document.getElementById('text_color_mode').value;
        document.getElementById('post_color_cycle_seconds').value = document.getElementById('color_cycle_seconds').value;
        document.getElementById('post_font').value = document.querySelector('.font').value;
        document.getElementById('post_size').value = document.querySelector('.size').value;
        document.getElementById('post_border').value = document.querySelector('.border').value;
        document.getElementById('post_pos_v').value = document.getElementById('pos_v').value;
        document.getElementById('post_pos_h').value = document.getElementById('pos_h').value;
        document.getElementById('post_pos_margin').value = document.getElementById('pos_margin').value;
        document.getElementById('post_fade').value = document.getElementById('fade').value;
        document.getElementById('post_fade_duration').value = document.getElementById('fade_duration').value;
        document.getElementById('post_text_x1').value = document.getElementById('text_x1').value;
        document.getElementById('post_text_y1').value = document.getElementById('text_y1').value;
        document.getElementById('post_text_x2').value = document.getElementById('text_x2').value;
        document.getElementById('post_text_y2').value = document.getElementById('text_y2').value;
        document.getElementById('post_text_scale_x').value = document.getElementById('text_scale_x').value;
        document.getElementById('post_text_auto_fit').value = document.getElementById('text_auto_fit').value;
        ['chase_width', 'show_mode', 'layout', 'title_text', 'title_rows', 'list_auto', 'list_auto_sec',
         'list_enabled', 'text_list', 'border_size', 'border_color', 'letter_spacing', 'wedding_lines'].forEach(k => document.getElementById('post_' + k).value = document.getElementById(k).value);
        document.getElementById('post_text_scale_y').value = document.getElementById('text_scale_y').value;
        document.getElementById('post_pos_mode').value = document.getElementById('pos_mode').value;
        document.getElementById('post_text_pos_x').value = document.getElementById('text_pos_x').value;
        document.getElementById('post_text_pos_y').value = document.getElementById('text_pos_y').value;
        document.getElementById('post_text_enabled').value = document.getElementById('text_enabled').value;
        const activePanel = document.querySelector('.panel.active');
        document.getElementById('post_return_tab').value = activePanel ? activePanel.id.replace('panel-', '') : '2';
        const saveButton = document.querySelector('button.save');
        if (saveButton) {
            saveButton.disabled = true;
            saveButton.textContent = 'ĐANG LƯU CẤU HÌNH...';
        }
        document.getElementById('mainForm').submit();
    }

    function togglePosMode() {
        const mode = document.getElementById('pos_mode').value;
        document.getElementById('custom_pos_row').style.display = (mode === 'custom') ? 'flex' : 'none';
    }

    function setTextRegionFull() {
        document.getElementById('text_x1').value = 0;
        document.getElementById('text_y1').value = 0;
        document.getElementById('text_x2').value = 1920;
        document.getElementById('text_y2').value = 1080;
    }
    function stepScale(axis, delta) {
        const el = document.getElementById('text_scale_' + axis);
        let v = parseInt(el.value || '100', 10) + delta;
        v = Math.max(10, Math.min(300, v));
        el.value = v;
        document.getElementById('scale_' + axis + '_display').textContent = v;
    }

    let fileListLoaded = false;
    let fileListData = {};
    function formatDuration(sec) {
        sec = Math.round(sec || 0);
        const m = Math.floor(sec / 60), s = sec % 60;
        return String(m).padStart(2,'0') + ':' + String(s).padStart(2,'0');
    }
    function formatSize(bytes) {
        if (!bytes) return '0 MB';
        return (bytes / 1024 / 1024).toFixed(1) + ' MB';
    }
    function escapeHtml(value) {
        return String(value).replace(/[&<>"']/g, ch => ({
            '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;'
        })[ch]);
    }
    function renderFileList() {
        const el = document.getElementById('file-list-container');
        const summary = document.getElementById('file-list-summary');
        const searchInput = document.getElementById('file_search');
        const query = searchInput ? searchInput.value.trim().toLowerCase() : '';
        const catLabels = {DJ:'DJ', Bolero:'Bolero', AnhCuoi:'Ảnh Cưới', HieuUng:'Hiệu Ứng'};
        const cats = Object.keys(fileListData);
        if (cats.length === 0) {
            summary.textContent = '';
            el.innerHTML = '<div class="file-empty">Không tìm thấy USB đang cắm.</div>';
            return;
        }

        let totalFiles = 0;
        let totalImages = 0;
        let html = '';
        cats.forEach(cat => {
            const items = (fileListData[cat] || []).filter(it => !query || it.name.toLowerCase().includes(query));
            if (query && items.length === 0) return;
            totalFiles += items.length;
            totalImages += items.filter(it => it.codec === 'Ảnh').length;
            html += `<section class="file-category-card">
                <div class="file-category-head">
                    <div class="file-category-name">
                        <span class="file-category-icon">📁</span>
                        <div><h4>${escapeHtml(catLabels[cat] || cat)}</h4><small>Nội dung trên USB</small></div>
                    </div>
                    <span class="file-count">${items.length} tệp</span>
                </div>`;
            if (items.length === 0) {
                html += '<div class="file-empty" style="margin-top:10px;">Chưa có tệp trong danh mục này.</div>';
            } else {
                html += '<div class="file-items">';
                items.forEach(it => {
                    const safeName = escapeHtml(it.name);
                    const safeCategory = escapeHtml(cat);
                    const isImage = it.codec === 'Ảnh';
                    const typeLabel = isImage ? 'ẢNH' : 'VIDEO';
                    const icon = isImage ? '🖼️' : '▶';
                    html += `<article class="file-item">
                        <div class="file-item-icon ${isImage ? 'image' : 'video'}">${icon}</div>
                        <div style="min-width:0;">
                            <div class="file-item-name" title="${safeName}">${safeName}</div>
                            <div class="file-item-meta">
                                <span class="file-meta-chip">${typeLabel}</span>
                                <span class="file-meta-chip">${formatDuration(it.duration)}</span>
                                <span class="file-meta-chip">${formatSize(it.size)}</span>
                            </div>
                        </div>
                        <button class="file-delete" data-category="${safeCategory}" data-name="${safeName}" onclick="deleteVideo(this.dataset.category,this.dataset.name)" aria-label="Xoá ${safeName}">Xoá</button>
                    </article>`;
                });
                html += '</div>';
            }
            html += '</section>';
        });
        summary.textContent = `${totalFiles} tệp · ${totalImages} ảnh`;
        el.innerHTML = html || '<div class="file-empty">Không tìm thấy tệp phù hợp.</div>';
    }
    function loadFileList() {
        const el = document.getElementById('file-list-container');
        const refresh = document.getElementById('file_refresh_button');
        const summary = document.getElementById('file-list-summary');
        el.innerHTML = '<div class="file-empty">Đang tải danh sách...</div>';
        summary.textContent = '';
        if (refresh) { refresh.disabled = true; refresh.textContent = 'Đang tải...'; }
        fetch('/api/files', {cache: 'no-store'}).then(response => {
            if (!response.ok) throw new Error('HTTP ' + response.status);
            return response.json();
        }).then(data => {
            fileListData = data;
            fileListLoaded = true;
            renderFileList();
        }).catch(() => {
            fileListLoaded = false;
            el.innerHTML = '<div class="file-empty">Không tải được danh sách. Hãy thử làm mới.</div>';
        }).finally(() => {
            if (refresh) { refresh.disabled = false; refresh.textContent = '↻ Làm mới'; }
        });
    }
    function deleteVideo(category, filename) {
        if (!confirm('Xoá file "' + filename + '"? Không thể hoàn tác.')) return;
        fetch('/delete_video', {
            method: 'POST',
            headers: {'Content-Type': 'application/x-www-form-urlencoded'},
            body: 'category=' + encodeURIComponent(category) + '&filename=' + encodeURIComponent(filename)
        }).then(r => r.json()).then(res => {
            if (res.ok) { loadFileList(); } else { alert('Xoá thất bại: ' + (res.error || '')); }
        }).catch(() => alert('Xoá thất bại (lỗi kết nối).'));
    }

    const UPLOAD_ERROR_MSGS = {
        loi_khong_co_usb: 'Không tìm thấy USB đang cắm.',
        loi_sai_danh_muc: 'Danh mục không hợp lệ.',
        loi_chua_chon_file: 'Chưa chọn file hoặc thiếu tên file.',
        loi_sai_dinh_dang: 'Chỉ nhận video .mp4 .mkv .avi .mov .ts hoặc ảnh .jpg .jpeg .png .webp .bmp',
        loi_qua_lon: 'File quá lớn (giới hạn 2GB/lần).',
        loi_upload: 'Tải lên thất bại — kiểm tra kết nối hoặc dung lượng USB.'
    };

    function startVideoUpload() {
        const fileInput = document.getElementById('upload_file_input');
        const categorySelect = document.getElementById('upload_category');
        if (!fileInput.files || fileInput.files.length === 0) {
            alert('Chưa chọn file video hoặc ảnh.');
            return;
        }
        const file = fileInput.files[0];
        const formData = new FormData();
        // QUAN TRỌNG: phải append 'category' TRƯỚC 'video_file' — trình duyệt giữ đúng thứ tự
        // này khi mã hoá multipart, và server chỉ đọc được category nếu nó đến trước file.
        formData.append('category', categorySelect.value);
        formData.append('video_file', file, file.name);

        const btn = document.getElementById('upload_submit_btn');
        const wrap = document.getElementById('upload_progress_wrap');
        const bar = document.getElementById('upload_progress_bar');
        const text = document.getElementById('upload_progress_text');

        btn.disabled = true;
        btn.style.opacity = '0.6';
        wrap.style.display = 'block';
        bar.style.background = '#16a34a';
        bar.style.width = '0%';
        bar.textContent = '0%';
        text.textContent = 'Đang tải lên "' + file.name + '"...';

        const xhr = new XMLHttpRequest();
        xhr.open('POST', '/upload_video', true);
        xhr.setRequestHeader('X-Requested-With', 'XMLHttpRequest');

        xhr.upload.onprogress = function(e) {
            if (e.lengthComputable) {
                const pct = Math.round((e.loaded / e.total) * 100);
                bar.style.width = pct + '%';
                bar.textContent = pct + '%';
                text.textContent = 'Đang tải lên "' + file.name + '"... (' + formatSize(e.loaded) + ' / ' + formatSize(e.total) + ')';
            }
        };

        xhr.onload = function() {
            btn.disabled = false;
            btn.style.opacity = '1';
            let status = 'loi_upload';
            try { status = JSON.parse(xhr.responseText).status; } catch (e) {}
            if (status === 'ok') {
                bar.style.width = '100%';
                bar.textContent = '100%';
                text.textContent = '✅ Tải lên thành công!';
                fileInput.value = '';
                fileListLoaded = false;
                loadFileList();
            } else {
                bar.style.background = '#ef4444';
                text.textContent = '❌ ' + (UPLOAD_ERROR_MSGS[status] || 'Tải lên thất bại.');
            }
        };
        xhr.onerror = function() {
            btn.disabled = false;
            btn.style.opacity = '1';
            bar.style.background = '#ef4444';
            text.textContent = '❌ Lỗi kết nối khi đang tải lên.';
        };

        xhr.send(formData);
    }
</script>
</head>
<body data-active-tab="0">
    <div class="topbar">
        <div class="brand">
            <div class="brand-logo">HT</div>
            <div><div class="brand-name">VJ Text Studio</div><div class="brand-sub">HaiTuEvent.com · máy phát video LED</div></div>
            <span class="version-tag">v___APP_VERSION___</span>
        </div>
        <div class="tabs">
            <div id="tab-0" class="tab active" onclick="switchTab(0)"><span class="ico">🎛️</span>Điều khiển</div>
            <div id="tab-2" class="tab" onclick="switchTab(2)"><span class="ico">✨</span>Chữ VJ</div>
            <div id="tab-1" class="tab" onclick="switchTab(1)"><span class="ico">🖥️</span>Màn LED</div>
            <div id="tab-3" class="tab" onclick="switchTab(3)"><span class="ico">📡</span>Hệ thống</div>
            <div id="tab-4" class="tab" onclick="switchTab(4); if(!fileListLoaded) loadFileList();"><span class="ico">📁</span>File USB</div>
        </div>
    </div>

    <div class="panel-container">
        ___SAVE_NOTICE___
        <!-- TAB 0: ĐIỀU KHIỂN (giống màn cảm ứng, chạy trực tiếp không cần Lưu) -->
        <div id="panel-0" class="panel active">
            <div id="rc_offline" class="rc-offline">Mất kết nối với máy phát. Trang tự thử lại mỗi vài giây.</div>
            <div class="card">
                <div class="rc-now">
                    <div class="rc-top"><span id="rc_status" class="rc-status">Đang kết nối…</span><span id="rc_usb" class="rc-usb">USB</span></div>
                    <div id="rc_title" class="rc-title">—</div>
                    <div id="rc_meta" class="rc-meta"></div>
                    <div id="rc_bar" class="rc-bar" onclick="rcSeek(event)"><i id="rc_fill"></i></div>
                    <div class="rc-time"><span id="rc_pos">00:00</span><span id="rc_dur">00:00</span></div>
                </div>
                <div class="rc-transport">
                    <button id="rc_prev" onclick="rcSend('prev')" title="Bài trước">⏮</button>
                    <button id="rc_play" class="rc-play" onclick="rcSend('pause')">❚❚</button>
                    <button onclick="rcSend('stop')" title="Dừng, hiện ảnh nền">■</button>
                    <button id="rc_next" onclick="rcSend('next')" title="Bài sau">⏭</button>
                </div>
            </div>

            <div id="rc_cats" class="rc-cats"></div>

            <div class="rc-tiles">
                <button class="rc-tile" onclick="rcToggleModes()"><i style="background:#2dd4bf"></i><small>MÀN LED</small><b id="rc_mode">—</b></button>
                <button class="rc-tile" onclick="rcSend('scale')"><i style="background:#d946ef"></i><small>CỠ HÌNH</small><b id="rc_scale">—</b></button>
                <button class="rc-tile" onclick="rcSend('loop')"><i id="rc_loop_c" style="background:#60a5fa"></i><small>LẶP</small><b id="rc_loop">—</b></button>
                <button class="rc-tile" onclick="rcSend('text_onoff')"><i id="rc_txt_c" style="background:#8b9bb8"></i><small>CHỮ VJ</small><b id="rc_txt">—</b></button>
                <button class="rc-tile" onclick="rcSend('usb')"><i style="background:#f59e0b"></i><small>USB</small><b>NẠP LẠI</b></button>
                <div class="rc-tile rc-voltile"><i style="background:#22c55e"></i><small>ÂM LƯỢNG</small>
                    <div class="rc-vol"><button onclick="rcSend('volume', -10)">−10</button><button onclick="rcSend('volume', -5)">−5</button><b id="rc_vol">—</b><button onclick="rcSend('volume', 5)">+5</button><button onclick="rcSend('volume', 10)">+10</button></div></div>
            </div>
            <div id="rc_modes" class="rc-modes">
                <button data-m="full" onclick="rcSend('mode','full')">Tràn 16:9</button>
                <button data-m="crop" onclick="rcSend('mode','crop')">PIP vùng web</button>
                <button data-m="portrait_crop" onclick="rcSend('mode','portrait_crop')">Theo tỉ lệ LED</button>
            </div>

            <div class="card">
                <div class="card-head"><span class="num">✨</span><div><h3>Chữ VJ trực tiếp</h3><p>Bấm là ra LED ngay, không cần Lưu</p></div></div>
                <div class="card-body" style="padding-bottom:6px">
                    <div class="rc-row">
                        <button id="rc_t_on" onclick="rcSend('text_onoff')">Chữ: —</button>
                        <button id="rc_t_mode" onclick="rcSend('text_mode')">Hiện: —</button>
                    </div>
                    <div class="rc-row">
                        <button id="rc_t_in" class="big" onclick="rcSend('text_in')">▶ VÀO</button>
                        <button id="rc_t_out" class="big" onclick="rcSend('text_out')">■ RA</button>
                    </div>
                    <div class="rc-step">
                        <button id="rc_n_prev" onclick="rcSend('text_prev')">◀</button>
                        <div><small id="rc_n_cap">TÊN TRONG DANH SÁCH</small><b id="rc_n_name">—</b></div>
                        <button id="rc_n_next" onclick="rcSend('text_next')">▶</button>
                    </div>
                    <div class="rc-row">
                        <button id="rc_n_auto" onclick="rcSend('text_auto')">Tự chuyển tên: —</button>
                    </div>
                    <div class="rc-step">
                        <button onclick="rcSend('text_ef-')">◀</button>
                        <div id="rc_ef_box" onclick="rcSend('text_ef_tgt')"><small id="rc_ef_cap">HIỆU ỨNG</small><b id="rc_ef">—</b></div>
                        <button onclick="rcSend('text_ef+')">▶</button>
                    </div>
                    <div class="rc-step">
                        <button onclick="rcSend('text_bd-')">◀</button>
                        <div id="rc_bd_box" onclick="rcSend('text_bd_tgt')"><small id="rc_bd_cap">KIỂU VIỀN</small><b id="rc_bd">—</b></div>
                        <button onclick="rcSend('text_bd+')">▶</button>
                    </div>
                    <div class="rc-step">
                        <button onclick="rcSend('text_bs-')">−</button>
                        <div><small>CỠ VIỀN</small><b id="rc_bs">—</b></div>
                        <button onclick="rcSend('text_bs+')">+</button>
                    </div>
                    <div class="rc-step">
                        <button onclick="rcSend('text_sp-')">−</button>
                        <div><small>KHOẢNG CÁCH CHỮ</small><b id="rc_sp">—</b></div>
                        <button onclick="rcSend('text_sp+')">+</button>
                    </div>
                </div>
            </div>

            <div class="card">
                <div class="card-head"><span class="num">▶</span><div><h3 id="rc_list_title">Danh sách phát</h3><p>Chạm vào bài để phát ngay</p></div></div>
                <div id="rc_list" class="rc-list"><div class="rc-empty">Chưa phát mục nào</div></div>
            </div>
        </div>

        <!-- TAB 2: CHỮ VJ -->
        <div id="panel-2" class="panel">
            ___TEXT_RESET_MSG___
            ___UPLOAD_MSG___
            <div class="card master" style="border-left-color:___TEXT_ENABLED_BORDER_COLOR___;">
                <div class="card-head"><span class="num">1</span><div><h3>Chữ trên LED</h3><p>Bật chữ và chọn cách cho chữ hiện lên màn</p></div></div>
                <div class="card-body">
                    <div class="row">
                        <div>
                            <label>Hiển thị chữ</label>
                            <select id="text_enabled">
                                <option value="off" ___TEXT_ENABLED_OFF___>⭕ Tắt — không hiện chữ</option>
                                <option value="on" ___TEXT_ENABLED_ON___>✅ Bật</option>
                            </select>
                        </div>
                        <div>
                            <label>Cách hiện chữ</label>
                            <select id="show_mode">
                                <option value="always" ___SHOW_ALWAYS___>Luôn hiện khi bật chữ</option>
                                <option value="manual" ___SHOW_MANUAL___>Bấm VÀO / RA trên màn cảm ứng</option>
                            </select>
                        </div>
                    </div>
                    <p class="hint">Bấm VÀO: chữ hiện dần rồi đứng yên. Bấm RA: chữ mờ dần rồi ẩn. Lưu xong cấu hình được ghi vào USB, bật máy lại vẫn giữ nguyên.</p>
                </div>
            </div>

            <div class="card">
                <div class="card-head"><span class="num">2</span><div><h3>Nội dung</h3><p>Chữ chính, bố cục nhiều dòng, danh sách tên</p></div></div>
                <div class="card-body">
                    <div id="text_main_box" style="display:___TEXT_MAIN_DISPLAY___;">
                    <label>Nội dung chữ</label>
                    <input type="text" class="text" value="___VAL_TEXT___" placeholder="Nhập chữ hiện trên LED">
                    </div>
                    <div class="row">
                        <div>
                            <label>Bố cục</label>
                            <select id="layout" onchange="layoutChanged()">
                                <option value="single" ___LAYOUT_SINGLE___>Một khối chữ</option>
                                <option value="title_name" ___LAYOUT_TITLE___>Tiêu đề + tên (2 hàng chỉnh riêng)</option>
                                <option value="wedding" ___LAYOUT_WEDDING___>Phông cưới (từng dòng chỉnh riêng)</option>
                            </select>
                        </div>
                        <div>
                            <label>Danh sách tên (TIẾP / LÙI)</label>
                            <select id="list_enabled" onchange="document.getElementById('list_box').style.display = this.value === 'on' ? 'block' : 'none'">
                                <option value="off" ___LIST_OFF___>Tắt</option>
                                <option value="on" ___LIST_ON___>Bật — lấy tên từ danh sách</option>
                            </select>
                        </div>
                    </div>
                    <div id="layout_box" class="sub" style="display:___LAYOUT_BOX_DISPLAY___;">
                        <div class="wd-row tn-row">
                            <div class="wd-top"><span class="wd-n">1</span><b class="tn-cap">Hàng 1 · Tiêu đề</b></div>
                            <input type="text" id="title_text" class="tn-txt" maxlength="80" value="___VAL_TITLE_TEXT___" placeholder="LỄ THÀNH HÔN (để trống = bỏ hàng này)">
                            <div id="tn_r0"></div>
                        </div>
                        <div class="wd-row tn-row">
                            <div class="wd-top"><span class="wd-n">2</span><b class="tn-cap">Hàng 2 · Tên</b></div>
                            <p class="hint tn-note">Chữ lấy từ ô Nội dung, hoặc tên đang chọn nếu bật Danh sách tên (TIẾP / LÙI trên màn cảm ứng, hoặc Tự chuyển tên).</p>
                            <div id="tn_r1"></div>
                        </div>
                        <p class="hint">Mỗi hàng chọn phông, cỡ (px), màu, hiệu ứng và kiểu viền riêng. Ngang % / Dọc % co giãn khi màn LED sai tỉ lệ (100 = chuẩn). Dời ngang / dọc (px) xê dịch riêng hàng đó. "Theo … chung" lấy theo phần Hiệu ứng / Kiểu chữ. Trên màn cảm ứng chạm ô HIỆU ỨNG hoặc KIỂU VIỀN để chọn chỉnh Chung, Hàng 1, Hàng 2. Cỡ viền, khoảng cách chữ và vị trí chung vẫn theo phần Kiểu chữ.</p>
                        <textarea id="title_rows" style="display:none">___VAL_TITLE_ROWS___</textarea>
                    </div>
                    <div id="wedding_box" class="sub" style="display:___WEDDING_BOX_DISPLAY___;">
                        <label>Các dòng phông cưới (trên xuống dưới)</label>
                        <div id="wd_rows"></div>
                        <div class="row">
                            <div><button type="button" id="wd_add" class="btn wd-add" onclick="wdAdd()">+ Thêm dòng</button></div>
                            <div><button type="button" class="btn wd-add wd-clear" onclick="wdClearText()">Xoá chữ, giữ kiểu</button></div>
                        </div>
                        <p class="hint">Mỗi dòng chọn phông, cỡ chữ (px) và màu riêng. Tick "Cùng hàng với dòng trên" để xếp ngang (vd tên chú rể ♥ tên cô dâu). Ngang % / Dọc % co giãn riêng dòng đó khi màn LED sai tỉ lệ (100 = chuẩn). Dời ngang / dọc (px) xê dịch cả hàng (→ sang phải, ↓ xuống; 0 = chỗ cũ), các dòng cùng hàng đi theo nhau. Dòng để trống sẽ bị bỏ qua. Hiệu ứng, viền, khoảng cách chữ và vị trí chung vẫn theo phần Kiểu chữ. Bố cục này không dùng ô Nội dung chữ và danh sách tên.</p>
                        <textarea id="wedding_lines" style="display:none">___VAL_WEDDING___</textarea>
                    </div>
                    <div id="list_box" class="sub" style="display:___LIST_BOX_DISPLAY___;">
                        <label>Mỗi dòng một tên</label>
                        <textarea id="text_list" rows="6" maxlength="8000" placeholder="Nguyễn Văn An&#10;Trần Thị Bình">___VAL_TEXT_LIST___</textarea>
                        <p class="preview">___LIST_NOW___</p>
                        <div class="row">
                            <div><label>Tự chuyển tên</label>
                                <select id="list_auto"><option value="off" ___LIST_AUTO_OFF___>Tắt — bấm TIẾP / LÙI</option><option value="on" ___LIST_AUTO_ON___>Bật — tự chuyển</option></select></div>
                            <div><label>Mỗi tên hiện</label>
                                <select id="list_auto_sec">___LA_OPTIONS___</select></div>
                        </div>
                        <p class="hint">Bật thì mỗi tên hiện đủ số giây rồi sang tên kế, hết danh sách quay lại tên đầu. Chữ đang RA hoặc đang tắt thì dừng đếm. Bấm TIẾP / LÙI vẫn được, đếm lại từ tên mới. Nút AUTO trên màn cảm ứng và trang Điều khiển: mỗi lần bấm chuyển mốc Tắt → 5 → 8 → 10 → 15 → 20 → 30 → 45 giây → 1 phút → Tắt.</p>
                    </div>
                </div>
            </div>

            <div class="card">
                <div class="card-head"><span class="num">3</span><div><h3>Hiệu ứng</h3><p>Chuyển động, tốc độ và fade khi đổi chữ</p></div></div>
                <div class="card-body">
                    <div class="row">
                        <div style="flex:2;">
                            <label>Hiệu ứng chuyển động</label>
                            <select id="global_effect">
                                <option value="static" ___EFF_STATIC___>⏸️ Tĩnh</option>
                                <option value="scroll_left" ___EFF_SCROLL_L___>⬅️ Cuộn sang trái</option>
                                <option value="scroll_right" ___EFF_SCROLL_R___>➡️ Cuộn sang phải</option>
                                <option value="char_pop" ___EFF_POP___>🌊 Lượn sóng từng chữ</option>
                                <option value="blink" ___EFF_BLINK___>✨ Nhấp nháy</option>
                                <option value="zoom" ___EFF_ZOOM___>🔍 Phóng to thu nhỏ</option>
                                <option value="bounce" ___EFF_BOUNCE___>🏀 Nảy bóng</option>
                                <option value="shake" ___EFF_SHAKE___>💥 Rung lắc</option>
                                <option value="rainbow_cycle" ___EFF_RAINBOW___>🌈 Đổi màu cầu vồng</option>
                                <option value="typewriter" ___EFF_TYPE___>⌨️ Gõ chữ</option>
                                <option value="slide_in" ___EFF_SLIDE___>🎯 Trượt vào rồi dừng</option>
                                <option value="chase" ___EFF_CHASE___>💡 Chase sáng từng chữ</option>
                                <option value="decode" ___EFF_DECODE___>🔐 Giải mã chữ</option>
                                <option value="breathe" ___EFF_BREATHE___>🫧 Thở sáng (mờ tỏ chậm)</option>
                                <option value="neon_flicker" ___EFF_NEON___>💡 Neon chập chờn</option>
                                <option value="sweep" ___EFF_SWEEP___>✨ Quét sáng ngang chữ</option>
                                <option value="split_reveal" ___EFF_SPLIT___>↔️ Mở từ giữa ra</option>
                                <option value="flip" ___EFF_FLIP___>🔄 Lật chữ</option>
                                <option value="glitch" ___EFF_GLITCH___>📺 Nhiễu glitch</option>
                                <option value="tracking_in" ___EFF_TRACK___>↔ Giãn chữ khép vào (typo)</option>
                                <option value="stamp" ___EFF_STAMP___>🔨 Đóng dấu (to đập xuống)</option>
                                <option value="word_pop" ___EFF_WORDPOP___>💬 Từng từ bật ra</option>
                                <option value="grow_up" ___EFF_GROW___>🌱 Chữ mọc lên từng chữ</option>
                                <option value="beat_pulse" ___EFF_BEAT___>🥁 Đập theo nhịp</option>
                                <option value="rgb_split" ___EFF_RGB___>🟥🟦 Tách màu RGB</option>
                                <option value="letter_drop" ___EFF_DROP___>⬇️ Rơi từng chữ</option>
                                <option value="echo_trail" ___EFF_ECHO___>👻 Vệt bóng</option>
                                <option value="color_wave" ___EFF_CWAVE___>🌊 Sóng màu chạy qua chữ</option>
                                <option value="blinds" ___EFF_BLINDS___>🪟 Cửa chớp</option>
                            </select>
                        </div>
                        <div><label>Tốc độ (1–10)</label><input type="number" id="global_speed" min="1" max="10" value="___VAL_SPEED___"></div>
                    </div>
                    <div class="row">
                        <div><label>Vệt sáng Chase (1–8 chữ)</label><input type="number" id="chase_width" min="1" max="8" value="___VAL_CHASE_W___"></div>
                        <div>
                            <label>Fade khi đổi chữ</label>
                            <select id="fade">
                                <option value="on" ___FADE_ON___>Bật</option>
                                <option value="off" ___FADE_OFF___>Tắt</option>
                            </select>
                        </div>
                        <div><label>Thời gian fade (giây)</label><input type="number" id="fade_duration" min="0.2" max="2" step="0.1" value="___VAL_FADE_DUR___"></div>
                    </div>
                </div>
            </div>

            <div class="card">
                <div class="card-head"><span class="num">4</span><div><h3>Kiểu chữ</h3><p>Phông, cỡ, màu và viền</p></div></div>
                <div class="card-body">
                    <div class="row">
                        <div>
                            <label>Phông chữ (quét từ USB/Fonts)</label>
                            <select class="font">
                                ___FONT_OPTIONS___
                            </select>
                        </div>
                    </div>
                    <div class="row">
                        <div><label>Cỡ chữ (px)</label><input type="number" class="size" value="___VAL_SIZE___"></div>
                        <div>
                            <label>Khoảng cách chữ (px)</label>
                            <div class="stepper"><button type="button" onclick="stepSpacing(-2)">−</button><input type="text" id="letter_spacing_view" readonly value="___VAL_LSP___"><button type="button" onclick="stepSpacing(2)">+</button></div>
                            <input type="hidden" id="letter_spacing" value="___VAL_LSP___">
                        </div>
                    </div>
                    <div class="row">
                        <div style="flex:0 0 96px;min-width:96px;"><label>Màu chữ</label><input type="color" class="color" value="___VAL_COLOR___"></div>
                        <div>
                            <label>Màu tự động</label>
                            <select id="text_color_mode">
                                <option value="fixed" ___TEXT_COLOR_FIXED___>Màu cố định</option>
                                <option value="rainbow" ___TEXT_COLOR_RAINBOW___>Cầu vồng tự động</option>
                            </select>
                        </div>
                        <div><label>1 vòng màu (3–120 giây)</label><input type="number" id="color_cycle_seconds" min="3" max="120" value="___COLOR_CYCLE_SECONDS___"></div>
                    </div>
                    <label>Kiểu viền</label>
                    <select class="border">
                        <option value="thick_black" ___BORD_BLACK___>Viền đen dày (chống lẹm màn)</option>
                        <option value="outline_color" ___BORD_COLOR___>🎨 Viền màu tự chọn</option>
                        <option value="outline_shadow" ___BORD_OSHADOW___>🔳 Viền đen + bóng dài</option>
                        <option value="soft_shadow" ___BORD_SOFT___>🌫️ Bóng mềm (viền mảnh)</option>
                        <option value="rainbow_outline" ___BORD_RAINBOW___>🌈 Viền cầu vồng nhẹ</option>
                        <option value="pulse_outline" ___BORD_PULSE___>🌬️ Viền thở chậm</option>
                        <option value="double_edge" ___BORD_DOUBLE___>🌓 Viền kép (nét + bóng)</option>
                        <option value="contrast_outline" ___BORD_CONTRAST___>⚫⚪ Viền tương phản tự chọn</option>
                        <option value="glow" ___BORD_GLOW___>🌟 Phát sáng neon (Glow)</option>
                        <option value="shadow_3d" ___BORD_3D___>🧊 Đổ bóng khối 3D</option>
                        <option value="outline_white" ___BORD_WHITE___>⬜ Viền trắng dày</option>
                        <option value="chunky_glow" ___BORD_CHUNKY___>💪 Viền chunky + glow</option>
                        <option value="metal_chrome" ___BORD_METAL___>🔩 Kim loại chrome</option>
                        <option value="none" ___BORD_NONE___>Không viền</option>
                    </select>
                    <div class="row">
                        <div>
                            <label>Cỡ viền (px)</label>
                            <div class="stepper"><button type="button" onclick="stepBorder(-1)">−</button><input type="text" id="border_size_view" readonly value="___VAL_BSIZE_VIEW___"><button type="button" onclick="stepBorder(1)">+</button></div>
                            <input type="hidden" id="border_size" value="___VAL_BSIZE___">
                            <p class="hint">Bấm − về hết là "Theo kiểu" (độ dày mặc định của kiểu viền).</p>
                        </div>
                        <div style="flex:0 0 120px;min-width:120px;"><label>Màu viền</label><input type="color" id="border_color" value="___VAL_BCOLOR___"><p class="hint">Dùng cho kiểu "Viền màu tự chọn"</p></div>
                    </div>
                </div>
            </div>

            <div class="card fold">
                <div class="card-head" onclick="this.parentNode.classList.toggle('open')"><span class="num">5</span><div><h3>Vị trí chữ</h3><p>Neo Trên/Giữa/Dưới hoặc toạ độ chính xác</p></div></div>
                <div class="card-body">
                    <label>Kiểu định vị</label>
                    <select id="pos_mode" onchange="togglePosMode()">
                        <option value="anchor" ___POSMODE_ANCHOR___>Theo vị trí neo</option>
                        <option value="custom" ___POSMODE_CUSTOM___>Toạ độ tuỳ chỉnh (pixel)</option>
                    </select>
                    <div class="row">
                        <div>
                            <label>Dọc</label>
                            <select id="pos_v">
                                <option value="top" ___POSV_TOP___>Trên</option>
                                <option value="middle" ___POSV_MID___>Giữa</option>
                                <option value="bottom" ___POSV_BOT___>Dưới</option>
                            </select>
                        </div>
                        <div>
                            <label>Ngang</label>
                            <select id="pos_h">
                                <option value="left" ___POSH_L___>Trái</option>
                                <option value="center" ___POSH_C___>Giữa</option>
                                <option value="right" ___POSH_R___>Phải</option>
                            </select>
                        </div>
                        <div><label>Lề (px)</label><input type="number" id="pos_margin" min="0" max="500" value="___VAL_MARGIN___"></div>
                    </div>
                    <div class="row" id="custom_pos_row" style="display:___CUSTOM_POS_DISPLAY___;">
                        <div><label>X (0–1920)</label><input type="number" id="text_pos_x" min="0" max="1920" value="___VAL_TEXT_POS_X___"></div>
                        <div><label>Y (0–1080)</label><input type="number" id="text_pos_y" min="0" max="1080" value="___VAL_TEXT_POS_Y___"></div>
                    </div>
                </div>
            </div>

            <div class="card fold">
                <div class="card-head" onclick="this.parentNode.classList.toggle('open')"><span class="num">6</span><div><h3>Vùng chữ &amp; bù tỉ lệ</h3><p>Né phần màn bị che, bù chữ hẹp khi màn không 16:9</p></div></div>
                <div class="card-body">
                    <p class="hint" style="margin-top:0;">Vùng chữ tính theo khung 1920×1080: điểm đầu là góc trên-trái, điểm cuối là góc dưới-phải. Vị trí và hiệu ứng cuộn chạy trong vùng này.</p>
                    <div class="row">
                        <div><label>Điểm đầu X1</label><input type="number" id="text_x1" min="0" max="1920" value="___VAL_TEXT_X1___"></div>
                        <div><label>Điểm đầu Y1</label><input type="number" id="text_y1" min="0" max="1080" value="___VAL_TEXT_Y1___"></div>
                    </div>
                    <div class="row">
                        <div><label>Điểm cuối X2</label><input type="number" id="text_x2" min="0" max="1920" value="___VAL_TEXT_X2___"></div>
                        <div><label>Điểm cuối Y2</label><input type="number" id="text_y2" min="0" max="1080" value="___VAL_TEXT_Y2___"></div>
                    </div>
                    <button type="button" class="btn btn-ghost" onclick="setTextRegionFull()" style="margin-bottom:14px;">↺ Toàn màn hình (0,0 → 1920,1080)</button>
                    <label>Tự bù độ rộng chữ theo tỉ lệ màn LED</label>
                    <select id="text_auto_fit">
                        <option value="on" ___TEXT_AUTO_FIT_ON___>✅ Tự bù — chữ giữ đúng dáng trên LED</option>
                        <option value="off" ___TEXT_AUTO_FIT_OFF___>⭕ Tắt — chỉnh tay Ngang/Dọc bên dưới</option>
                    </select>
                    <p class="hint">Áp dụng ở chế độ "Theo tỉ lệ màn LED". Khi bật, Ngang/Dọc bên dưới vẫn dùng để tinh chỉnh thêm (100% = đúng dáng).</p>
                    <div class="row">
                        <div>
                            <label>Ngang: <span id="scale_x_display">___VAL_SCALE_X___</span>%</label>
                            <div class="steps">
                                <button type="button" class="btn-step" onclick="stepScale('x',-10)">−10</button>
                                <button type="button" class="btn-step" onclick="stepScale('x',-1)">−1</button>
                                <button type="button" class="btn-step" onclick="stepScale('x',1)">+1</button>
                                <button type="button" class="btn-step" onclick="stepScale('x',10)">+10</button>
                            </div>
                            <input type="number" id="text_scale_x" min="10" max="300" value="___VAL_SCALE_X___" oninput="document.getElementById('scale_x_display').textContent=this.value">
                        </div>
                        <div>
                            <label>Dọc: <span id="scale_y_display">___VAL_SCALE_Y___</span>%</label>
                            <div class="steps">
                                <button type="button" class="btn-step" onclick="stepScale('y',-10)">−10</button>
                                <button type="button" class="btn-step" onclick="stepScale('y',-1)">−1</button>
                                <button type="button" class="btn-step" onclick="stepScale('y',1)">+1</button>
                                <button type="button" class="btn-step" onclick="stepScale('y',10)">+10</button>
                            </div>
                            <input type="number" id="text_scale_y" min="10" max="300" value="___VAL_SCALE_Y___" oninput="document.getElementById('scale_y_display').textContent=this.value">
                        </div>
                    </div>
                </div>
            </div>

            <div class="card fold">
                <div class="card-head" onclick="this.parentNode.classList.toggle('open')"><span class="num">7</span><div><h3>Tải phông chữ lên USB</h3><p>File .ttf / .otf, không cần rút USB</p></div></div>
                <div class="card-body">
                    <form method="POST" action="/upload_font" enctype="multipart/form-data">
                        <div class="row">
                            <div style="flex:2;"><input type="file" name="font_file" accept=".ttf,.otf" required></div>
                            <div><button type="submit" class="btn btn-ok" style="margin-bottom:14px;">Tải lên</button></div>
                        </div>
                    </form>
                </div>
            </div>

            <div class="card fold">
                <div class="card-head" onclick="this.parentNode.classList.toggle('open')"><span class="num">8</span><div><h3>Khôi phục cài đặt chữ</h3><p>Dùng khi lỡ chỉnh rối, cần về trạng thái chắc chắn chạy</p></div></div>
                <div class="card-body">
                    <form method="POST" action="/reset_text_settings"
                          onsubmit="return confirm('Reset TOÀN BỘ cài đặt chữ VJ (chữ, font, màu, hiệu ứng, vị trí, vùng, tỉ lệ) về mặc định gốc? Không đụng tới cấu hình Mapping video.');">
                        <button type="submit" class="btn btn-danger" style="margin-bottom:14px;">↺ Reset toàn bộ cài đặt chữ về mặc định</button>
                    </form>
                </div>
            </div>
        </div>

        <!-- TAB 1: MÀN LED -->
        <div id="panel-1" class="panel">
            <div class="card">
                <div class="card-head"><span class="num">1</span><div><h3>Chế độ ra màn LED</h3><p>Output HDMI luôn là 1920×1080</p></div></div>
                <div class="card-body">
                    <label>Chế độ hiển thị video</label>
                    <select id="video_mode" onchange="handleMappingModeChange()">
                        <option value="full" ___MODE_FULL___>Tràn viền 16:9 (1920×1080)</option>
                        <option value="crop" ___MODE_CROP___>PIP — đặt video vào một vùng</option>
                        <option value="portrait_crop" ___MODE_PORTRAIT___>Theo tỉ lệ màn LED (dọc / gần vuông)</option>
                    </select>
                    <div id="map_box">
                        <div class="row" id="map_geometry">
                            <div><label>Rộng W</label><input type="number" id="map_w" min="1" max="1920" value="___VAL_W___" onchange="constrainMappingGeometry()"></div>
                            <div><label>Cao H</label><input type="number" id="map_h" min="1" max="1080" value="___VAL_H___" onchange="constrainMappingGeometry()"></div>
                        </div>
                        <div class="row" id="map_offsets">
                            <div><label>Lệch trái X</label><input type="number" id="map_x" min="0" max="1920" value="___VAL_X___" onchange="constrainMappingGeometry()"></div>
                            <div><label>Lệch trên Y</label><input type="number" id="map_y" min="0" max="1080" value="___VAL_Y___" onchange="constrainMappingGeometry()"></div>
                        </div>
                        <p class="hint" id="map_hint">Vùng PIP luôn nằm trong khung 1920×1080; X/Y tự giới hạn để W/H không tràn khỏi khung.</p>
                    </div>
                    <div id="portrait_ratio_box" class="sub" style="display:none;">
                        <label>Tỉ lệ màn LED (rộng : cao) — mét hay pixel đều được</label>
                        <div class="row">
                            <div><label>Rộng</label><div class="stepper"><button type="button" onclick="stepRatio('portrait_rw',-0.5)">−</button><input type="number" id="portrait_rw" min="0.1" max="100" step="0.1" value="___VAL_PRW___" oninput="updatePortraitPreview()"><button type="button" onclick="stepRatio('portrait_rw',0.5)">+</button></div></div>
                            <div><label>Cao</label><div class="stepper"><button type="button" onclick="stepRatio('portrait_rh',-0.5)">−</button><input type="number" id="portrait_rh" min="0.1" max="100" step="0.1" value="___VAL_PRH___" oninput="updatePortraitPreview()"><button type="button" onclick="stepRatio('portrait_rh',0.5)">+</button></div></div>
                        </div>
                        <div class="chips">
                            <button type="button" class="ratio-chip" onclick="setPortraitRatio(2,3)">2 × 3</button>
                            <button type="button" class="ratio-chip" onclick="setPortraitRatio(3,4)">3 × 4</button>
                            <button type="button" class="ratio-chip" onclick="setPortraitRatio(9,16)">9 : 16</button>
                            <button type="button" class="ratio-chip" onclick="setPortraitRatio(1,2)">1 × 2</button>
                            <button type="button" class="ratio-chip" onclick="setPortraitRatio(1,1)">Vuông</button>
                        </div>
                        <p id="portrait_ratio_preview" class="preview"></p>
                    </div>
                    <p id="portrait_crop_help" class="hint" style="display:none;">Cắt giữa nguồn đúng tỉ lệ màn LED rồi phủ kín output 1920×1080. Processor map cả khung vào màn LED nên hình về đúng tỉ lệ, không méo. Video quay dọc bằng điện thoại được tự xoay đúng chiều.</p>
                </div>
            </div>
            <div class="card">
                <div class="card-head"><span class="num">2</span><div><h3>Cỡ hình video</h3><p>Giữ cố định, lưu vào USB</p></div></div>
                <div class="card-body">
                    <select id="scale_mode">
                        <option value="0" ___SCALE_0___>Gốc — giữ tỉ lệ, có thể có viền đen</option>
                        <option value="1" ___SCALE_1___>Tràn — lấp đầy, có thể méo hình</option>
                        <option value="2" ___SCALE_2___>Zoom — giữ tỉ lệ, cắt viền để lấp đầy</option>
                    </select>
                </div>
            </div>
        </div>

        <!-- TAB 3: HỆ THỐNG -->
        <div id="panel-3" class="panel">
            <div class="card">
                <div class="card-head"><span class="num">1</span><div><h3>Trạng thái</h3><p>Mạng và lưu cấu hình</p></div></div>
                <div class="card-body">
                    <div class="stat-grid">
                        <div class="stat"><small>Địa chỉ IP</small><b style="color:#22d3ee;">___NET_IP___</b></div>
                        <div class="stat"><small>Tên máy</small><b>___NET_HOSTNAME___</b></div>
                        <div class="stat"><small>Wi-Fi</small><b>___NET_SSID___</b></div>
                        <div class="stat"><small>Chế độ Wi-Fi</small><b>___NET_WIFI_MODE___</b></div>
                        <div class="stat"><small>Tự lưu vào USB</small><b><span class="pill" style="background:#14532d;color:#86efac;">ĐANG BẬT</span></b></div>
                    </div>
                    <div class="row" style="align-items:center;margin-bottom:14px;">
                        <div style="flex:0 0 auto;min-width:0;"><button id="performance_button" type="button" class="btn btn-ghost" onclick="showPerformance()" style="width:auto;padding:0 16px;">📊 Đo FPS / CPU</button></div>
                        <div><span id="performance_result" aria-live="polite" style="color:#cbd5e1;font-weight:700;"></span></div>
                    </div>
                    <p class="hint">Mở trang này từ điện thoại khác: http://___NET_IP___:8080</p>
                </div>
            </div>

            <div class="card">
                <div class="card-head"><span class="num">2</span><div><h3>Âm lượng</h3><p>Áp dụng ngay</p></div></div>
                <div class="card-body">
                    <div class="vol-big">___VOLUME_DISPLAY___%</div>
                    <div class="steps" style="margin-bottom:14px;">
                        <form method="POST" action="/adjust_volume" style="flex:1;margin:0;display:flex;"><input type="hidden" name="delta" value="-10"><button type="submit" class="btn-step">− 10</button></form>
                        <form method="POST" action="/adjust_volume" style="flex:1;margin:0;display:flex;"><input type="hidden" name="delta" value="-5"><button type="submit" class="btn-step">− 5</button></form>
                        <form method="POST" action="/adjust_volume" style="flex:1;margin:0;display:flex;"><input type="hidden" name="delta" value="5"><button type="submit" class="btn-step">+ 5</button></form>
                        <form method="POST" action="/adjust_volume" style="flex:1;margin:0;display:flex;"><input type="hidden" name="delta" value="10"><button type="submit" class="btn-step">+ 10</button></form>
                    </div>
                </div>
            </div>

            <div class="card">
                <div class="card-head"><span class="num">3</span><div><h3>Thao tác</h3><p>Dùng khi cần xử lý sự cố tại hiện trường</p></div></div>
                <div class="card-body">
                    ___RESTART_MSG___
                    <form method="POST" action="/restart_player" style="margin-bottom:10px;"
                          onsubmit="return confirm('Khởi động lại trình phát video? Video và chữ VJ sẽ tạm dừng vài giây rồi tự chạy lại.');">
                        <button type="submit" class="btn btn-warn">🔄 Khởi động lại trình phát</button>
                    </form>
                    ___WIFI_MSG___
                    <form method="POST" action="/enable_wifi_ap" style="margin-bottom:14px;">
                        <button type="submit" class="btn btn-ok">📡 Bật trạm phát Wi-Fi dự phòng</button>
                    </form>
                </div>
            </div>

            <div class="card fold release-notes">
                <div class="card-head" onclick="this.parentNode.classList.toggle('open')"><span class="num">i</span><div><h3>Ghi chú phiên bản 2.0</h3><p>Những gì mới trong bản này</p></div></div>
                <div class="card-body">
                    <ul>
                        <li><b>Tab Điều khiển</b>: xem bài đang phát, chuyển bài, tạm dừng, đổi thư mục, VÀO / RA chữ, chọn tên, âm lượng ngay trên điện thoại, không cần Lưu.</li>
                        <li><b>Căn cảm ứng</b>: Cài đặt trên màn cảm ứng > Căn cảm ứng, chạm 4 dấu +, lưu vào USB.</li>
                        <li><b>Thêm 6 hiệu ứng chữ</b>: thở sáng, neon chập chờn, quét sáng, mở từ giữa, lật chữ, nhiễu glitch.</li>
                        <li><b>Cỡ viền</b>: chỉnh − / + từ 0 đến 20 px, thêm viền màu tự chọn, viền + bóng dài, bóng mềm.</li>
                        <li><b>Khoảng cách chữ</b>: chỉnh − / + (−10 đến 60 px) trên web và màn cảm ứng.</li>
                        <li><b>Phông cưới</b>: bố cục mới, mỗi dòng tự chọn phông, cỡ chữ và màu; xếp ngang cùng hàng; thêm, xoá, đổi chỗ dòng; mặc định để trống chữ; co ngang / dọc từng dòng (bù màn LED sai tỉ lệ) và dời vị trí từng hàng trên web.</li>
                        <li><b>Tiêu đề + tên</b>: còn 2 hàng, mỗi hàng chọn riêng phông, cỡ, màu, co giãn, vị trí và hiệu ứng; thêm <b>Tự chuyển tên</b> theo số giây (vòng lại tên đầu), nút AUTO trên màn cảm ứng và trang điều khiển.</li>
                        <li><b>4 kiểu chữ typo</b>: giãn chữ khép vào, đóng dấu, từng từ bật ra, chữ mọc lên.</li>
                        <li><b>6 kiểu chữ VJ</b>: đập theo nhịp, tách màu RGB, rơi từng chữ, vệt bóng, sóng màu chạy qua chữ, cửa chớp (dùng được cho từng hàng Tiêu đề + tên).</li>
                        <li><b>Màn khoá logo</b>: màn cảm ứng để yên 30 giây thì hiện logo, bấm giữ logo 2 giây để mở; Cài đặt có nút Khoá và chọn thời gian tự khoá (tắt, 15 giây đến 5 phút). Logo Hải Tú Event có sẵn, muốn đổi thì chép file logo.png vào gốc USB.</li>
                        <li>Chế độ "Theo tỉ lệ màn LED": chỉnh tỉ lệ màn (vd 2×3, 3×2,5) trên web và màn cảm ứng, luôn phủ kín output 1920×1080; tự xoay video quay dọc bằng điện thoại.</li>
                        <li>Chữ VJ: chase sáng từng chữ, giải mã chữ, bấm VÀO/RA trên màn cảm ứng, bố cục tiêu đề + tên + dòng phụ, danh sách tên bấm TIẾP/LÙI.</li>
                        <li>Tự bù độ rộng chữ theo tỉ lệ màn LED; QR vào Wi-Fi và QR mở trang chỉnh trên màn cảm ứng.</li>
                        <li>Giao diện web và màn cảm ứng làm lại: gọn hơn, nút to hơn.</li>
                        <li>Mapping PIP giới hạn trong khung 1920×1080; phát ảnh rời cùng video (ảnh tự chuyển sau 10 giây).</li>
                    </ul>
                </div>
            </div>
        </div>

        <!-- TAB 4: FILE USB -->
        <div id="panel-4" class="panel">
            ___VIDEO_UPLOAD_MSG___
            <div class="card">
                <div class="card-head"><span class="num">1</span><div><h3>Tải video / ảnh lên USB</h3><p>Ảnh tĩnh tự chuyển sau 10 giây</p></div></div>
                <div class="card-body">
                    <div class="row">
                        <div>
                            <label>Danh mục</label>
                            <select id="upload_category" name="category" required>
                                <option value="DJ">DJ</option>
                                <option value="Bolero">Bolero</option>
                                <option value="AnhCuoi">Ảnh Cưới</option>
                                <option value="HieuUng">Hiệu Ứng</option>
                            </select>
                        </div>
                        <div style="flex:2;"><label>Chọn file</label><input type="file" id="upload_file_input" accept=".mp4,.mkv,.avi,.mov,.ts,.jpg,.jpeg,.png,.webp,.bmp"></div>
                    </div>
                    <button type="button" id="upload_submit_btn" class="btn btn-ok" onclick="startVideoUpload()" style="margin-bottom:14px;">⬆️ Tải lên</button>
                    <div id="upload_progress_wrap" style="display:none; margin-bottom:14px;">
                        <div style="background:#0b1224; border-radius:10px; overflow:hidden; height:30px; border:1px solid #26324d;">
                            <div id="upload_progress_bar" style="background:#16a34a; height:100%; width:0%; transition:width 0.15s; display:flex; align-items:center; justify-content:center; color:white; font-weight:bold; font-size:13px; white-space:nowrap;">0%</div>
                        </div>
                        <p id="upload_progress_text" style="text-align:center; margin:8px 0 0 0; color:#8b9bb8; font-size:12px;"></p>
                    </div>
                </div>
            </div>
            <div class="card">
                <div class="card-head"><span class="num">2</span><div><h3>File trên USB</h3><p>Tìm, xem dung lượng, xoá</p></div></div>
                <div class="card-body">
                    <div class="file-manager-toolbar">
                        <input class="file-search" id="file_search" type="search" placeholder="🔎 Tìm tên file..." oninput="renderFileList()">
                        <button class="file-refresh" id="file_refresh_button" type="button" onclick="loadFileList()">↻ Làm mới</button>
                    </div>
                    <p class="file-summary" id="file-list-summary"></p>
                    <div id="file-list-container" style="color:#8b9bb8;margin-bottom:14px;">Đang tải danh sách file...</div>
                </div>
            </div>
        </div>
    </div>

    <form method="POST" id="mainForm" style="display:none;">
        <input type="hidden" name="mode" id="post_mode">
        <input type="hidden" name="w" id="post_w"><input type="hidden" name="h" id="post_h">
        <input type="hidden" name="x" id="post_x"><input type="hidden" name="y" id="post_y">
        <input type="hidden" name="scale_mode" id="post_scale_mode">
        <input type="hidden" name="portrait_rw" id="post_portrait_rw"><input type="hidden" name="portrait_rh" id="post_portrait_rh">
        <input type="hidden" name="effect" id="post_effect">
        <input type="hidden" name="speed" id="post_speed">
        <input type="hidden" name="text_raw" id="post_text_raw">
        <input type="hidden" name="color" id="post_color">
        <input type="hidden" name="text_color_mode" id="post_text_color_mode">
        <input type="hidden" name="color_cycle_seconds" id="post_color_cycle_seconds">
        <input type="hidden" name="font" id="post_font">
        <input type="hidden" name="size" id="post_size">
        <input type="hidden" name="border" id="post_border">
        <input type="hidden" name="pos_v" id="post_pos_v">
        <input type="hidden" name="pos_h" id="post_pos_h">
        <input type="hidden" name="pos_margin" id="post_pos_margin">
        <input type="hidden" name="fade" id="post_fade">
        <input type="hidden" name="fade_duration" id="post_fade_duration">
        <input type="hidden" name="text_x1" id="post_text_x1">
        <input type="hidden" name="text_y1" id="post_text_y1">
        <input type="hidden" name="text_x2" id="post_text_x2">
        <input type="hidden" name="text_y2" id="post_text_y2">
        <input type="hidden" name="text_scale_x" id="post_text_scale_x">
        <input type="hidden" name="text_auto_fit" id="post_text_auto_fit">
        <input type="hidden" name="text_scale_y" id="post_text_scale_y">
        <input type="hidden" name="pos_mode" id="post_pos_mode">
        <input type="hidden" name="text_pos_x" id="post_text_pos_x">
        <input type="hidden" name="text_pos_y" id="post_text_pos_y">
        <input type="hidden" name="text_enabled" id="post_text_enabled">
        <input type="hidden" name="border_size" id="post_border_size">
        <input type="hidden" name="border_color" id="post_border_color">
        <input type="hidden" name="letter_spacing" id="post_letter_spacing">
        <input type="hidden" name="chase_width" id="post_chase_width">
        <input type="hidden" name="show_mode" id="post_show_mode">
        <input type="hidden" name="layout" id="post_layout">
        <input type="hidden" name="wedding_lines" id="post_wedding_lines">
        <input type="hidden" name="title_text" id="post_title_text">
        <input type="hidden" name="title_rows" id="post_title_rows">
        <input type="hidden" name="list_auto" id="post_list_auto">
        <input type="hidden" name="list_auto_sec" id="post_list_auto_sec">
        <input type="hidden" name="list_enabled" id="post_list_enabled">
        <input type="hidden" name="text_list" id="post_text_list">
        <input type="hidden" name="return_tab" id="post_return_tab" value="2">
    </form>
    <div class="savebar"><div class="savebar-inner">
        <div class="savebar-hint">Chỉnh xong bấm Lưu. Cấu hình áp dụng ngay và tự ghi vào USB.</div>
        <button class="save" onclick="saveData()">💾 LƯU CẤU HÌNH</button>
    </div></div>
<script>
    // ---- tab Điều khiển: hỏi trạng thái máy phát mỗi giây, bấm nút là gửi lệnh ngay ----
    var rcState = null, rcFilesKey = '', rcFiles = [], rcTimer = null, rcFails = 0, rcBusy = false;
    function rcEl(id) { return document.getElementById(id); }
    function rcFmt(sec) {
        if (sec === null || sec === undefined || isNaN(sec)) return '00:00';
        sec = Math.max(0, Math.floor(sec));
        var h = Math.floor(sec / 3600), m = Math.floor((sec % 3600) / 60), s = sec % 60;
        var mm = (m < 10 ? '0' : '') + m, ss = (s < 10 ? '0' : '') + s;
        return h > 0 ? h + ':' + mm + ':' + ss : mm + ':' + ss;
    }
    function rcPoll() {
        if (rcBusy) return;
        rcBusy = true;
        var xhr = new XMLHttpRequest();
        xhr.open('GET', '/api/remote?k=' + encodeURIComponent(rcFilesKey), true);
        xhr.timeout = 4000;
        xhr.onload = function() {
            rcBusy = false;
            if (xhr.status !== 200) { rcOffline(); return; }
            try { rcRender(JSON.parse(xhr.responseText)); } catch (e) { rcOffline(); return; }
            rcFails = 0; rcEl('rc_offline').style.display = 'none';
        };
        xhr.onerror = xhr.ontimeout = function() { rcBusy = false; rcOffline(); };
        xhr.send();
    }
    function rcOffline() { rcFails++; if (rcFails >= 3) rcEl('rc_offline').style.display = 'block'; }
    function rcSend(cmd, arg) {
        var xhr = new XMLHttpRequest();
        xhr.open('POST', '/api/remote', true);
        xhr.setRequestHeader('Content-Type', 'application/json');
        xhr.onload = function() { setTimeout(rcPoll, 250); setTimeout(rcPoll, 900); };
        xhr.onerror = rcOffline;
        xhr.send(JSON.stringify({cmd: cmd, arg: (arg === undefined ? null : arg)}));
        if (cmd === 'mode') rcEl('rc_modes').className = 'rc-modes';
    }
    function rcToggleModes() {
        var b = rcEl('rc_modes');
        b.className = b.className.indexOf('open') >= 0 ? 'rc-modes' : 'rc-modes open';
    }
    function rcSeek(ev) {
        if (!rcState || !rcState.dur) return;
        var bar = rcEl('rc_bar'), r = bar.getBoundingClientRect();
        var f = Math.max(0, Math.min(1, (ev.clientX - r.left) / r.width));
        rcSend('seek', Math.round(f * rcState.dur * 10) / 10);
    }
    function rcRender(st) {
        if (!st.ready) { rcEl('rc_status').textContent = 'Máy phát đang khởi động…'; return; }
        rcState = st;
        rcEl('rc_status').textContent = st.status || '';
        rcEl('rc_status').style.color = st.status_color || '#8b9bb8';
        rcEl('rc_usb').textContent = st.usb ? '● USB' : '○ CHƯA CÓ USB';
        rcEl('rc_usb').style.color = st.usb ? '#4ade80' : '#f87171';
        var cat = null, i;
        for (i = 0; i < st.categories.length; i++) if (st.categories[i].id === st.folder) cat = st.categories[i];
        rcEl('rc_title').textContent = st.playing ? (st.now || '') : 'Không phát — đang hiện ảnh nền';
        rcEl('rc_meta').textContent = st.playing && cat ? (cat.name + ' · ' + (st.index + 1) + '/' + rcFiles.length) : '';
        var pct = (st.pos !== null && st.dur) ? Math.min(100, st.pos / st.dur * 100) : 0;
        rcEl('rc_fill').style.width = pct + '%';
        rcEl('rc_pos').textContent = rcFmt(st.pos);
        rcEl('rc_dur').textContent = rcFmt(st.dur);
        var pb = rcEl('rc_play');
        pb.textContent = st.paused ? '▶' : '❚❚';
        pb.className = st.paused ? 'rc-play paused' : 'rc-play';
        pb.disabled = rcEl('rc_prev').disabled = rcEl('rc_next').disabled = !st.playing;

        var cats = rcEl('rc_cats');
        if (!cats.childNodes.length) {
            st.categories.forEach(function(c) {
                var b = document.createElement('button');
                b.className = 'rc-cat'; b.textContent = c.name; b.setAttribute('data-id', c.id);
                b.onclick = function() { rcSend('category', c.id); };
                cats.appendChild(b);
            });
        }
        Array.prototype.forEach.call(cats.childNodes, function(b) {
            var c = null;
            for (var k = 0; k < st.categories.length; k++) if (st.categories[k].id === b.getAttribute('data-id')) c = st.categories[k];
            var on = c && c.id === st.folder;
            b.style.borderColor = c.color;
            b.style.background = on ? c.color : '#121a2e';
            b.style.color = on ? '#fff' : c.color;
        });

        rcEl('rc_mode').textContent = st.mode_label;
        Array.prototype.forEach.call(rcEl('rc_modes').childNodes, function(b) {
            if (b.getAttribute) b.className = b.getAttribute('data-m') === st.mode ? 'on' : '';
        });
        rcEl('rc_scale').textContent = st.scale_label;
        rcEl('rc_loop').textContent = st.loop_single ? '1 BÀI' : 'TẤT CẢ';
        rcEl('rc_loop_c').style.background = st.loop_single ? '#c084fc' : '#60a5fa';
        rcEl('rc_vol').textContent = (st.volume === null || st.volume === undefined) ? '—' : st.volume + '%';

        var t = st.text, manual = t.show_mode === 'manual';
        var txt = !t.enabled ? 'TẮT' : (manual ? (t.live === 'in' ? 'ĐANG VÀO' : 'ĐANG RA') : 'BẬT');
        rcEl('rc_txt').textContent = txt;
        rcEl('rc_txt_c').style.background = !t.enabled ? '#8b9bb8' : (manual && t.live !== 'in' ? '#fbbf24' : '#4ade80');
        rcEl('rc_t_on').textContent = t.enabled ? '● Chữ: BẬT' : '○ Chữ: TẮT';
        rcEl('rc_t_on').className = t.enabled ? 'on' : '';
        rcEl('rc_t_mode').textContent = manual ? 'Hiện: BẤM VÀO / RA' : 'Hiện: LUÔN HIỆN';
        rcEl('rc_t_in').disabled = !manual; rcEl('rc_t_out').disabled = !manual;
        rcEl('rc_t_in').className = 'big' + (manual && t.live === 'in' ? ' in-on' : '');
        rcEl('rc_t_out').className = 'big' + (manual && t.live !== 'in' ? ' out-on' : '');
        var hasList = t.list_enabled && t.list.length > 0;
        rcEl('rc_n_prev').disabled = !hasList; rcEl('rc_n_next').disabled = !hasList;
        rcEl('rc_n_auto').disabled = !hasList;
        rcEl('rc_n_auto').textContent = (hasList && t.list_auto) ? ('● Tự chuyển tên: ' + (t.list_auto_sec >= 60 ? '1 phút' : t.list_auto_sec + ' giây') + ' (bấm đổi mốc)') : '○ Tự chuyển tên: TẮT';
        rcEl('rc_n_auto').className = (hasList && t.list_auto) ? 'on' : '';
        rcEl('rc_n_cap').textContent = hasList ? ('TÊN ' + (t.list_index + 1) + '/' + t.list.length) : 'DANH SÁCH TÊN';
        rcEl('rc_n_name').textContent = hasList ? t.list[t.list_index] : 'Đang tắt (bật ở tab Chữ VJ)';
        rcEl('rc_ef').textContent = t.ef_value || t.effect_name;
        rcEl('rc_ef_cap').textContent = (t.ef_cap || 'HIỆU ỨNG') + (t.two_rows ? ' ⇄' : '');
        rcEl('rc_bd_cap').textContent = (t.bd_cap || 'KIỂU VIỀN') + (t.two_rows ? ' ⇄' : '');
        ['rc_ef_box', 'rc_bd_box'].forEach(id => rcEl(id).style.cursor = t.two_rows ? 'pointer' : 'default');
        rcEl('rc_bd').textContent = t.bd_value || t.border_name || '—';
        rcEl('rc_bs').textContent = t.border_size || '—';
        rcEl('rc_sp').textContent = (t.letter_spacing === undefined) ? '—' : (t.letter_spacing + ' px');

        if (st.files) { rcFiles = st.files; rcFilesKey = st.files_key || ''; rcBuildList(); }
        rcEl('rc_list_title').textContent = cat ? ('Danh sách phát · ' + cat.name) : 'Danh sách phát';
        Array.prototype.forEach.call(rcEl('rc_list').childNodes, function(row, idx) {
            if (row.className && row.className.indexOf('rc-item') === 0) row.className = idx === st.index ? 'rc-item cur' : 'rc-item';
        });
    }
    function rcBuildList() {
        var box = rcEl('rc_list');
        while (box.firstChild) box.removeChild(box.firstChild);
        if (!rcFiles.length) {
            var e = document.createElement('div'); e.className = 'rc-empty';
            e.textContent = 'Chưa phát mục nào. Chọn DJ, Bolero, Ảnh cưới hoặc Hiệu ứng ở trên.';
            box.appendChild(e); return;
        }
        rcFiles.forEach(function(name, idx) {
            var row = document.createElement('div'); row.className = 'rc-item';
            var n = document.createElement('span'); n.textContent = idx + 1;
            var b = document.createElement('b'); b.textContent = name;
            row.appendChild(n); row.appendChild(b);
            row.onclick = function() { rcSend('play', idx); };
            box.appendChild(row);
        });
    }
    function rcStart() {
        if (rcTimer) return;
        rcPoll();
        rcTimer = setInterval(function() { if (document.body.dataset.activeTab === '0' && !document.hidden) rcPoll(); }, 1000);
    }
    window.addEventListener('load', rcStart);
</script>
</body></html>"""

class WebHandler(BaseHTTPRequestHandler):
    def check_auth(self):
        if self.headers.get('Authorization') != AUTH_KEY:
            self.send_response(401)
            self.send_header('WWW-Authenticate', 'Basic realm="HaiTuEvent Kiosk"')
            self.end_headers()
            return False
        return True
    def log_message(self, format, *args): pass
    
    def do_GET(self):
        if not self.check_auth(): return
        req_path = urllib.parse.urlsplit(self.path).path
        if req_path == "/api/files":
            self.handle_list_files()
            return
        if req_path == "/api/remote":
            self.handle_remote_state()
            return
        if req_path == "/api/performance":
            self.handle_performance()
            return
        # FIX BUG: KHÔNG gọi sync_usb_config() ở đây nữa.
        # sync_usb_config() -> find_usb_path() -> mount_usbs() thực hiện umount/lsblk/mount/chmod
        # trên TOÀN BỘ USB mỗi khi trang web được load — mà trang này tự load lại ngay sau khi
        # bấm "LƯU CẤU HÌNH" (do POST redirect 303 về "/"). Việc unmount/remount USB liên tục
        # trong lúc video đang phát TỪ CHÍNH USB đó gây tranh chấp I/O -> video bị giật mỗi lần lưu.
        # Việc đồng bộ cấu hình từ USB giờ chỉ chạy khi khởi động (auto_start) hoặc khi bấm nút
        # "USB" trên màn hình kiosk (reload_usb) — những lúc video không đang phát liên tục.
        
        config = {
            "mode": "full", "w": 1920, "h": 1080, "x": 0, "y": 0, "scale_mode": 0,
            "portrait_rw": 9, "portrait_rh": 16,
            "effect": "static", "speed": 5, "text_raw": "Màn Hình Led Hải Tú", 
            "font": "Arial Black", "color": "#00ffff", "size": 80, "border": "thick_black",
            "pos_v": "bottom", "pos_h": "center", "pos_margin": 80, "fade": "on", "fade_duration": 0.3,
            "text_x1": 0, "text_y1": 0, "text_x2": 1920, "text_y2": 1080,
            "text_scale_x": 100, "text_scale_y": 100, "text_auto_fit": "on",
            "pos_mode": "anchor", "text_pos_x": 960, "text_pos_y": 1000,
            "text_enabled": "off"
        }
        config.update({k: v for k, v in DEFAULT_TEXT_FIELDS.items()
                       if k in ("chase_width", "show_mode", "layout", "title_text", "sub_text",
                                "title_size_pct", "title_color", "list_enabled", "text_list", "list_index",
                                "wedding_lines", "list_auto", "list_auto_sec")})
        try:
            if os.path.exists(JSON_FILE):
                with open(JSON_FILE, "r", encoding="utf-8") as f: config.update(json.load(f))
        except: pass

        html = HTML_TEMPLATE
        html = html.replace("___MODE_FULL___", "selected" if config.get('mode') == 'full' else "")
        html = html.replace("___MODE_CROP___", "selected" if config.get('mode') == 'crop' else "")
        html = html.replace("___MODE_PORTRAIT___", "selected" if config.get('mode') == 'portrait_crop' else "")
        html = html.replace("___VAL_W___", str(config.get('w', 1920)))
        html = html.replace("___VAL_H___", str(config.get('h', 1080)))
        html = html.replace("___VAL_X___", str(config.get('x', 0)))
        html = html.replace("___VAL_Y___", str(config.get('y', 0)))
        html = html.replace("___VAL_PRW___", str(safe_ratio_part(config.get('portrait_rw', 9), 9)))
        html = html.replace("___VAL_PRH___", str(safe_ratio_part(config.get('portrait_rh', 16), 16)))
        sm = safe_int(config.get('scale_mode', 0), 0, lo=0, hi=2)
        html = html.replace("___SCALE_0___", "selected" if sm == 0 else "")
        html = html.replace("___SCALE_1___", "selected" if sm == 1 else "")
        html = html.replace("___SCALE_2___", "selected" if sm == 2 else "")
        
        html = html.replace("___EFF_STATIC___", "selected" if config.get('effect') == 'static' else "")
        html = html.replace("___EFF_SCROLL_L___", "selected" if config.get('effect') == 'scroll_left' else "")
        html = html.replace("___EFF_SCROLL_R___", "selected" if config.get('effect') == 'scroll_right' else "")
        html = html.replace("___EFF_POP___", "selected" if config.get('effect') == 'char_pop' else "")
        html = html.replace("___EFF_BLINK___", "selected" if config.get('effect') == 'blink' else "")
        html = html.replace("___EFF_ZOOM___", "selected" if config.get('effect') == 'zoom' else "")
        html = html.replace("___EFF_BOUNCE___", "selected" if config.get('effect') == 'bounce' else "")
        html = html.replace("___EFF_SHAKE___", "selected" if config.get('effect') == 'shake' else "")
        html = html.replace("___EFF_RAINBOW___", "selected" if config.get('effect') == 'rainbow_cycle' else "")
        html = html.replace("___EFF_TYPE___", "selected" if config.get('effect') == 'typewriter' else "")
        html = html.replace("___EFF_SLIDE___", "selected" if config.get('effect') == 'slide_in' else "")
        html = html.replace("___EFF_CHASE___", "selected" if config.get('effect') == 'chase' else "")
        html = html.replace("___EFF_DECODE___", "selected" if config.get('effect') == 'decode' else "")
        for _key, _eff in (("BREATHE", "breathe"), ("NEON", "neon_flicker"), ("SWEEP", "sweep"),
                           ("SPLIT", "split_reveal"), ("FLIP", "flip"), ("GLITCH", "glitch"),
                           ("TRACK", "tracking_in"), ("STAMP", "stamp"), ("WORDPOP", "word_pop"),
                           ("GROW", "grow_up"), ("BEAT", "beat_pulse"), ("RGB", "rgb_split"),
                           ("DROP", "letter_drop"), ("ECHO", "echo_trail"), ("CWAVE", "color_wave"),
                           ("BLINDS", "blinds")):
            html = html.replace(f"___EFF_{_key}___", "selected" if config.get('effect') == _eff else "")
        html = html.replace("___VAL_CHASE_W___", str(safe_int(config.get('chase_width', 2), 2, lo=1, hi=8)))
        html = html.replace("___SHOW_ALWAYS___", "" if config.get('show_mode') == 'manual' else "selected")
        html = html.replace("___SHOW_MANUAL___", "selected" if config.get('show_mode') == 'manual' else "")
        _layout = config.get('layout') if config.get('layout') in ("title_name", "wedding") else "single"
        html = html.replace("___LAYOUT_SINGLE___", "selected" if _layout == "single" else "")
        html = html.replace("___LAYOUT_TITLE___", "selected" if _layout == "title_name" else "")
        html = html.replace("___LAYOUT_WEDDING___", "selected" if _layout == "wedding" else "")
        html = html.replace("___LAYOUT_BOX_DISPLAY___", "block" if _layout == "title_name" else "none")
        html = html.replace("___WEDDING_BOX_DISPLAY___", "block" if _layout == "wedding" else "none")
        html = html.replace("___TEXT_MAIN_DISPLAY___", "none" if _layout == "wedding" else "block")
        html = html.replace("___WD_MAX___", str(WEDDING_MAX_LINES))
        html = html.replace("___WD_SMIN___", str(WEDDING_SCALE_MIN)).replace("___WD_SMAX___", str(WEDDING_SCALE_MAX))
        html = html.replace("___WD_OX___", str(WEDDING_OFFSET_X)).replace("___WD_OY___", str(WEDDING_OFFSET_Y))
        html = html.replace("___VAL_WEDDING___", html_escape(json.dumps(
            sanitize_wedding_lines(config.get('wedding_lines')), ensure_ascii=False)))
        html = html.replace("___VAL_TITLE_TEXT___", html_escape(config.get('title_text', '')))
        html = html.replace("___VAL_TITLE_ROWS___", html_escape(json.dumps(sanitize_title_rows(config.get('title_rows'), config), ensure_ascii=False)))
        html = html.replace("___TN_BORDERS___", json.dumps([[b, BORDER_NAMES.get(b, b)] for b in BORDER_STYLES], ensure_ascii=False))
        html = html.replace("___TN_EFFECTS___", json.dumps([[e, TEXT_EFFECT_NAMES.get(e, e)] for e in TEXT_EFFECTS], ensure_ascii=False))
        _la = config.get('list_auto') == 'on'
        html = html.replace("___LIST_AUTO_ON___", "selected" if _la else "").replace("___LIST_AUTO_OFF___", "" if _la else "selected")
        _las = snap_auto_sec(config.get('list_auto_sec', 5))
        html = html.replace("___LA_OPTIONS___", "".join(
            f'<option value="{x}"{" selected" if x == _las else ""}>{auto_sec_label(x)}</option>' for x in LIST_AUTO_STEPS))
        html = html.replace("___LIST_ON___", "selected" if config.get('list_enabled') == 'on' else "")
        html = html.replace("___LIST_OFF___", "" if config.get('list_enabled') == 'on' else "selected")
        html = html.replace("___LIST_BOX_DISPLAY___", "block" if config.get('list_enabled') == 'on' else "none")
        _items = parse_text_list(config.get('text_list', ''))
        _idx = safe_int(config.get('list_index', 0), 0, lo=0, hi=max(0, len(_items) - 1))
        html = html.replace("___LIST_NOW___", html_escape(f"Đang hiện: {_idx + 1}/{len(_items)} · {_items[_idx]}" if _items else "Danh sách đang trống"))
        html = html.replace("___VAL_TEXT_LIST___", html_escape(config.get('text_list', '')))
        
        html = html.replace("___VAL_SPEED___", str(config.get('speed', 5)))
        html = html.replace("___VAL_TEXT___", html_escape(config.get('text_raw', 'Màn Hình Led Hải Tú')))
        html = html.replace("___VAL_COLOR___", config.get('color', '#00ffff'))
        text_color_mode = config.get('text_color_mode', 'fixed')
        if text_color_mode not in ('fixed', 'rainbow'):
            text_color_mode = 'fixed'
        html = html.replace("___TEXT_COLOR_FIXED___", "selected" if text_color_mode == 'fixed' else "")
        html = html.replace("___TEXT_COLOR_RAINBOW___", "selected" if text_color_mode == 'rainbow' else "")
        html = html.replace("___COLOR_CYCLE_SECONDS___", str(safe_int(config.get('color_cycle_seconds', 24), 24, lo=3, hi=120)))
        html = html.replace("___VAL_SIZE___", str(config.get('size', 80)))
        
        b_val = config.get('border', 'thick_black')
        html = html.replace("___BORD_BLACK___", "selected" if b_val == 'thick_black' else "")
        html = html.replace("___BORD_COLOR___", "selected" if b_val == 'outline_color' else "")
        html = html.replace("___BORD_OSHADOW___", "selected" if b_val == 'outline_shadow' else "")
        html = html.replace("___BORD_SOFT___", "selected" if b_val == 'soft_shadow' else "")
        bsize_val = safe_int(config.get('border_size', -1), -1, lo=-1, hi=BORDER_SIZE_MAX)
        html = html.replace("___VAL_BSIZE_VIEW___", "Theo kiểu" if bsize_val < 0 else str(bsize_val))
        html = html.replace("___VAL_BSIZE___", str(bsize_val))
        html = html.replace("___BSIZE_MAX___", str(BORDER_SIZE_MAX))
        html = html.replace("___VAL_LSP___", str(safe_int(config.get('letter_spacing', 0), 0,
                                                          lo=LETTER_SPACING_MIN, hi=LETTER_SPACING_MAX)))
        html = html.replace("___LSP_MIN___", str(LETTER_SPACING_MIN)).replace("___LSP_MAX___", str(LETTER_SPACING_MAX))
        bcolor_val = config.get('border_color', '#ff0000')
        html = html.replace("___VAL_BCOLOR___", bcolor_val if HEX_COLOR_RE.match(str(bcolor_val)) else '#ff0000')
        html = html.replace("___BORD_RAINBOW___", "selected" if b_val == 'rainbow_outline' else "")
        html = html.replace("___BORD_PULSE___", "selected" if b_val == 'pulse_outline' else "")
        html = html.replace("___BORD_DOUBLE___", "selected" if b_val == 'double_edge' else "")
        html = html.replace("___BORD_CONTRAST___", "selected" if b_val == 'contrast_outline' else "")
        html = html.replace("___BORD_GLOW___", "selected" if b_val == 'glow' else "")
        html = html.replace("___BORD_3D___", "selected" if b_val == 'shadow_3d' else "")
        html = html.replace("___BORD_WHITE___", "selected" if b_val == 'outline_white' else "")
        html = html.replace("___BORD_CHUNKY___", "selected" if b_val == 'chunky_glow' else "")
        html = html.replace("___BORD_METAL___", "selected" if b_val == 'metal_chrome' else "")
        html = html.replace("___BORD_NONE___", "selected" if b_val == 'none' else "")

        pv = config.get('pos_v', 'bottom')
        html = html.replace("___POSV_TOP___", "selected" if pv == 'top' else "")
        html = html.replace("___POSV_MID___", "selected" if pv == 'middle' else "")
        html = html.replace("___POSV_BOT___", "selected" if pv == 'bottom' else "")
        ph = config.get('pos_h', 'center')
        html = html.replace("___POSH_L___", "selected" if ph == 'left' else "")
        html = html.replace("___POSH_C___", "selected" if ph == 'center' else "")
        html = html.replace("___POSH_R___", "selected" if ph == 'right' else "")
        html = html.replace("___VAL_MARGIN___", str(config.get('pos_margin', 80)))
        fade_val = config.get('fade', 'on')
        html = html.replace("___FADE_ON___", "selected" if fade_val == 'on' else "")
        html = html.replace("___FADE_OFF___", "selected" if fade_val == 'off' else "")
        html = html.replace("___VAL_FADE_DUR___", str(config.get('fade_duration', 0.3)))
        html = html.replace("___VAL_TEXT_X1___", str(config.get('text_x1', 0)))
        html = html.replace("___VAL_TEXT_Y1___", str(config.get('text_y1', 0)))
        html = html.replace("___VAL_TEXT_X2___", str(config.get('text_x2', 1920)))
        html = html.replace("___VAL_TEXT_Y2___", str(config.get('text_y2', 1080)))
        html = html.replace("___VAL_SCALE_X___", str(config.get('text_scale_x', 100)))
        auto_fit = config.get('text_auto_fit', 'on') != 'off'
        html = html.replace("___TEXT_AUTO_FIT_ON___", "selected" if auto_fit else "")
        html = html.replace("___TEXT_AUTO_FIT_OFF___", "" if auto_fit else "selected")
        html = html.replace("___VAL_SCALE_Y___", str(config.get('text_scale_y', 100)))
        pos_mode_val = config.get('pos_mode', 'anchor')
        html = html.replace("___POSMODE_ANCHOR___", "selected" if pos_mode_val == 'anchor' else "")
        html = html.replace("___POSMODE_CUSTOM___", "selected" if pos_mode_val == 'custom' else "")
        html = html.replace("___CUSTOM_POS_DISPLAY___", "flex" if pos_mode_val == 'custom' else "none")
        html = html.replace("___VAL_TEXT_POS_X___", str(config.get('text_pos_x', 960)))
        html = html.replace("___VAL_TEXT_POS_Y___", str(config.get('text_pos_y', 1000)))
        text_enabled_val = config.get('text_enabled', 'off')
        html = html.replace("___TEXT_ENABLED_ON___", "selected" if text_enabled_val == 'on' else "")
        html = html.replace("___TEXT_ENABLED_OFF___", "selected" if text_enabled_val == 'off' else "")
        html = html.replace("___TEXT_ENABLED_BORDER_COLOR___", "#16a34a" if text_enabled_val == 'on' else "#ef4444")

        text_reset_status = urllib.parse.parse_qs(urllib.parse.urlsplit(self.path).query).get('text_reset', [None])[0]
        if text_reset_status == "ok":
            text_reset_banner = '<div style="background:#16a34a;color:white;padding:10px;border-radius:6px;margin-bottom:15px;font-weight:bold;">✅ Đã reset cài đặt chữ VJ về mặc định.</div>'
        elif text_reset_status == "loi":
            text_reset_banner = '<div style="background:#ef4444;color:white;padding:10px;border-radius:6px;margin-bottom:15px;font-weight:bold;">❌ Reset thất bại — kiểm tra kiosk_error.log.</div>'
        else:
            text_reset_banner = ""
        html = html.replace("___TEXT_RESET_MSG___", text_reset_banner)

        # Dynamic Fonts từ hệ thống và USB
        fonts = get_available_fonts()
        current_font = config.get('font', 'Arial Black')
        font_options = "".join([f'<option value="{f}" {"selected" if f == current_font else ""}>{f}</option>' for f in fonts])
        html = html.replace("___FONT_OPTIONS___", font_options)

        upload_status = urllib.parse.parse_qs(urllib.parse.urlsplit(self.path).query).get('font_upload', [None])[0]
        upload_msgs = {
            "ok": ("#16a34a", "✅ Tải font lên USB thành công! Font đã có trong danh sách chọn."),
            "loi_khong_co_usb": ("#ef4444", "❌ Không tìm thấy USB đang cắm — cắm USB rồi thử lại."),
            "loi_chua_chon_file": ("#ef4444", "❌ Chưa chọn file, hoặc file rỗng."),
            "loi_sai_dinh_dang": ("#ef4444", "❌ Chỉ nhận file .ttf hoặc .otf."),
            "loi_ghi_usb": ("#ef4444", "❌ Ghi font vào USB thất bại — kiểm tra kiosk_error.log."),
        }
        if upload_status in upload_msgs:
            color, text = upload_msgs[upload_status]
            banner = f'<div style="background:{color};color:white;padding:10px;border-radius:6px;margin-bottom:15px;font-weight:bold;">{text}</div>'
        else:
            banner = ""
        html = html.replace("___UPLOAD_MSG___", banner)

        # Âm lượng hiện tại (Tab HỆ THỐNG)
        current_vol = get_volume()
        html = html.replace("___VOLUME_DISPLAY___", str(current_vol) if current_vol is not None else "?")

        html = html.replace("___APP_VERSION___", APP_VERSION)
        save_status = urllib.parse.parse_qs(urllib.parse.urlsplit(self.path).query).get('config_save', [''])[0]
        save_notices = {
            "ok": ('#14532d', '✅ Đã lưu cấu hình trên Pi và sao lưu vào USB.'),
            "usb_warning": ('#713f12', '⚠️ Đã lưu trên Pi nhưng chưa sao lưu được vào USB.'),
            "error": ('#7f1d1d', '❌ Không lưu được cấu hình trên Pi. Kiểm tra kiosk_error.log.'),
        }
        if save_status in save_notices:
            notice_color, notice_text = save_notices[save_status]
            save_notice = f'<div class="save-notice" style="background:{notice_color};color:white;">{notice_text}</div>'
        else:
            save_notice = ""
        html = html.replace("___SAVE_NOTICE___", save_notice)

        # Thông tin mạng (Tab HỆ THỐNG)
        net = get_network_info()
        html = html.replace("___NET_HOSTNAME___", net["hostname"])
        html = html.replace("___NET_IP___", net["ip"])
        html = html.replace("___NET_SSID___", net["ssid"] or "Không dùng Wi-Fi (hoặc dùng dây LAN)")
        wifi_mode = get_wifi_mode()
        wifi_mode_text = {"ap": "🟢 Đang phát Wi-Fi dự phòng (AP)", "client": "Đang kết nối mạng bình thường"}.get(wifi_mode, "Không xác định")
        html = html.replace("___NET_WIFI_MODE___", wifi_mode_text)

        restart_status = urllib.parse.parse_qs(urllib.parse.urlsplit(self.path).query).get('player_restart', [None])[0]
        if restart_status == "ok":
            restart_banner = '<div style="background:#16a34a;color:white;padding:10px;border-radius:6px;margin-top:15px;font-weight:bold;">✅ Đã gửi lệnh khởi động lại trình phát — chờ vài giây rồi kiểm tra màn hình.</div>'
        elif restart_status == "loi":
            restart_banner = '<div style="background:#ef4444;color:white;padding:10px;border-radius:6px;margin-top:15px;font-weight:bold;">❌ Khởi động lại thất bại — kiểm tra kiosk_error.log.</div>'
        else:
            restart_banner = ""
        html = html.replace("___RESTART_MSG___", restart_banner)

        wifi_status = urllib.parse.parse_qs(urllib.parse.urlsplit(self.path).query).get('wifi_ap', [None])[0]
        if wifi_status == "ok":
            wifi_banner = f'<div style="background:#16a34a;color:white;padding:10px;border-radius:6px;margin-top:10px;font-weight:bold;">✅ Đã bật trạm phát Wi-Fi \'{WIFI_AP_SSID}\'. Mật khẩu: {WIFI_AP_PASSWORD}</div>'
        elif wifi_status == "loi":
            wifi_banner = '<div style="background:#ef4444;color:white;padding:10px;border-radius:6px;margin-top:10px;font-weight:bold;">❌ Bật trạm phát thất bại — kiểm tra card Wi-Fi, NetworkManager và kiosk_error.log.</div>'
        else:
            wifi_banner = ""
        html = html.replace("___WIFI_MSG___", wifi_banner)

        video_upload_status = urllib.parse.parse_qs(urllib.parse.urlsplit(self.path).query).get('video_upload', [None])[0]
        video_upload_msgs = {
            "ok": ("#16a34a", "✅ Tải video/ảnh lên thành công!"),
            "loi_khong_co_usb": ("#ef4444", "❌ Không tìm thấy USB đang cắm — cắm USB rồi thử lại."),
            "loi_sai_danh_muc": ("#ef4444", "❌ Danh mục không hợp lệ."),
            "loi_chua_chon_file": ("#ef4444", "❌ Chưa chọn file, hoặc thiếu tên file."),
            "loi_sai_dinh_dang": ("#ef4444", "❌ Chỉ nhận video .mp4 .mkv .avi .mov .ts hoặc ảnh .jpg .jpeg .png .webp .bmp"),
            "loi_qua_lon": ("#ef4444", "❌ File quá lớn (giới hạn 2GB/lần)."),
            "loi_upload": ("#ef4444", "❌ Tải lên thất bại — kiểm tra kiosk_error.log."),
        }
        if video_upload_status in video_upload_msgs:
            color, text = video_upload_msgs[video_upload_status]
            video_banner = f'<div style="background:{color};color:white;padding:10px;border-radius:6px;margin-bottom:15px;font-weight:bold;">{text}</div>'
        else:
            video_banner = ""
        html = html.replace("___VIDEO_UPLOAD_MSG___", video_banner)

        self.send_response(200)
        self.send_header('Content-type', 'text/html; charset=utf-8')
        self.send_header('Cache-Control', 'no-store')
        self.end_headers()
        self.wfile.write(html.encode('utf-8'))

    def do_POST(self):
        if not self.check_auth(): return
        req_path = urllib.parse.urlsplit(self.path).path
        if req_path == "/upload_font":
            self.handle_font_upload()
            return
        if req_path == "/restart_player":
            self.handle_restart_player()
            return
        if req_path == "/enable_wifi_ap":
            self.handle_enable_wifi_ap()
            return
        if req_path == "/upload_video":
            self.handle_upload_video()
            return
        if req_path == "/delete_video":
            self.handle_delete_video()
            return
        if req_path == "/adjust_volume":
            self.handle_adjust_volume()
            return
        if req_path == "/reset_text_settings":
            self.handle_reset_text_settings()
            return
        if req_path == "/api/remote":
            self.handle_remote_command()
            return
        content_length = safe_int(self.headers.get('Content-Length'), 0, lo=0, hi=1_000_000)
        raw_body = self.rfile.read(content_length).decode('utf-8', errors='replace')
        parsed = urllib.parse.parse_qs(raw_body)
        return_tab = parsed.get('return_tab', ['2'])[0]
        if return_tab not in ('1', '2', '3', '4'):
            return_tab = '2'

        text_raw = parsed.get('text_raw', ['Màn Hình Led Hải Tú'])[0][:200]  # chặn text quá dài làm vỡ layout
        c = parsed.get('color', ['#00ffff'])[0]
        if not HEX_COLOR_RE.match(c): c = "#00ffff"  # chặn màu sai định dạng gây crash khi cắt chuỗi
        f = parsed.get('font', ['Arial Black'])[0].replace("\\", "").replace("{", "").replace("}", "")
        s = safe_int(parsed.get('size', ['80'])[0], 80, lo=10, hi=300)
        b = parsed.get('border', ['thick_black'])[0]
        if b not in BORDER_STYLES: b = "thick_black"
        border_size = safe_int(parsed.get('border_size', ['-1'])[0], -1, lo=-1, hi=BORDER_SIZE_MAX)
        border_color = parsed.get('border_color', ['#ff0000'])[0]
        if not HEX_COLOR_RE.match(border_color): border_color = "#ff0000"
        letter_spacing = safe_int(parsed.get('letter_spacing', ['0'])[0], 0,
                                  lo=LETTER_SPACING_MIN, hi=LETTER_SPACING_MAX)
        effect = parsed.get('effect', ['static'])[0]
        if effect not in TEXT_EFFECTS: effect = "static"
        speed = safe_int(parsed.get('speed', ['5'])[0], 5, lo=1, hi=10)
        text_color_mode = parsed.get('text_color_mode', ['fixed'])[0]
        if text_color_mode not in ("fixed", "rainbow"): text_color_mode = "fixed"
        color_cycle_seconds = safe_int(parsed.get('color_cycle_seconds', ['24'])[0], 24, lo=3, hi=120)

        pos_v = parsed.get('pos_v', ['bottom'])[0]
        if pos_v not in ("top", "middle", "bottom"): pos_v = "bottom"
        pos_h = parsed.get('pos_h', ['center'])[0]
        if pos_h not in ("left", "center", "right"): pos_h = "center"
        pos_margin = safe_int(parsed.get('pos_margin', ['80'])[0], 80, lo=0, hi=500)
        fade = parsed.get('fade', ['on'])[0]
        if fade not in ("on", "off"): fade = "on"
        try:
            fade_duration = float(parsed.get('fade_duration', ['0.3'])[0])
        except (TypeError, ValueError):
            fade_duration = 0.3
        fade_duration = round(clamp(fade_duration, 0.2, 2.0), 2)

        # Vùng hiển thị chữ (điểm đầu X1,Y1 / điểm cuối X2,Y2) — kẹp trong khung 1920x1080,
        # đảm bảo X1<X2 và Y1<Y2 (hoán đổi nếu người dùng nhập ngược), tối thiểu cách nhau 10px
        # để tránh vùng rỗng làm chia cho 0 khi tính toán vị trí/scroll phía marquee.lua.
        text_x1 = safe_int(parsed.get('text_x1', ['0'])[0], 0, lo=0, hi=1920)
        text_y1 = safe_int(parsed.get('text_y1', ['0'])[0], 0, lo=0, hi=1080)
        text_x2 = safe_int(parsed.get('text_x2', ['1920'])[0], 1920, lo=0, hi=1920)
        text_y2 = safe_int(parsed.get('text_y2', ['1080'])[0], 1080, lo=0, hi=1080)
        if text_x1 > text_x2: text_x1, text_x2 = text_x2, text_x1
        if text_y1 > text_y2: text_y1, text_y2 = text_y2, text_y1
        if text_x2 - text_x1 < 10: text_x2 = min(1920, text_x1 + 10)
        if text_y2 - text_y1 < 10: text_y2 = min(1080, text_y1 + 10)
        text_scale_x = safe_int(parsed.get('text_scale_x', ['100'])[0], 100, lo=10, hi=300)
        text_scale_y = safe_int(parsed.get('text_scale_y', ['100'])[0], 100, lo=10, hi=300)

        pos_mode = parsed.get('pos_mode', ['anchor'])[0]
        if pos_mode not in ("anchor", "custom"): pos_mode = "anchor"
        text_pos_x = safe_int(parsed.get('text_pos_x', ['960'])[0], 960, lo=0, hi=1920)
        text_pos_y = safe_int(parsed.get('text_pos_y', ['1000'])[0], 1000, lo=0, hi=1080)
        text_enabled = parsed.get('text_enabled', ['off'])[0]
        if text_enabled not in ("on", "off"): text_enabled = "off"

        # FIX BUG (nguyên nhân chữ VJ không hiển thị): \fad(300,300) cần mốc thời gian
        # bắt đầu/kết thúc thật của 1 dòng phụ đề cố định — nhưng OSD của mpv.set_osd_ass
        # bị vẽ lại như "dòng mới" mỗi khung hình (60 lần/giây), không có mốc thời gian đó,
        # nên libass tính fade sai và luôn cho ra alpha=trong suốt hoàn toàn = MẤT CHỮ VĨNH VIỄN.
        # Không "nướng" \fad vào ASS tĩnh nữa — fade-in giờ được marquee.lua tự tính theo
        # thời gian thực (\alpha) mỗi khi text/hiệu ứng thay đổi, an toàn với cách vẽ lại liên tục.
        ass_str = build_ass_string(f, c, s, b, text_raw)

        mapping_mode = parsed.get('mode', ['full'])[0]
        if mapping_mode not in ("full", "crop", "portrait_crop"): mapping_mode = "full"
        map_w, map_h, map_x, map_y = normalize_mapping_geometry(
            parsed.get('w', ['1920'])[0],
            parsed.get('h', ['1080'])[0],
            parsed.get('x', ['0'])[0],
            parsed.get('y', ['0'])[0],
        )

        data = {
            "mode": mapping_mode,
            "w": map_w,
            "h": map_h,
            "x": map_x,
            "y": map_y,
            "scale_mode": safe_int(parsed.get('scale_mode', ['0'])[0], 0, lo=0, hi=2),
            "portrait_rw": safe_ratio_part(parsed.get('portrait_rw', ['9'])[0], 9),
            "portrait_rh": safe_ratio_part(parsed.get('portrait_rh', ['16'])[0], 16),
            "effect": effect,
            "speed": speed,
            "text_raw": text_raw,
            "font": f,
            "color": c,
            "text_color_mode": text_color_mode,
            "color_cycle_seconds": color_cycle_seconds,
            "size": s,
            "border": b,
            "border_size": border_size,
            "border_color": border_color,
            "letter_spacing": letter_spacing,
            "pos_v": pos_v,
            "pos_h": pos_h,
            "pos_margin": pos_margin,
            "fade": fade,
            "fade_duration": fade_duration,
            "text_x1": text_x1, "text_y1": text_y1, "text_x2": text_x2, "text_y2": text_y2,
            "pos_mode": pos_mode, "text_pos_x": text_pos_x, "text_pos_y": text_pos_y,
            "text_enabled": text_enabled,
            "text_scale_x": text_scale_x, "text_scale_y": text_scale_y,
            "text_auto_fit": "off" if parsed.get('text_auto_fit', ['on'])[0] == "off" else "on",
            "ass": ass_str,
            # --- chữ VJ nâng cao (v2.1) ---
            "chase_width": safe_int(parsed.get('chase_width', ['2'])[0], 2, lo=1, hi=8),
            "show_mode": "manual" if parsed.get('show_mode', ['always'])[0] == "manual" else "always",
            "layout": parsed.get('layout', ['single'])[0] if parsed.get('layout', ['single'])[0] in ("title_name", "wedding") else "single",
            "wedding_lines": sanitize_wedding_lines(parsed['wedding_lines'][0][:20000]) if 'wedding_lines' in parsed else None,
            "title_text": parsed.get('title_text', [''])[0][:80],
            "title_rows": parsed['title_rows'][0][:8000] if 'title_rows' in parsed else None,
            "list_auto": None if 'list_auto' not in parsed else ("on" if parsed['list_auto'][0] == "on" else "off"),
            "list_auto_sec": None if 'list_auto_sec' not in parsed else snap_auto_sec(parsed['list_auto_sec'][0]),
            "list_enabled": "on" if parsed.get('list_enabled', ['off'])[0] == "on" else "off",
            "text_list": "\n".join(parse_text_list(parsed.get('text_list', [''])[0][:8000])),
        }
        # Giữ các field chỉ đổi từ màn cảm ứng (đang VÀO/RA, đang ở tên thứ mấy) — form web không
        # gửi chúng, nếu không giữ lại thì mỗi lần Lưu trên web sẽ reset giữa chừng show.
        try:
            old_cfg = load_config()
        except Exception:
            old_cfg = {}
        data["text_live"] = "out" if old_cfg.get("text_live") == "out" else "in"
        if data["wedding_lines"] is None:  # form không gửi các dòng phông cưới thì giữ bản đang lưu
            data["wedding_lines"] = sanitize_wedding_lines(old_cfg.get("wedding_lines"))
        if isinstance(old_cfg.get("touch_cal"), dict):
            data["touch_cal"] = old_cfg["touch_cal"]  # căn cảm ứng chỉ đặt từ màn cảm ứng
        if "hmi_lock_sec" in old_cfg:
            data["hmi_lock_sec"] = snap_lock_sec(old_cfg["hmi_lock_sec"])  # màn khoá chỉ đặt từ màn cảm ứng
        # Các ô cũ của bố cục Tiêu đề + tên (dòng phụ, % cỡ, màu) không còn trên form: giữ nguyên bản
        # đang lưu, chúng chỉ còn dùng làm mặc định cho 2 hàng khi chưa chỉnh lần nào.
        for k in ("sub_text", "title_size_pct", "title_color"):
            if k in parsed: data[k] = parsed[k][0][:80]
            elif k in old_cfg: data[k] = old_cfg[k]
        data["title_rows"] = sanitize_title_rows(data["title_rows"] if data["title_rows"] is not None
                                                 else old_cfg.get("title_rows"), data)
        if data["list_auto"] is None: data["list_auto"] = "on" if old_cfg.get("list_auto") == "on" else "off"
        if data["list_auto_sec"] is None:
            data["list_auto_sec"] = snap_auto_sec(old_cfg.get("list_auto_sec", 5))
        n_items = len(parse_text_list(data["text_list"]))
        data["list_index"] = safe_int(old_cfg.get("list_index", 0), 0, lo=0, hi=max(0, n_items - 1))
        compose_text_fields(data)

        # Lưu vào hệ thống — ghi atomic để marquee.lua (đang poll file mỗi giây)
        # không bao giờ đọc trúng file JSON dở dang.
        try:
            atomic_write_json(JSON_FILE, data)
        except Exception as e:
            logging.exception(f"Loi ghi JSON: {e}")
            self.send_response(303)
            self.send_header('Location', f'/?config_save=error#tab{return_tab}')
            self.end_headers()
            return

        # Lưu bản master dự phòng vĩnh viễn vào USB; local config vẫn là bản chính.
        save_status = "ok"
        try:
            usb_path = find_usb_path()
            if usb_path:
                usb_cfg = os.path.join(usb_path, "haituevent_config.json")
                atomic_write_json(usb_cfg, data)
            else:
                save_status = "usb_warning"
        except Exception:
            logging.exception("Loi sao luu cau hinh ra USB")
            save_status = "usb_warning"

        self.send_response(303)
        self.send_header('Location', f'/?config_save={save_status}#tab{return_tab}')
        self.end_headers()

    def handle_font_upload(self):
        # Giới hạn 20MB / lần upload để tránh 1 file khổng lồ làm treo hoặc đầy USB.
        content_length = safe_int(self.headers.get('Content-Length'), 0, lo=0, hi=20_000_000)
        body = self.rfile.read(content_length)
        content_type = self.headers.get('Content-Type', '')
        filename, file_bytes = parse_multipart_file(content_type, body, 'font_file')

        usb_path = find_usb_path()  # dùng bản nhẹ (không force remount) — USB đã được biết từ trước
        if not usb_path:
            status = "loi_khong_co_usb"
        elif not filename or not file_bytes:
            status = "loi_chua_chon_file"
        elif not filename.lower().endswith((".ttf", ".otf")):
            status = "loi_sai_dinh_dang"
        else:
            safe_name = os.path.basename(filename)  # chặn path traversal (../../...)
            fonts_dir = os.path.join(usb_path, "Fonts")
            try:
                os.makedirs(fonts_dir, exist_ok=True)
                dest = os.path.join(fonts_dir, safe_name)
                with open(dest, "wb") as fh:
                    fh.write(file_bytes)
                # Cài luôn vào mpv ngay lập tức, không cần đợi bấm nút "USB" hay reboot.
                try:
                    mpv_fonts_dir = os.path.join(os.path.expanduser("~"), ".config", "mpv", "fonts")
                    os.makedirs(mpv_fonts_dir, exist_ok=True)
                    shutil.copy2(dest, os.path.join(mpv_fonts_dir, safe_name))
                except OSError as e:
                    logging.error(f"Upload font: ghi USB OK nhung cai vao mpv that bai (co the do he thong dang khoa/read-only): {e}")
                status = "ok"
            except OSError as e:
                logging.error(f"Loi ghi font vao USB: {e}")
                status = "loi_ghi_usb"

        self.send_response(303)
        self.send_header('Location', f'/?font_upload={status}')
        self.end_headers()

    def handle_list_files(self):
        try:
            data = list_files_with_info()
            body = json.dumps(data).encode("utf-8")
            self.send_response(200)
            self.send_header('Content-type', 'application/json; charset=utf-8')
            self.send_header('Content-Length', str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        except Exception as e:
            logging.error(f"Loi liet ke file video: {e}")
            self.send_response(500)
            self.end_headers()

    def handle_performance(self):
        body = json.dumps({
            "fps": get_mpv_fps(),
            "cpu_percent": get_system_cpu_percent(),
        }).encode("utf-8")
        self.send_response(200)
        self.send_header('Content-type', 'application/json; charset=utf-8')
        self.send_header('Cache-Control', 'no-store')
        self.send_header('Content-Length', str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def handle_upload_video(self):
        try:
            self._handle_upload_video_impl()
        except Exception as e:
            # AN TOÀN TUYỆT ĐỐI: dù có lỗi bất ngờ nào không lường trước được xảy ra ở bất kỳ
            # đâu trong toàn bộ quá trình xử lý, vẫn PHẢI trả lời HTTP hợp lệ — nếu không,
            # kết nối bị bỏ dở giữa chừng sẽ khiến trình duyệt báo ERR_CONNECTION_RESET thay
            # vì hiện thông báo lỗi rõ ràng.
            logging.error(f"Loi upload video (khong luong truoc): {e}")
            try:
                self._respond_upload_status("loi_upload")
            except Exception:
                pass

    def _respond_upload_status(self, status):
        """Trả kết quả upload — nếu request đến từ JS (XMLHttpRequest, dùng để hiện % tiến
        trình) thì trả JSON để JS đọc và cập nhật thanh tiến trình tại chỗ, không cần tải
        lại cả trang; nếu không (form gửi kiểu cũ, ví dụ khi JS bị tắt) thì vẫn redirect
        như trước — giữ đường lùi hoạt động được trong mọi trường hợp."""
        is_ajax = self.headers.get('X-Requested-With', '') == 'XMLHttpRequest'
        if is_ajax:
            body = json.dumps({"status": status}).encode('utf-8')
            self.send_response(200)
            self.send_header('Content-type', 'application/json; charset=utf-8')
            self.send_header('Content-Length', str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        else:
            self.send_response(303)
            self.send_header('Location', f'/?video_upload={status}#tab4')
            self.end_headers()

    def _handle_upload_video_impl(self):
        content_type = self.headers.get('Content-Type', '')
        # FIX BUG (ERR_CONNECTION_RESET khi upload file lớn): 1 số trình duyệt gửi form-data
        # file lớn bằng Transfer-Encoding: chunked thay vì tính Content-Length trước. Python
        # http.server KHÔNG tự giải mã chunked cho request đến — nếu chỉ đọc theo
        # Content-Length (khi đó = 0/thiếu), server dừng đọc ngay giữa lúc trình duyệt còn
        # đang gửi dữ liệu -> trình duyệt tự RESET kết nối. Phát hiện và dùng ChunkedBodyReader
        # riêng cho trường hợp này.
        is_chunked = 'chunked' in self.headers.get('Transfer-Encoding', '').lower()
        if is_chunked:
            reader = ChunkedBodyReader(self.rfile)
            # Không biết trước tổng độ dài -> dùng ngưỡng lớn làm "trần", vòng lặp đọc sẽ tự
            # dừng khi ChunkedBodyReader báo hết dữ liệu thật (trả về b"").
            content_length = 2_000_000_001
        else:
            reader = self.rfile
            # Giới hạn 2GB/lần — đủ rộng cho video sự kiện, đồng thời chặn 1 request bất thường
            # làm tràn ổ đĩa. Vì stream trực tiếp ra đĩa (không qua RAM) nên giới hạn này an toàn
            # để đặt cao mà không lo tốn bộ nhớ.
            content_length = safe_int(self.headers.get('Content-Length'), 0, lo=0, hi=2_000_000_000)

        boundary = None
        for part in content_type.split(";"):
            part = part.strip()
            if part.startswith("boundary="):
                boundary = part[len("boundary="):].strip('"')

        usb_path = find_usb_path()  # bản nhẹ, không force remount — USB đã biết từ trước

        if not usb_path or not boundary:
            if not is_chunked:
                self._drain_body(content_length)
            status = "loi_khong_co_usb" if not usb_path else "loi_upload"
            self._respond_upload_status(status)
            return

        resolved_dest = {}

        def dest_path_fn(filename, captured):
            cat = captured.get("category", "")
            if cat not in CATEGORIES:
                resolved_dest["error"] = "loi_sai_danh_muc"
                return None
            if not is_supported_media_filename(filename):
                resolved_dest["error"] = "loi_sai_dinh_dang"
                return None
            safe_name = os.path.basename(filename)  # chặn path traversal (../../...)
            cat_dir = os.path.join(usb_path, cat)
            os.makedirs(cat_dir, exist_ok=True)
            # Ghi ra file .part trước, đổi tên (rename) sau khi ghi xong hoàn toàn — tránh
            # trình phát quét thấy file video/ảnh khi đang upload dở.
            final_path = os.path.join(cat_dir, safe_name)
            tmp_path = final_path + ".part"
            resolved_dest["final_path"] = final_path
            resolved_dest["cat"] = cat
            return tmp_path

        try:
            filename, bytes_written, error, captured, total_read = stream_multipart_upload(
                reader, content_length, boundary, dest_path_fn,
                field_name="video_file", capture_fields={"category"}, max_bytes=2_000_000_000
            )
        except Exception as e:
            logging.error(f"Loi upload video/anh (exception): {e}")
            filename, error, total_read = None, str(e), 0

        # Nếu dùng Content-Length cố định (không chunked) và hàm trên dừng đọc sớm hơn dự kiến
        # (ví dụ phát hiện lỗi category ngay sau headers, trước khi đọc hết file), phải xả hết
        # phần dữ liệu còn sót lại trước khi trả lời — nếu không, trình duyệt vẫn còn đang gửi
        # dở dữ liệu trong khi server đã đóng kết nối, cũng gây ERR_CONNECTION_RESET.
        # Với chunked thì stream_multipart_upload đã tự đọc tới khi ChunkedBodyReader báo hết,
        # không cần xả thêm.
        if not is_chunked and total_read < content_length:
            try:
                self._drain_body(content_length - total_read)
            except Exception:
                pass

        if resolved_dest.get("error"):
            status = resolved_dest["error"]
            tmp_path = None
        elif error or not filename:
            logging.error(f"Loi upload video: {error}")
            status = "loi_chua_chon_file" if not filename else "loi_qua_lon" if "lon" in (error or "").lower() else "loi_upload"
            tmp_path = None
        else:
            final_path = resolved_dest.get("final_path")
            tmp_path = final_path + ".part" if final_path else None
            status = "ok"

        # Dọn file tạm nếu có lỗi giữa chừng, hoặc đổi tên thành file thật nếu thành công.
        if tmp_path and os.path.exists(tmp_path):
            if status == "ok":
                try:
                    os.replace(tmp_path, resolved_dest["final_path"])
                except OSError as e:
                    logging.error(f"Loi doi ten file video sau upload: {e}")
                    status = "loi_upload"
            else:
                try: os.remove(tmp_path)
                except OSError: pass

        self._respond_upload_status(status)


    def handle_delete_video(self):
        content_length = safe_int(self.headers.get('Content-Length'), 0, lo=0, hi=10_000)
        raw_body = self.rfile.read(content_length).decode('utf-8', errors='replace')
        parsed = urllib.parse.parse_qs(raw_body)
        category = parsed.get('category', [''])[0]
        filename = parsed.get('filename', [''])[0]

        result = {"ok": False, "error": ""}
        if category not in CATEGORIES:
            result["error"] = "Danh muc khong hop le"
        elif not filename:
            result["error"] = "Thieu ten file"
        else:
            usb_path = find_usb_path()
            if not usb_path:
                result["error"] = "Khong tim thay USB"
            else:
                safe_name = os.path.basename(filename)  # chặn path traversal
                target = os.path.join(usb_path, category, safe_name)
                # Đảm bảo target thực sự nằm trong đúng thư mục danh mục, không bị lừa ra ngoài.
                cat_dir_real = os.path.realpath(os.path.join(usb_path, category))
                target_real = os.path.realpath(target)
                if not target_real.startswith(cat_dir_real + os.sep):
                    result["error"] = "Duong dan khong hop le"
                elif not os.path.exists(target):
                    result["error"] = "File khong ton tai"
                else:
                    try:
                        os.remove(target)
                        result["ok"] = True
                    except OSError as e:
                        logging.error(f"Loi xoa video: {e}")
                        result["error"] = "Xoa file that bai"

        body = json.dumps(result).encode("utf-8")
        self.send_response(200)
        self.send_header('Content-type', 'application/json; charset=utf-8')
        self.send_header('Content-Length', str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _drain_body(self, content_length):
        """Đọc và bỏ toàn bộ phần body còn lại của request khi quyết định không xử lý nó
        (ví dụ thiếu USB) — bắt buộc phải đọc hết, không thì kết nối HTTP bị treo/lỗi
        cho lần request tiếp theo trên cùng kết nối."""
        remaining = content_length
        while remaining > 0:
            chunk = self.rfile.read(min(65536, remaining))
            if not chunk:
                break
            remaining -= len(chunk)

    def handle_restart_player(self):
        # Khởi động lại CHỈ tiến trình app/mpv qua systemd, KHÔNG reboot cả máy —
        # nhanh hơn nhiều so với nút Reboot ở màn hình cảm ứng, dùng khi cần nạp lại
        # code/script mới (mpv chỉ đọc marquee.lua 1 lần lúc khởi động tiến trình).
        try:
            cmd = ["systemctl", "restart", PLAYER_SERVICE_NAME]
            if os.geteuid() != 0:
                cmd = ["sudo"] + cmd
            subprocess.Popen(cmd)
            status = "ok"
        except Exception as e:
            logging.error(f"Loi khoi dong lai trinh phat: {e}")
            status = "loi"

        self.send_response(303)
        self.send_header('Location', f'/?player_restart={status}#tab3')
        self.end_headers()

    def handle_enable_wifi_ap(self):
        ok, msg = activate_wifi_ap()
        if not ok:
            logging.error(f"Loi bat tram phat Wi-Fi: {msg}")
        self.send_response(303)
        self.send_header('Location', f'/?wifi_ap={"ok" if ok else "loi"}#tab3')
        self.end_headers()

    def handle_adjust_volume(self):
        content_length = safe_int(self.headers.get('Content-Length'), 0, lo=0, hi=1000)
        raw_body = self.rfile.read(content_length).decode('utf-8', errors='replace')
        parsed = urllib.parse.parse_qs(raw_body)
        delta = safe_int(parsed.get('delta', ['0'])[0], 0, lo=-100, hi=100)
        current = get_volume()
        if current is None:
            current = 100  # không lấy được (mpv chưa chạy?) -> giả định mức mặc định để vẫn set được
        set_volume(current + delta)
        self.send_response(303)
        self.send_header('Location', '/#tab3')
        self.end_headers()

    def send_json(self, code, obj):
        body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header('Content-type', 'application/json; charset=utf-8')
        self.send_header('Cache-Control', 'no-store')
        self.send_header('Content-Length', str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def handle_remote_state(self):
        state = dict(REMOTE_STATE_BOX[0])
        known = urllib.parse.parse_qs(urllib.parse.urlsplit(self.path).query).get('k', [''])[0]
        if known and known == state.get("files_key"):
            state.pop("files", None)  # danh sách bài không đổi -> khỏi gửi lại
        self.send_json(200, state)

    def handle_remote_command(self):
        length = safe_int(self.headers.get('Content-Length'), 0, lo=0, hi=4096)
        try:
            req = json.loads(self.rfile.read(length).decode('utf-8', errors='replace') or "{}")
        except ValueError:
            req = {}
        cmd = req.get("cmd") if isinstance(req, dict) else None
        arg = req.get("arg") if isinstance(req, dict) else None
        if cmd not in REMOTE_COMMANDS or not (arg is None or isinstance(arg, (str, int, float))):
            self.send_json(400, {"ok": False, "error": "lenh khong hop le"})
            return
        if isinstance(arg, str):
            arg = arg[:40]
        try:
            REMOTE_CMDS.put_nowait((cmd, arg))
        except queue.Full:
            self.send_json(503, {"ok": False, "error": "may dang ban"})
            return
        self.send_json(200, {"ok": True})

    def handle_reset_text_settings(self):
        # Reset nhanh toàn bộ phần chữ VJ về mặc định gốc — dùng khi lỡ chỉnh rối tay và
        # muốn quay lại trạng thái "chắc chắn hoạt động" thay vì dò từng field. KHÔNG đụng
        # tới mode/w/h/x/y/scale_mode (cấu hình Mapping video đã căn cho từng màn LED).
        try:
            cfg = load_config()
            cfg.update(DEFAULT_TEXT_FIELDS)
            compose_text_fields(cfg)
            atomic_write_json(JSON_FILE, cfg)
            usb_path = find_usb_path()
            if usb_path:
                atomic_write_json(os.path.join(usb_path, "haituevent_config.json"), cfg)
            status = "ok"
        except Exception as e:
            logging.error(f"Loi reset cai dat chu: {e}")
            status = "loi"
        self.send_response(303)
        self.send_header('Location', f'/?text_reset={status}#tab2')
        self.end_headers()

# ---------------------------------------------------------------------------------------------
# ĐIỀU KHIỂN TỪ WEB (tab "Điều khiển"): trang web chỉ đọc ảnh chụp trạng thái và xếp lệnh vào
# hàng đợi; mọi lệnh thật sự chạy trên luồng giao diện Tk (HMIApp.remote_pump) nên web và màn
# cảm ứng không bao giờ đụng nhau cùng lúc.
REMOTE_CMDS = queue.Queue(maxsize=50)
REMOTE_STATE_BOX = [{"ready": False}]
REMOTE_COMMANDS = {"category", "prev", "next", "pause", "stop", "play", "seek", "loop", "scale", "mode",
                   "volume", "usb", "text_onoff", "text_mode", "text_in", "text_out", "text_prev",
                   "text_next", "text_ef-", "text_ef+", "text_bd-", "text_bd+", "text_bs-", "text_bs+",
                   "text_sp-", "text_sp+", "text_auto", "text_ef_tgt", "text_bd_tgt"}

def start_web_server():
    # Nhiều luồng: trang điều khiển hỏi trạng thái mỗi giây vẫn chạy khi đang tải video lên.
    ThreadingHTTPServer.allow_reuse_address = True
    ThreadingHTTPServer.daemon_threads = True
    server = ThreadingHTTPServer(('0.0.0.0', 8080), WebHandler)
    server.serve_forever()

# ---------------------------------------------------------------------------------------------
# GIAO DIỆN CẢM ỨNG 480x320 (HMI) — bố cục v2.2
#   Thanh trên: trạng thái (xanh = đang phát, vàng = tạm dừng, xám = dừng, đỏ = lỗi) + nút ⚙
#   4 mục phát: mục đang phát tô đầy màu, mục khác chỉ chữ màu
#   Thẻ đang phát: tên bài + thời gian + thanh tua
#   ◀◀ | PAUSE/PLAY | STOP | ▶▶
#   Dưới trái: danh sách bài (nút ▲▼ cuộn trang). Dưới phải: 6 ô chức năng 2 dòng
#   (MÀN LED, CỠ HÌNH, CHỮ VJ, LẶP, USB, QR WEB) — dòng nhỏ là tên, dòng to là trạng thái.
# ---------------------------------------------------------------------------------------------
HMI_FONT = "DejaVu Sans"
HMI_BG = "#0a0f1c"        # nền
HMI_PANEL = "#111a2c"     # thanh tiêu đề / khung
HMI_CARD = "#1a2540"      # nút / ô thường
HMI_LINE = "#2a3a5c"      # viền, rãnh thanh tua
HMI_TEXT = "#e8eef8"
HMI_MUTED = "#8ea3c4"
HMI_DIM = "#56688a"       # chữ nút đang khoá
HMI_ACCENT = "#22d3ee"    # xanh ngọc nhấn
HMI_GREEN = "#16a34a"
HMI_AMBER = "#f59e0b"
HMI_RED = "#dc2626"
HMI_BLUE = "#2563eb"
HMI_VIOLET = "#7c3aed"

def shade(color, f=0.75):
    """Màu tối hơn cho lúc đang chạm (activebackground)."""
    try:
        r, g, b = (int(color[i:i + 2], 16) for i in (1, 3, 5))
        return "#%02x%02x%02x" % (int(r * f), int(g * f), int(b * f))
    except (TypeError, ValueError):
        return color

# (tên nút, màu của mục, thư mục)
HMI_CATEGORIES = [
    ("DJ", "#ef4444", "DJ"),
    ("BOLERO", "#0ea5e9", "Bolero"),
    ("ẢNH CƯỚI", "#ec4899", "AnhCuoi"),
    ("HIỆU ỨNG", "#8b5cf6", "HieuUng"),
]

# Chế độ hiển thị (field "mode" trong led_mapping.json) — dùng chung với trang web.
# (mã, nhãn nút 2 dòng, giải thích hiện dưới hàng nút)
HMI_VIDEO_MODES = [
    ("full", "TRÀN VIỀN\n16:9", "Phát nguyên khung 1920×1080"),
    ("crop", "PIP\nVÙNG WEB", "Dùng vùng W/H/X/Y đã chỉnh trên trang web"),
    ("portrait_crop", "THEO TỈ LỆ\nMÀN LED", "Cắt giữa đúng tỉ lệ màn LED, vẫn ra 1920×1080"),
]
PORTRAIT_PRESETS = [(2, 3), (3, 4), (9, 16), (1, 2)]

WEB_PORT = 8080
AP_FALLBACK_IP = "10.42.0.1"  # IP mặc định của NetworkManager ở chế độ trạm phát (shared)

def wifi_qr_payload(ssid, password):
    """Chuỗi QR chuẩn để điện thoại (camera iPhone/Android) quét là vào Wi-Fi luôn."""
    esc = lambda t: re.sub(r'([\\;,:"])', r'\\\1', t)
    return f"WIFI:T:WPA;S:{esc(ssid)};P:{esc(password)};;"

def web_url_for_ip(ip):
    return f"http://{ip}:{WEB_PORT}"

def draw_qr(canvas, text, size):
    """Vẽ mã QR lên Canvas (nền trắng, viền trắng 2 ô để camera dễ bắt)."""
    qr = QrCode.encode_text(text, QrCode.Ecc.MEDIUM)
    n = qr.get_size()
    border = 2
    cell = max(1, size // (n + 2 * border))
    total = cell * (n + 2 * border)
    canvas.config(width=total, height=total, bg="white", highlightthickness=0)
    for y in range(n):
        x = 0
        while x < n:
            if qr.get_module(x, y):
                x0 = x
                while x < n and qr.get_module(x, y):
                    x += 1  # gộp các ô đen liền nhau thành 1 hình chữ nhật -> vẽ nhanh trên Pi
                canvas.create_rectangle((x0 + border) * cell, (y + border) * cell,
                                        (x + border) * cell, (y + border + 1) * cell,
                                        fill="black", outline="")
            else:
                x += 1

def fmt_ratio_part(v):
    v = round(float(v), 1)
    return str(int(v)) if v == int(v) else str(v).replace(".", ",")  # 2,5 kiểu Việt


class HmiTile(tk.Frame):
    """Ô chức năng 2 dòng: dòng nhỏ = tên, dòng to = trạng thái; vạch màu bên trái báo trạng thái.
    Chạm cả ô (khung hoặc chữ) đều nhận. Có đổi màu lúc đang chạm cho cảm giác bấm."""
    def __init__(self, parent, caption, command):
        super().__init__(parent, bg=HMI_CARD, cursor="none")
        self.command = command
        self.stripe = tk.Frame(self, bg=HMI_LINE, width=5)
        self.stripe.pack(side=tk.LEFT, fill=tk.Y)
        body = tk.Frame(self, bg=HMI_CARD)
        body.pack(side=tk.LEFT, expand=True, fill=tk.BOTH, padx=(6, 2))
        self.lbl_cap = tk.Label(body, text=caption, font=(HMI_FONT, 7, "bold"), bg=HMI_CARD, fg=HMI_MUTED, anchor="w")
        self.lbl_cap.pack(fill=tk.X, pady=(3, 0))
        self.lbl_val = tk.Label(body, text="", font=(HMI_FONT, 10, "bold"), bg=HMI_CARD, fg=HMI_TEXT, anchor="w")
        self.lbl_val.pack(fill=tk.X)
        self._parts = (self, body, self.lbl_cap, self.lbl_val)
        for w in self._parts:
            w.bind("<ButtonPress-1>", self._press)
            w.bind("<ButtonRelease-1>", self._release)

    def _paint_bg(self, bg):
        for w in self._parts:
            w.config(bg=bg)

    def _press(self, _e):
        self._paint_bg(HMI_LINE)

    def _release(self, _e):
        self._paint_bg(HMI_CARD)
        if self.command:
            self.command()

    def set(self, value, color):
        self.lbl_val.config(text=value, fg=color)
        self.stripe.config(bg=color)

    def cget_value(self):
        return self.lbl_val.cget("text")


class HMIApp:
    def __init__(self, root):
        self.root = root
        self.root.title("Trình phát video HaiTuEvent.com")
        self.root.geometry("480x320")
        self.root.configure(bg=HMI_BG)
        self.root.attributes('-fullscreen', True)
        self.root.config(cursor="none")

        self.player = MPVBackend()
        self.current_usb_path = None
        self.current_folder = None
        self.current_videos_list = []

        self.is_paused = False
        self.is_single_loop = False
        self.is_seeking = False
        self._tick = 0
        self._save_jobs = {}
        self._pos = self._dur = None
        self._volume = None

        cfg = load_config()
        # FIX (giữ từ bản trước): scale_mode đọc lại từ led_mapping.json để không reset khi bật máy.
        self.scale_mode = clamp(safe_int(cfg.get('scale_mode', 0), 0), 0, 2)
        self.video_mode = cfg.get('mode', 'full') if cfg.get('mode') in ("full", "crop", "portrait_crop") else "full"
        self.portrait_rw = safe_ratio_part(cfg.get('portrait_rw', 9), 9)
        self.portrait_rh = safe_ratio_part(cfg.get('portrait_rh', 16), 16)
        self.text_enabled = cfg.get('text_enabled', 'off') == 'on'
        self.text_auto_fit = cfg.get('text_auto_fit', 'on') != 'off'
        self.load_text_state(cfg)

        threading.Thread(target=start_web_server, daemon=True).start()
        self.setup_ui()
        self.refresh_toggle_buttons()
        self.root.after(500, self.update_info_loop)
        self.root.after(1000, self.auto_start)
        self.root.after(300, self.remote_pump)
        self._la_idx, self._la_t = -1, time.monotonic()
        self.root.after(1000, self.list_auto_loop)
        self.lock_sec = snap_lock_sec(cfg.get("hmi_lock_sec", HMI_LOCK_DEFAULT))
        self._last_touch = time.monotonic()
        self._lock_win = None
        self.root.bind_all("<ButtonPress>", self._touch_activity, add="+")
        self.root.after(1000, self.lock_loop)

    # ------------------------------------------------------------------ dựng giao diện
    def _btn(self, parent, text, bg, command, fg=HMI_TEXT, size=11, **kw):
        # activebackground = bg: trên màn cảm ứng con trỏ nằm lại chỗ vừa chạm, nếu để màu "hover"
        # khác thì nút vừa bấm cứ tối mãi -> nhìn như đang kẹt.
        return tk.Button(parent, text=text, bg=bg, fg=fg, activebackground=bg, activeforeground=fg,
                         disabledforeground=HMI_DIM, font=(HMI_FONT, size, "bold"), bd=0,
                         highlightthickness=0, relief=tk.FLAT, command=command, **kw)

    def _set_btn(self, b, text=None, bg=None, fg=None):
        """Đổi chữ / màu nút (màu lúc chạm đi theo)."""
        kw = {}
        if text is not None: kw["text"] = text
        if bg is not None: kw.update(bg=bg, activebackground=bg)
        if fg is not None: kw.update(fg=fg, activeforeground=fg)
        b.config(**kw)

    def _popup(self):
        pop = tk.Toplevel(self.root)
        pop.geometry("480x320+0+0")
        pop.configure(bg=HMI_BG)
        pop.config(cursor="none")
        pop.transient(self.root)
        try: pop.grab_set()
        except tk.TclError: pass  # có thể đang có cửa sổ khác giữ grab
        return pop

    def _header(self, pop, title, close_text="XONG ✓", close_bg=HMI_GREEN, on_close=None):
        """Thanh tiêu đề chung cho mọi màn phụ: vạch nhấn + tên màn + nút đóng to bên phải."""
        head = tk.Frame(pop, bg=HMI_PANEL, height=40)
        head.pack(fill=tk.X)
        head.pack_propagate(False)
        tk.Frame(head, bg=HMI_ACCENT, width=5).pack(side=tk.LEFT, fill=tk.Y)
        tk.Label(head, text=title, font=(HMI_FONT, 12, "bold"), bg=HMI_PANEL, fg=HMI_TEXT).pack(side=tk.LEFT, padx=10)
        self._btn(head, close_text, close_bg, on_close or pop.destroy, size=11, padx=16).pack(side=tk.RIGHT, fill=tk.Y)
        return head

    def _row(self, parent, h, padx=6, pady=3, bg=HMI_BG):
        f = tk.Frame(parent, bg=bg, height=h)
        f.pack(fill=tk.X, padx=padx, pady=pady)
        f.pack_propagate(False)
        return f

    def setup_ui(self):
        # Thanh trên: trạng thái + cài đặt
        frame_top = tk.Frame(self.root, bg=HMI_PANEL, height=32)
        frame_top.pack(fill=tk.X, side=tk.TOP)
        frame_top.pack_propagate(False)
        tk.Frame(frame_top, bg=HMI_ACCENT, width=5).pack(side=tk.LEFT, fill=tk.Y)
        self.lbl_status = tk.Label(frame_top, text="SẴN SÀNG", font=(HMI_FONT, 11, "bold"),
                                   bg=HMI_PANEL, fg="#22c55e", anchor="w")
        self.lbl_status.pack(side=tk.LEFT, fill=tk.BOTH, expand=True, padx=8)
        self._btn(frame_top, "⚙ CÀI ĐẶT", HMI_CARD, self.open_settings, size=10, padx=12).pack(side=tk.RIGHT, fill=tk.Y)

        # 4 mục phát
        frame_cat = self._row(self.root, 40, padx=4, pady=(4, 2))
        self.cat_buttons = {}
        for text, color, cat in HMI_CATEGORIES:
            b = self._btn(frame_cat, text, HMI_CARD, lambda c=cat: self.play_category(c), fg=color, size=11)
            b.pack(side=tk.LEFT, expand=True, fill=tk.BOTH, padx=2)
            self.cat_buttons[cat] = (b, color)

        # Thẻ đang phát: tên + thời gian + thanh tua
        frame_info = tk.Frame(self.root, bg=HMI_PANEL)
        frame_info.pack(fill=tk.X, padx=6, pady=2)
        frame_labels = tk.Frame(frame_info, bg=HMI_PANEL)
        frame_labels.pack(fill=tk.X, padx=8, pady=(3, 0))
        self.lbl_now_playing = tk.Label(frame_labels, text="Chưa chọn bài", font=(HMI_FONT, 10, "bold"),
                                        bg=HMI_PANEL, fg="#fcd34d", anchor="w")
        self.lbl_now_playing.pack(side=tk.LEFT, expand=True, fill=tk.X)
        self.lbl_time = tk.Label(frame_labels, text="00:00 / 00:00", font=(HMI_FONT, 11, "bold"),
                                 bg=HMI_PANEL, fg=HMI_ACCENT)
        self.lbl_time.pack(side=tk.RIGHT)
        self.progress_var = tk.DoubleVar()
        self.scale_progress = tk.Scale(frame_info, variable=self.progress_var, orient=tk.HORIZONTAL, showvalue=0,
                                       bg=HMI_ACCENT, troughcolor=HMI_LINE, activebackground="#67e8f9",
                                       highlightthickness=0, bd=0, sliderlength=30, width=16, from_=0, to=1,
                                       sliderrelief=tk.FLAT)
        self.scale_progress.pack(fill=tk.X, padx=8, pady=(2, 6))
        self.scale_progress.bind("<Button-1>", lambda e: setattr(self, 'is_seeking', True))
        self.scale_progress.bind("<ButtonRelease-1>", self.on_scale_release)

        # Điều khiển phát
        frame_ctrl = self._row(self.root, 46, padx=4, pady=2)
        self._btn(frame_ctrl, "◀◀", HMI_CARD, self.prev_track, size=15).pack(side=tk.LEFT, expand=True, fill=tk.BOTH, padx=2)
        self.btn_pause = self._btn(frame_ctrl, "❚❚ PAUSE", HMI_AMBER, self.toggle_pause, fg="#111827", size=13)
        self.btn_pause.pack(side=tk.LEFT, expand=True, fill=tk.BOTH, padx=2)
        self._btn(frame_ctrl, "■ STOP", HMI_RED, self.stop, size=13).pack(side=tk.LEFT, expand=True, fill=tk.BOTH, padx=2)
        self._btn(frame_ctrl, "▶▶", HMI_CARD, self.next_track, size=15).pack(side=tk.LEFT, expand=True, fill=tk.BOTH, padx=2)

        # Dưới: danh sách bài (trái) + 6 ô chức năng (phải)
        frame_bottom = tk.Frame(self.root, bg=HMI_BG)
        frame_bottom.pack(expand=True, fill=tk.BOTH, padx=6, pady=(2, 5))

        frame_tiles = tk.Frame(frame_bottom, bg=HMI_BG, width=196)
        frame_tiles.pack(side=tk.RIGHT, fill=tk.Y, padx=(4, 0))
        frame_tiles.pack_propagate(False)
        frame_tiles.grid_propagate(False)
        for c in range(2): frame_tiles.columnconfigure(c, weight=1, uniform="t")
        for r in range(3): frame_tiles.rowconfigure(r, weight=1, uniform="t")
        self.tile_mode = HmiTile(frame_tiles, "MÀN LED", self.open_mode_panel)
        self.tile_scale = HmiTile(frame_tiles, "CỠ HÌNH", self.toggle_scale)
        self.tile_text = HmiTile(frame_tiles, "CHỮ VJ", self.open_text_panel)
        self.tile_loop = HmiTile(frame_tiles, "LẶP", self.toggle_loop_mode)
        self.tile_usb = HmiTile(frame_tiles, "USB", self.reload_usb)
        self.tile_qr = HmiTile(frame_tiles, "ĐIỆN THOẠI", self.show_qr_panel)
        tiles = (self.tile_mode, self.tile_scale, self.tile_text, self.tile_loop, self.tile_usb, self.tile_qr)
        for i, t in enumerate(tiles):
            t.grid(row=i // 2, column=i % 2, sticky="nsew", padx=2, pady=2)
        self.tile_usb.set("NẠP LẠI", "#22c55e")
        self.tile_qr.set("QR WEB", HMI_ACCENT)

        frame_list = tk.Frame(frame_bottom, bg=HMI_PANEL)
        frame_list.pack(side=tk.LEFT, expand=True, fill=tk.BOTH)
        frame_scroll = tk.Frame(frame_list, bg=HMI_PANEL, width=38)
        frame_scroll.pack(side=tk.RIGHT, fill=tk.Y)
        frame_scroll.pack_propagate(False)
        self.listbox = tk.Listbox(frame_list, font=(HMI_FONT, 12), bg=HMI_PANEL, fg=HMI_TEXT, bd=0,
                                  highlightthickness=0, selectbackground="#0e7490", selectforeground="white",
                                  activestyle="none")
        self.listbox.pack(side=tk.LEFT, expand=True, fill=tk.BOTH, padx=(6, 0), pady=3)
        # Nút cuộn to thay thanh cuộn mảnh (khó kéo bằng ngón tay trên màn 3.5")
        self._btn(frame_scroll, "▲", HMI_CARD, lambda: self.listbox.yview_scroll(-3, "units"), size=13).pack(
            expand=True, fill=tk.BOTH, padx=2, pady=(2, 1))
        self._btn(frame_scroll, "▼", HMI_CARD, lambda: self.listbox.yview_scroll(3, "units"), size=13).pack(
            expand=True, fill=tk.BOTH, padx=2, pady=(1, 2))
        self.listbox.bind('<<ListboxSelect>>', self.on_listbox_select)

    def set_status(self, text, kind="ok"):
        color = {"ok": "#22c55e", "pause": "#facc15", "idle": "#94a3b8", "busy": "#facc15", "error": "#f87171"}.get(kind, "#e2e8f0")
        self.lbl_status.config(text=text, fg=color)

    def highlight_category(self, cat):
        for c, (b, color) in self.cat_buttons.items():
            if c == cat:
                self._set_btn(b, bg=color, fg="white")
            else:
                self._set_btn(b, bg=HMI_CARD, fg=color)

    def video_mode_label(self):
        if self.video_mode == "portrait_crop":
            return f"{fmt_ratio_part(self.portrait_rw)} : {fmt_ratio_part(self.portrait_rh)}"
        if self.video_mode == "crop":
            return "PIP"
        return "TRÀN 16:9"

    def refresh_toggle_buttons(self):
        mode_color = {"portrait_crop": "#2dd4bf", "crop": "#a78bfa"}.get(self.video_mode, "#38bdf8")
        self.tile_mode.set(self.video_mode_label(), mode_color)
        _, _, size_text, size_color = SCALE_MODES[self.scale_mode]
        self.tile_scale.set(size_text.split(": ", 1)[-1], size_color)
        if not self.text_enabled:
            txt_label, txt_color = "TẮT", HMI_MUTED
        elif self.show_mode == "manual":
            txt_label, txt_color = ("ĐANG VÀO", "#4ade80") if self.text_live == "in" else ("ĐANG RA", "#fbbf24")
        else:
            txt_label, txt_color = "BẬT", "#4ade80"
        self.tile_text.set(txt_label, txt_color)
        self.tile_loop.set("1 BÀI" if self.is_single_loop else "TẤT CẢ", "#c084fc" if self.is_single_loop else "#60a5fa")

    def reload_toggles_from_config(self):
        """Đồng bộ lại nút với led_mapping.json khi cấu hình đổi từ trang web."""
        if self._save_jobs:
            return  # đang chờ lưu thay đổi từ chính màn hình này, chưa đọc đè
        cfg = load_config()
        mode = cfg.get('mode', 'full')
        self.video_mode = mode if mode in ("full", "crop", "portrait_crop") else "full"
        self.portrait_rw = safe_ratio_part(cfg.get('portrait_rw', self.portrait_rw), self.portrait_rw)
        self.portrait_rh = safe_ratio_part(cfg.get('portrait_rh', self.portrait_rh), self.portrait_rh)
        self.text_enabled = cfg.get('text_enabled', 'off') == 'on'
        self.text_auto_fit = cfg.get('text_auto_fit', 'on') != 'off'
        self.load_text_state(cfg)
        self.scale_mode = clamp(safe_int(cfg.get('scale_mode', self.scale_mode), self.scale_mode), 0, 2)
        self.refresh_toggle_buttons()

    def save_field_later(self, key, value, delay_ms=500):
        """Lưu 1 field sau khi ngừng bấm một nhịp — bấm +/− liên tục chỉ ghi file (và USB) 1 lần."""
        job = self._save_jobs.pop(key, None)
        if job is not None:
            try: self.root.after_cancel(job)
            except tk.TclError: pass

        def do_save():
            self._save_jobs.pop(key, None)
            try:
                save_config_field(key, value)
            except Exception as e:
                logging.error(f"Loi luu {key}: {e}")
        self._save_jobs[key] = self.root.after(delay_ms, do_save)

    # ------------------------------------------------------------------ nút chế độ
    def toggle_scale(self):
        self.scale_mode = (self.scale_mode + 1) % 3
        keepaspect, panscan, _, _ = SCALE_MODES[self.scale_mode]
        if self.player.process is not None:
            self.player.send_cmd(["set_property", "keepaspect", keepaspect])
            self.player.send_cmd(["set_property", "panscan", panscan])
        self.refresh_toggle_buttons()
        self.save_field_later("scale_mode", self.scale_mode, delay_ms=0)

    def toggle_text(self):
        self.text_enabled = not self.text_enabled
        self.refresh_toggle_buttons()
        self.save_field_later("text_enabled", "on" if self.text_enabled else "off", delay_ms=0)

    # ------------------------------------------------------------------ chữ VJ (bảng CHỮ)
    def load_text_state(self, cfg):
        self.show_mode = "manual" if cfg.get("show_mode") == "manual" else "always"
        self.text_live = "out" if cfg.get("text_live") == "out" else "in"
        self.text_effect = cfg.get("effect", "static") if cfg.get("effect") in TEXT_EFFECTS else "static"
        self.text_border = cfg.get("border") if cfg.get("border") in BORDER_STYLES else "thick_black"
        self.text_border_size = safe_int(cfg.get("border_size", -1), -1, lo=-1, hi=BORDER_SIZE_MAX)
        self.text_letter_spacing = safe_int(cfg.get("letter_spacing", 0), 0,
                                            lo=LETTER_SPACING_MIN, hi=LETTER_SPACING_MAX)
        self.list_enabled = cfg.get("list_enabled") == "on"
        self.list_items = parse_text_list(cfg.get("text_list", ""))
        self.list_index = safe_int(cfg.get("list_index", 0), 0, lo=0, hi=max(0, len(self.list_items) - 1))
        self.list_auto = cfg.get("list_auto") == "on"
        # Bố cục Tiêu đề + tên: ô HIỆU ỨNG chạm vào để chọn chỉnh hiệu ứng Chung / Hàng 1 / Hàng 2
        self.text_layout = cfg.get("layout") if cfg.get("layout") in ("title_name", "wedding") else "single"
        rows = sanitize_title_rows(cfg.get("title_rows"), cfg)
        self.row_effects = [r["effect"] for r in rows]
        self.row_borders = [r["border"] for r in rows]
        two = self.text_layout == "title_name"
        self.ef_target = getattr(self, "ef_target", 0) if two else 0
        self.bd_target = getattr(self, "bd_target", 0) if two else 0
        self.list_auto_sec = snap_auto_sec(cfg.get("list_auto_sec", 5))

    def write_text_fields(self, updates, recompose=False):
        try:
            save_config_fields(updates, recompose=recompose)
        except Exception as e:
            logging.error(f"Loi luu chu VJ {updates}: {e}")
            self.set_status("LỖI LƯU CÀI ĐẶT CHỮ", "error")

    def open_text_panel(self):
        pop = self._popup()
        self._header(pop, "CHỮ VJ TRÊN LED")

        r1 = self._row(pop, 44, pady=(6, 3))
        b_on = self._btn(r1, "", HMI_CARD, lambda: act("onoff"), size=12)
        b_on.pack(side=tk.LEFT, expand=True, fill=tk.BOTH, padx=2)
        b_mode = self._btn(r1, "", HMI_CARD, lambda: act("mode"), size=11)
        b_mode.pack(side=tk.LEFT, expand=True, fill=tk.BOTH, padx=2)

        r2 = self._row(pop, 54)
        b_in = self._btn(r2, "", HMI_CARD, lambda: act("in"), size=18)
        b_in.pack(side=tk.LEFT, expand=True, fill=tk.BOTH, padx=2)
        b_out = self._btn(r2, "", HMI_CARD, lambda: act("out"), size=18)
        b_out.pack(side=tk.LEFT, expand=True, fill=tk.BOTH, padx=2)

        r3 = self._row(pop, 50)
        b_prev = self._btn(r3, "◀ LÙI", HMI_BLUE, lambda: act("prev"), size=12, width=6)
        b_prev.pack(side=tk.LEFT, fill=tk.Y, padx=2)
        lbl_name = tk.Label(r3, font=(HMI_FONT, 11, "bold"), bg=HMI_PANEL, fg=HMI_TEXT, wraplength=190, justify=tk.CENTER)
        lbl_name.pack(side=tk.LEFT, expand=True, fill=tk.BOTH, padx=2)
        b_next = self._btn(r3, "TIẾP ▶", HMI_BLUE, lambda: act("next"), size=12, width=6)
        b_next.pack(side=tk.RIGHT, fill=tk.Y, padx=2)
        b_auto = self._btn(r3, "", HMI_CARD, lambda: act("auto"), size=9, width=5)  # tự chuyển tên bật/tắt
        b_auto.pack(side=tk.RIGHT, fill=tk.Y, padx=2)

        # Hiệu ứng ◀ ▶ (bên trái) + khoảng cách chữ − + (bên phải)
        r4 = self._row(pop, 46)
        self._btn(r4, "◀", HMI_CARD, lambda: act("ef-"), size=13, width=2).pack(side=tk.LEFT, fill=tk.Y, padx=2)
        ef_box = tk.Frame(r4, bg=HMI_PANEL, width=1)  # rộng cố định theo chỗ trống: tên dài không xô nút
        ef_box.pack(side=tk.LEFT, expand=True, fill=tk.BOTH, padx=2)
        ef_box.pack_propagate(False)
        lbl_ef_cap = tk.Label(ef_box, text="HIỆU ỨNG", font=(HMI_FONT, 7, "bold"), bg=HMI_PANEL, fg=HMI_MUTED)
        lbl_ef_cap.pack(pady=(3, 0))
        lbl_ef = tk.Label(ef_box, font=(HMI_FONT, 10, "bold"), bg=HMI_PANEL, fg="#fcd34d")
        lbl_ef.pack()
        for w in (ef_box, lbl_ef_cap, lbl_ef):  # chạm vào ô: chọn chỉnh Chung / Hàng 1 / Hàng 2
            w.bind("<ButtonRelease-1>", lambda _e: act("ef_tgt"))
        self._btn(r4, "▶", HMI_CARD, lambda: act("ef+"), size=13, width=2).pack(side=tk.LEFT, fill=tk.Y, padx=2)
        self._btn(r4, "−", HMI_CARD, lambda: act("sp-"), size=15, width=2).pack(side=tk.LEFT, fill=tk.Y, padx=(8, 2))
        sp_box = tk.Frame(r4, bg=HMI_PANEL, width=92)
        sp_box.pack(side=tk.LEFT, fill=tk.Y, padx=2)
        sp_box.pack_propagate(False)
        tk.Label(sp_box, text="CÁCH CHỮ", font=(HMI_FONT, 7, "bold"), bg=HMI_PANEL, fg=HMI_MUTED).pack(pady=(3, 0))
        lbl_sp = tk.Label(sp_box, font=(HMI_FONT, 9, "bold"), bg=HMI_PANEL, fg="#fcd34d")
        lbl_sp.pack()
        self._btn(r4, "+", HMI_CARD, lambda: act("sp+"), size=15, width=2).pack(side=tk.LEFT, fill=tk.Y, padx=2)

        # Viền: kiểu viền ◀ ▶ (bên trái) + cỡ viền − + (bên phải)
        r5 = self._row(pop, 46)
        self._btn(r5, "◀", HMI_CARD, lambda: act("bd-"), size=13, width=2).pack(side=tk.LEFT, fill=tk.Y, padx=2)
        bd_box = tk.Frame(r5, bg=HMI_PANEL, width=1)  # rộng cố định theo chỗ trống: tên dài không xô nút
        bd_box.pack(side=tk.LEFT, expand=True, fill=tk.BOTH, padx=2)
        bd_box.pack_propagate(False)
        lbl_bd_cap = tk.Label(bd_box, text="KIỂU VIỀN", font=(HMI_FONT, 7, "bold"), bg=HMI_PANEL, fg=HMI_MUTED)
        lbl_bd_cap.pack(pady=(3, 0))
        lbl_bd = tk.Label(bd_box, font=(HMI_FONT, 10, "bold"), bg=HMI_PANEL, fg="#a5f3fc")
        lbl_bd.pack()
        for w in (bd_box, lbl_bd_cap, lbl_bd):  # chạm vào ô: chọn chỉnh Chung / Hàng 1 / Hàng 2
            w.bind("<ButtonRelease-1>", lambda _e: act("bd_tgt"))
        self._btn(r5, "▶", HMI_CARD, lambda: act("bd+"), size=13, width=2).pack(side=tk.LEFT, fill=tk.Y, padx=2)
        self._btn(r5, "−", HMI_CARD, lambda: act("bs-"), size=15, width=2).pack(side=tk.LEFT, fill=tk.Y, padx=(8, 2))
        bs_box = tk.Frame(r5, bg=HMI_PANEL, width=92)
        bs_box.pack(side=tk.LEFT, fill=tk.Y, padx=2)
        bs_box.pack_propagate(False)
        tk.Label(bs_box, text="CỠ VIỀN", font=(HMI_FONT, 7, "bold"), bg=HMI_PANEL, fg=HMI_MUTED).pack(pady=(3, 0))
        lbl_bs = tk.Label(bs_box, font=(HMI_FONT, 9, "bold"), bg=HMI_PANEL, fg="#a5f3fc")
        lbl_bs.pack()
        self._btn(r5, "+", HMI_CARD, lambda: act("bs+"), size=15, width=2).pack(side=tk.LEFT, fill=tk.Y, padx=2)

        def paint():
            self._set_btn(b_on, text="● CHỮ: BẬT" if self.text_enabled else "○ CHỮ: TẮT",
                          bg=HMI_GREEN if self.text_enabled else HMI_CARD,
                          fg="white" if self.text_enabled else HMI_MUTED)
            manual = self.show_mode == "manual"
            self._set_btn(b_mode, text="HIỆN: BẤM VÀO / RA" if manual else "HIỆN: LUÔN HIỆN",
                          bg=HMI_VIOLET if manual else HMI_CARD, fg="white" if manual else HMI_TEXT)
            st = tk.NORMAL if manual else tk.DISABLED
            live_in = self.text_live == "in"
            b_in.config(state=st)
            b_out.config(state=st)
            self._set_btn(b_in, text="▶  VÀO" + ("  ●" if manual and live_in else ""),
                          bg=HMI_GREEN if (manual and live_in) else ("#14532d" if manual else HMI_PANEL), fg="white")
            self._set_btn(b_out, text="■  RA" + ("  ●" if manual and not live_in else ""),
                          bg="#d97706" if (manual and not live_in) else ("#5a2a06" if manual else HMI_PANEL), fg="white")
            if self.list_enabled and self.list_items:
                lst = tk.NORMAL
                lbl_name.config(text=f"{self.list_index + 1}/{len(self.list_items)}   {self.list_items[self.list_index]}", fg=HMI_TEXT)
            else:
                lst = tk.DISABLED
                lbl_name.config(text="Danh sách tên đang tắt\n(bật và nhập tên trên web)", fg=HMI_MUTED)
            b_prev.config(state=lst, bg=HMI_BLUE if lst == tk.NORMAL else HMI_PANEL)
            b_next.config(state=lst, bg=HMI_BLUE if lst == tk.NORMAL else HMI_PANEL)
            b_auto.config(state=lst)
            auto_on = self.list_auto and lst == tk.NORMAL
            self._set_btn(b_auto, text=("AUTO\n1 phút" if self.list_auto_sec >= 60 else f"AUTO\n{self.list_auto_sec}s") if auto_on else "AUTO\nTẮT",
                          bg=HMI_GREEN if auto_on else (HMI_CARD if lst == tk.NORMAL else HMI_PANEL),
                          fg="white" if auto_on else HMI_MUTED)
            vals = {}
            for kind, box, cap_lbl in (("ef", ef_box, lbl_ef_cap), ("bd", bd_box, lbl_bd_cap)):
                cap, val, tgt = self.row_style_view(kind)
                for w in (box, cap_lbl, lbl_ef if kind == "ef" else lbl_bd): w.config(bg=HMI_PANEL if tgt == 0 else "#1e3a5f")
                cap_lbl.config(text=cap, fg="#a5f3fc" if tgt else HMI_MUTED)
                vals[kind] = val
            for lbl, txt in ((lbl_ef, vals["ef"]), (lbl_bd, vals["bd"])):
                lbl.config(text=txt, font=(HMI_FONT, 10 if len(txt) <= 11 else 8, "bold"))  # tên dài thu chữ
            lbl_bs.config(text=self.border_size_label())
            lbl_sp.config(text=f"{self.text_letter_spacing} px")

        def act(what):
            self.text_action(what)
            self.refresh_toggle_buttons()
            paint()

        paint()
        self._text_panel_paint = paint  # để lệnh từ web vẽ lại bảng đang mở
        return pop

    def text_action(self, what):
        """Nút chữ VJ dùng chung cho màn cảm ứng và trang điều khiển web."""
        if what == "onoff":
            self.text_enabled = not self.text_enabled
            self.write_text_fields({"text_enabled": "on" if self.text_enabled else "off"})
        elif what == "mode":
            self.show_mode = "always" if self.show_mode == "manual" else "manual"
            # vừa chuyển sang bấm tay thì để chữ ở trạng thái RA, chờ bấm VÀO
            self.text_live = "out" if self.show_mode == "manual" else "in"
            self.write_text_fields({"show_mode": self.show_mode, "text_live": self.text_live})
        elif what in ("in", "out"):
            self.text_live = what
            fields = {"text_live": what}
            if what == "in" and not self.text_enabled:
                self.text_enabled = True  # bấm VÀO mà chữ đang tắt thì bật luôn
                fields["text_enabled"] = "on"
            self.write_text_fields(fields)
        elif what in ("prev", "next") and self.list_items:
            n = len(self.list_items)
            self.list_index = (self.list_index + (1 if what == "next" else -1)) % n
            self.write_text_fields({"list_index": self.list_index}, recompose=True)
        elif what == "auto":
            # Mỗi lần bấm sang mốc kế: Tắt → 5 → 8 → 10 → 15 → 20 → 30 → 45 giây → 1 phút → Tắt
            if not self.list_auto:
                self.list_auto, self.list_auto_sec = True, LIST_AUTO_STEPS[0]
            elif self.list_auto_sec >= LIST_AUTO_STEPS[-1]:
                self.list_auto = False
            else:
                self.list_auto_sec = next(x for x in LIST_AUTO_STEPS if x > self.list_auto_sec)
            self._la_t = time.monotonic()  # đổi mốc thì tên đang hiện đếm lại từ đầu
            self.write_text_fields({"list_auto": "on" if self.list_auto else "off", "list_auto_sec": self.list_auto_sec})
        elif what in ("ef_tgt", "bd_tgt"):
            # chạm ô HIỆU ỨNG / KIỂU VIỀN: chọn chỉnh Chung → Hàng 1 → Hàng 2 (bố cục Tiêu đề + tên)
            attr = "ef_target" if what == "ef_tgt" else "bd_target"
            setattr(self, attr, (getattr(self, attr) + 1) % 3 if self.text_layout == "title_name" else 0)
        elif what in ("ef-", "ef+") and self.ef_target in (1, 2) and self.text_layout == "title_name":
            self.cycle_row_style("effect", ("",) + TEXT_EFFECTS, self.ef_target, 1 if what == "ef+" else -1)
        elif what in ("bd-", "bd+") and self.bd_target in (1, 2) and self.text_layout == "title_name":
            self.cycle_row_style("border", ("",) + BORDER_STYLES, self.bd_target, 1 if what == "bd+" else -1)
        elif what in ("ef-", "ef+"):
            i = TEXT_EFFECTS.index(self.text_effect) if self.text_effect in TEXT_EFFECTS else 0
            self.text_effect = TEXT_EFFECTS[(i + (1 if what == "ef+" else -1)) % len(TEXT_EFFECTS)]
            self.save_field_later("effect", self.text_effect, delay_ms=400)
        elif what in ("bd-", "bd+"):
            i = BORDER_STYLES.index(self.text_border) if self.text_border in BORDER_STYLES else 0
            self.text_border = BORDER_STYLES[(i + (1 if what == "bd+" else -1)) % len(BORDER_STYLES)]
            self.save_border_later()
        elif what in ("bs-", "bs+"):
            self.text_border_size = clamp(self.text_border_size + (1 if what == "bs+" else -1), -1, BORDER_SIZE_MAX)
            self.save_border_later()
        elif what in ("sp-", "sp+"):
            self.text_letter_spacing = clamp(self.text_letter_spacing + (2 if what == "sp+" else -2),
                                             LETTER_SPACING_MIN, LETTER_SPACING_MAX)
            self.save_border_later()

    def cycle_row_style(self, key, opts, target, delta):
        """Đổi hiệu ứng / kiểu viền riêng của 1 hàng (Tiêu đề + tên); "" = theo kiểu chung."""
        cfg = load_config()
        rows = sanitize_title_rows(cfg.get("title_rows"), cfg)
        r = rows[target - 1]
        i = opts.index(r[key]) if r[key] in opts else 0
        r[key] = opts[(i + delta) % len(opts)]
        self.row_effects = [x["effect"] for x in rows]
        self.row_borders = [x["border"] for x in rows]
        self.write_text_fields({"title_rows": rows}, recompose=True)

    def row_style_view(self, kind):
        """(chữ tiêu đề ô, giá trị hiện, đang chỉnh hàng mấy) cho ô HIỆU ỨNG / KIỂU VIỀN."""
        two = self.text_layout == "title_name"
        if kind == "ef":
            cap, tgt, rowv, names, cur = "HIỆU ỨNG", self.ef_target, self.row_effects, TEXT_EFFECT_NAMES, self.text_effect
        else:
            cap, tgt, rowv, names, cur = "KIỂU VIỀN", self.bd_target, self.row_borders, BORDER_NAMES, self.text_border
        tgt = tgt if two else 0
        if tgt:
            v = rowv[tgt - 1] if len(rowv) >= tgt else ""
            return f"{cap} · HÀNG {tgt}", (names.get(v, v) if v else "THEO CHUNG"), tgt
        return (f"{cap} · CHUNG" if two else cap), names.get(cur, cur), 0

    def border_size_label(self):
        return "THEO KIỂU" if self.text_border_size < 0 else f"{self.text_border_size} px"

    def save_border_later(self, delay_ms=400):
        """Đổi viền / khoảng cách chữ phải dựng lại chuỗi chữ; bấm liên tục chỉ ghi file (và USB) 1 lần."""
        job = self._save_jobs.pop("__border__", None)
        if job is not None:
            try: self.root.after_cancel(job)
            except tk.TclError: pass

        def do_save():
            self._save_jobs.pop("__border__", None)
            self.write_text_fields({"border": self.text_border, "border_size": self.text_border_size,
                                    "letter_spacing": self.text_letter_spacing}, recompose=True)
        self._save_jobs["__border__"] = self.root.after(delay_ms, do_save)

    def toggle_loop_mode(self):
        self.is_single_loop = not self.is_single_loop
        self.refresh_toggle_buttons()
        self.player.set_loop_mode(self.is_single_loop)

    def set_video_mode(self, mode):
        self.video_mode = mode
        self.refresh_toggle_buttons()
        self.save_field_later("mode", mode, delay_ms=0)

    def change_portrait_ratio(self, rw=None, rh=None, d_rw=0.0, d_rh=0.0):
        if rw is not None: self.portrait_rw = float(rw)
        if rh is not None: self.portrait_rh = float(rh)
        self.portrait_rw = round(clamp(self.portrait_rw + d_rw, 0.5, 100), 1)
        self.portrait_rh = round(clamp(self.portrait_rh + d_rh, 0.5, 100), 1)
        self.refresh_toggle_buttons()
        self.save_field_later("portrait_rw", self.portrait_rw)
        self.save_field_later("portrait_rh", self.portrait_rh)

    def open_mode_panel(self):
        pop = self._popup()
        self._header(pop, "CHẾ ĐỘ HIỂN THỊ RA LED")

        seg = self._row(pop, 48, pady=(6, 2))
        mode_buttons = {}
        for m, name, _hint in HMI_VIDEO_MODES:
            b = self._btn(seg, name, HMI_CARD, lambda mm=m: pick(mm), size=10)
            b.pack(side=tk.LEFT, expand=True, fill=tk.BOTH, padx=2)
            mode_buttons[m] = b
        lbl_hint = tk.Label(pop, font=(HMI_FONT, 9, "bold"), bg=HMI_BG, fg=HMI_MUTED, anchor="w")
        lbl_hint.pack(fill=tk.X, padx=10, pady=(0, 2))

        # Tỉ lệ màn LED: −/+ từng vế, khỏi gõ phím số
        card = tk.Frame(pop, bg=HMI_PANEL)
        card.pack(fill=tk.X, padx=6, pady=2)
        lbl_ratio_cap = tk.Label(card, text="TỈ LỆ MÀN LED   rộng : cao  (vd 3 × 2,5 m)", font=(HMI_FONT, 8, "bold"),
                                 bg=HMI_PANEL, fg=HMI_MUTED, anchor="w")
        lbl_ratio_cap.pack(fill=tk.X, padx=8, pady=(3, 0))
        ratio = tk.Frame(card, bg=HMI_PANEL, height=48)
        ratio.pack(fill=tk.X, padx=4, pady=(0, 5))
        ratio.pack_propagate(False)

        ratio_widgets = []
        pm_buttons = []
        ratio_labels = {}

        def step(d_rw=0.0, d_rh=0.0, rw=None, rh=None):
            self.change_portrait_ratio(rw=rw, rh=rh, d_rw=d_rw, d_rh=d_rh)
            paint()

        def add_part(key, d_key):
            # [−] số [+] cho từng vế, bấm −/+ ngay cạnh con số nó đổi
            b = self._btn(ratio, "−", HMI_BLUE, lambda: step(**{d_key: -0.5}), size=17, width=2)
            b.pack(side=tk.LEFT, padx=2, fill=tk.Y); ratio_widgets.append(b); pm_buttons.append(b)
            lbl = tk.Label(ratio, font=(HMI_FONT, 18, "bold"), bg=HMI_PANEL, fg="white", width=3)
            lbl.pack(side=tk.LEFT, expand=True)
            ratio_labels[key] = lbl
            b = self._btn(ratio, "+", HMI_BLUE, lambda: step(**{d_key: 0.5}), size=17, width=2)
            b.pack(side=tk.LEFT, padx=2, fill=tk.Y); ratio_widgets.append(b); pm_buttons.append(b)

        add_part("rw", "d_rw")
        tk.Label(ratio, text=":", font=(HMI_FONT, 18, "bold"), bg=HMI_PANEL, fg=HMI_MUTED).pack(side=tk.LEFT, padx=2)
        add_part("rh", "d_rh")

        presets = self._row(pop, 36, pady=2)
        for rw, rh in PORTRAIT_PRESETS:
            b = self._btn(presets, f"{rw}:{rh}" if (rw, rh) == (9, 16) else f"{rw}×{rh}", HMI_CARD,
                          lambda a=rw, c=rh: step(rw=a, rh=c), size=11)
            b.pack(side=tk.LEFT, expand=True, fill=tk.BOTH, padx=2); ratio_widgets.append(b)

        # Tự bù độ rộng chữ VJ theo tỉ lệ LED (tắt thì chỉnh tay trên web)
        fit_row = self._row(pop, 36, pady=(3, 4))
        btn_fit = self._btn(fit_row, "", HMI_CARD, lambda: toggle_fit(), size=10)
        btn_fit.pack(expand=True, fill=tk.BOTH, padx=2)
        ratio_widgets.append(btn_fit)

        def pick(m):
            self.set_video_mode(m)
            paint()

        def toggle_fit():
            self.text_auto_fit = not self.text_auto_fit
            self.save_field_later("text_auto_fit", "on" if self.text_auto_fit else "off", delay_ms=0)
            paint()

        def paint():
            for m, b in mode_buttons.items():
                on = (m == self.video_mode)
                self._set_btn(b, bg="#0d9488" if on else HMI_CARD, fg="white" if on else HMI_MUTED)
            lbl_hint.config(text=next(h for m, _n, h in HMI_VIDEO_MODES if m == self.video_mode))
            ratio_labels["rw"].config(text=fmt_ratio_part(self.portrait_rw))
            ratio_labels["rh"].config(text=fmt_ratio_part(self.portrait_rh))
            active = self.video_mode == "portrait_crop"
            for w in ratio_widgets: w.config(state=tk.NORMAL if active else tk.DISABLED)
            for lbl in ratio_labels.values(): lbl.config(fg="white" if active else HMI_DIM)
            for b in pm_buttons: self._set_btn(b, bg=HMI_BLUE if active else HMI_CARD)
            lbl_ratio_cap.config(text="TỈ LỆ MÀN LED   rộng : cao  (vd 3 × 2,5 m)" if active
                                 else "TỈ LỆ MÀN LED — chọn THEO TỈ LỆ MÀN LED để chỉnh")
            self._set_btn(btn_fit,
                          text="✓ CHỮ VJ TỰ BÙ THEO TỈ LỆ LED" if self.text_auto_fit else "CHỮ VJ: CHỈNH TAY (tự bù đang tắt)",
                          bg=HMI_GREEN if self.text_auto_fit and active else HMI_CARD,
                          fg="white" if self.text_auto_fit else HMI_MUTED)
        paint()
        return pop

    # ------------------------------------------------------------------ phát / USB
    def reload_usb(self):
        self.set_status("ĐANG QUÉT USB...", "busy")
        self.root.update()
        sync_usb_config()
        self.apply_touch_calibration_on_start()  # đổi USB khác thì áp bản căn lưu trên USB đó
        self.reload_toggles_from_config()
        self.current_usb_path = find_usb_path(force_remount=True)  # bấm nút = quét thật sự, remount lại
        if self.current_usb_path:
            self.set_status("NẠP USB THÀNH CÔNG!", "ok")
            self.play_category(self.current_folder or "AnhCuoi")
        else:
            self.set_status("LỖI: KHÔNG TÌM THẤY USB!", "error")
            self.player.show_background()

    def on_scale_release(self, event):
        if self.player.process is not None: self.player.send_cmd(["set_property", "time-pos", self.progress_var.get()])
        self.root.after(200, lambda: setattr(self, 'is_seeking', False))

    def on_listbox_select(self, event):
        sel = self.listbox.curselection()
        if not sel: return
        if self.is_paused: self.toggle_pause()
        self.player.play_specific_index(sel[0])

    def auto_start(self):
        sync_usb_config()
        self.apply_touch_calibration_on_start()  # bản căn lưu trên USB, phân vùng hệ thống khoá vẫn giữ
        self.reload_toggles_from_config()
        self.current_usb_path = find_usb_path(force_remount=True)  # lúc khởi động, video chưa phát -> remount an toàn
        if self.current_usb_path:
            self.play_category("AnhCuoi")
        else:
            self.set_status("CHƯA CÓ USB — CẮM USB RỒI BẤM 'USB'", "error")

    def play_category(self, cat):
        if not self.current_usb_path: self.current_usb_path = find_usb_path()
        name = next((t for t, _, c in HMI_CATEGORIES if c == cat), cat)
        media_files = get_media_files_from_folder(self.current_usb_path, cat, include_images=True)
        if not media_files:
            self.set_status(f"MỤC '{name}' TRỐNG / KHÔNG CÓ USB", "error")
            self.listbox.delete(0, tk.END)
            self.highlight_category(None)
            self.player.show_background()
            return
        self.current_folder = cat
        self.current_videos_list = media_files
        self.is_paused = False
        self.update_pause_button()
        self.listbox.delete(0, tk.END)
        for v in media_files: self.listbox.insert(tk.END, os.path.basename(v))
        self.listbox.selection_set(0)
        self.player.play(media_files, single_loop=self.is_single_loop, scale_mode=self.scale_mode)
        self.highlight_category(cat)
        self.set_status(f"▶ ĐANG PHÁT: {name}  ({len(media_files)} file)", "ok")

    def _select_index(self, idx):
        self.listbox.selection_clear(0, tk.END)
        self.listbox.selection_set(idx)
        self.listbox.see(idx)

    def prev_track(self):
        if not self.current_videos_list: return
        sel = self.listbox.curselection()
        new_idx = ((sel[0] if sel else 0) - 1) % len(self.current_videos_list)
        self._select_index(new_idx)
        self.player.play_specific_index(new_idx)

    def next_track(self):
        if not self.current_videos_list: return
        sel = self.listbox.curselection()
        new_idx = ((sel[0] if sel else -1) + 1) % len(self.current_videos_list)
        self._select_index(new_idx)
        self.player.play_specific_index(new_idx)

    def stop(self):
        self.player.stop(); self.listbox.delete(0, tk.END)
        self.current_videos_list = []
        self.is_paused = False
        self.update_pause_button()
        self.highlight_category(None)
        self.set_status("■ ĐÃ DỪNG — ĐANG HIỆN ẢNH NỀN", "idle")
        self.lbl_now_playing.config(text="Không phát")
        self.lbl_time.config(text="00:00 / 00:00")
        self.scale_progress.config(to=1)
        self.progress_var.set(0)

    def update_pause_button(self):
        if self.is_paused:
            self._set_btn(self.btn_pause, text="▶ PLAY", bg=HMI_GREEN, fg="white")
        else:
            self._set_btn(self.btn_pause, text="❚❚ PAUSE", bg=HMI_AMBER, fg="#111827")

    def toggle_pause(self):
        if not self.current_videos_list: return  # đang ở ảnh nền: pause không có ý nghĩa
        self.is_paused = not self.is_paused
        self.player.send_cmd(["set_property", "pause", self.is_paused])
        self.update_pause_button()
        if self.is_paused:
            self.set_status("❚❚ TẠM DỪNG", "pause")
        else:
            name = next((t for t, _, c in HMI_CATEGORIES if c == self.current_folder), self.current_folder or "")
            self.set_status(f"▶ ĐANG PHÁT: {name}", "ok")

    # ------------------------------------------------------------------ cài đặt
    def enable_wifi_hotspot(self):
        self.set_status("ĐANG BẬT WI-FI DỰ PHÒNG...", "busy")
        self.root.update()
        ok, msg = activate_wifi_ap()
        if ok:
            self.set_status(f"ĐÃ BẬT WI-FI: {WIFI_AP_SSID}", "ok")
            # Bung luôn 2 mã QR: vào Wi-Fi + mở trang chỉnh, khỏi phải gõ mật khẩu / IP.
            self.show_qr_panel(with_wifi=True)
        else:
            self.set_status("LỖI BẬT WI-FI DỰ PHÒNG", "error")
            self.big_dialog(self.root, "KHÔNG BẬT ĐƯỢC WI-FI",
                            "Kiểm tra NetworkManager, card Wi-Fi và quyền chạy nmcli.\n\n"
                            f"Chi tiết: {msg[:160]}", "#f87171",
                            [("ĐÓNG", "#475569", None)])

    def adjust_volume(self, delta, label=None):
        current = self.player.send_cmd(["get_property", "volume"])
        try:
            current = float(current)
        except (TypeError, ValueError):
            current = 100
        new_vol = int(clamp(current + delta, 0, 100))
        self.player.send_cmd(["set_property", "volume", new_vol])
        self._volume = new_vol
        if label is not None:
            label.config(text=f"{new_vol}%")

    def show_performance(self, parent, button, result_label):
        button.config(state=tk.DISABLED, text="Đang đo...")
        result_label.config(text="")

        def measure():
            fps = get_mpv_fps()
            cpu_percent = get_system_cpu_percent()

            def show_result():
                if not parent.winfo_exists():
                    return
                fps_text = f"{fps:.1f} FPS" if fps is not None else "FPS: —"
                cpu_text = f"CPU: {cpu_percent:.1f}%" if cpu_percent is not None else "CPU: N/A"
                result_label.config(text=f"{fps_text} · {cpu_text}")
                button.config(state=tk.NORMAL, text="FPS/CPU")

            try:
                self.root.after(0, show_result)
            except tk.TclError:
                pass

        threading.Thread(target=measure, daemon=True).start()

    def show_qr_panel(self, with_wifi=False):
        """Màn QR 480x320: (trái) quét vào Wi-Fi dự phòng, (phải) quét mở trang chỉnh trên web.
        Khi máy đang ở mạng thường (with_wifi=False) chỉ hiện QR trang chỉnh, to hơn."""
        if with_wifi:
            # AP vừa bật, nmcli có thể chưa kịp báo IP -> dùng IP mặc định của NetworkManager
            ip = get_wifi_ap_ip() or AP_FALLBACK_IP
        else:
            ip = get_local_ip()
        url = web_url_for_ip(ip) if ip and ip != "N/A" else None

        pop = self._popup()
        title = "QUÉT ĐỂ KẾT NỐI & CHỈNH" if with_wifi else "QUÉT ĐỂ MỞ TRANG CHỈNH"
        self._header(pop, title, "ĐÓNG ✕", HMI_CARD)

        body = tk.Frame(pop, bg=HMI_BG)
        body.pack(expand=True, fill=tk.BOTH, pady=4)

        def column(parent, step_text, payload, lines, qr_size):
            col = tk.Frame(parent, bg=HMI_BG)
            col.pack(side=tk.LEFT, expand=True, fill=tk.BOTH)
            tk.Label(col, text=step_text, font=(HMI_FONT, 10, "bold"), bg=HMI_BG, fg=HMI_ACCENT).pack()
            c = tk.Canvas(col)
            draw_qr(c, payload, qr_size)
            c.pack(pady=2)
            for txt, color in lines:
                tk.Label(col, text=txt, font=(HMI_FONT, 9, "bold"), bg=HMI_BG, fg=color).pack()

        if with_wifi:
            column(body, "① Quét vào Wi-Fi", wifi_qr_payload(WIFI_AP_SSID, WIFI_AP_PASSWORD),
                   [(f"Wi-Fi: {WIFI_AP_SSID}", HMI_TEXT), (f"Mật khẩu: {WIFI_AP_PASSWORD}", HMI_MUTED)], 170)
            if url:
                column(body, "② Quét mở trang chỉnh", url, [(url, HMI_TEXT), ("(sau khi đã vào Wi-Fi)", HMI_MUTED)], 170)
        elif url:
            column(body, "Điện thoại cùng mạng với máy phát", url, [(url, HMI_TEXT)], 200)
        else:
            tk.Label(body, text="Chưa có mạng.\nBật Wi-Fi dự phòng để điện thoại kết nối.", font=(HMI_FONT, 13, "bold"),
                     bg=HMI_BG, fg="#f87171", justify=tk.CENTER).pack(expand=True)

            def turn_on_ap():
                try: pop.grab_release()
                except tk.TclError: pass
                pop.destroy()
                self.enable_wifi_hotspot()

            self._btn(body, "📡 BẬT WI-FI DỰ PHÒNG", "#0d9488", turn_on_ap, size=14).pack(
                fill=tk.X, padx=40, pady=(0, 18), ipady=12)
        return pop

    # ------------------------------------------------------------------ điều khiển từ web
    def remote_pump(self):
        """Chạy các lệnh trang web gửi tới (trên luồng Tk), rồi cập nhật trạng thái ngay."""
        done = False
        for _ in range(10):
            try:
                cmd, arg = REMOTE_CMDS.get_nowait()
            except queue.Empty:
                break
            try:
                self.remote_exec(cmd, arg)
                done = True
            except Exception:
                logging.exception(f"Loi lenh web {cmd}")
        if done:
            try: self.publish_remote_state()
            except Exception: logging.exception("Loi cap nhat trang thai web")
        self.root.after(120, self.remote_pump)

    def remote_exec(self, cmd, arg):
        if cmd == "category":
            if arg in [c for _, _, c in HMI_CATEGORIES]:
                self.play_category(arg)
        elif cmd == "prev": self.prev_track()
        elif cmd == "next": self.next_track()
        elif cmd == "pause": self.toggle_pause()
        elif cmd == "stop": self.stop()
        elif cmd == "play":
            idx = safe_int(arg, -1)
            if 0 <= idx < len(self.current_videos_list):
                if self.is_paused: self.toggle_pause()
                self._select_index(idx)
                self.player.play_specific_index(idx)
        elif cmd == "seek":
            try: sec = float(arg)
            except (TypeError, ValueError): return
            if self.current_videos_list and self.player.process is not None and sec >= 0:
                self.player.send_cmd(["set_property", "time-pos", sec])
        elif cmd == "loop": self.toggle_loop_mode()
        elif cmd == "scale": self.toggle_scale()
        elif cmd == "mode":
            if arg in ("full", "crop", "portrait_crop"): self.set_video_mode(arg)
        elif cmd == "volume":
            self.adjust_volume(safe_int(arg, 0, lo=-20, hi=20))
        elif cmd == "usb": self.reload_usb()
        elif cmd.startswith("text_"):
            self.text_action(cmd[5:])
            paint = getattr(self, "_text_panel_paint", None)
            if paint is not None:
                try: paint()
                except tk.TclError: self._text_panel_paint = None  # bảng đã đóng
        self.refresh_toggle_buttons()

    def list_auto_loop(self):
        """Tự chuyển tên: mỗi list_auto_sec giây sang tên kế, hết danh sách quay lại tên đầu.
        Chỉ chạy khi chữ đang hiện trên LED (bật, không ở trạng thái RA) và danh sách có từ 2 tên.
        Ai đó bấm TIẾP / LÙI (màn cảm ứng hoặc web) thì đếm lại từ đầu cho tên mới."""
        try:
            cfg = load_config()
            items = parse_text_list(cfg.get("text_list", ""))
            idx = safe_int(cfg.get("list_index", 0), 0, lo=0, hi=max(0, len(items) - 1))
            sec = snap_auto_sec(cfg.get("list_auto_sec", 5))
            on = (cfg.get("list_auto") == "on" and cfg.get("list_enabled") == "on" and len(items) > 1
                  and cfg.get("text_enabled") == "on" and cfg.get("layout") != "wedding"
                  and not (cfg.get("show_mode") == "manual" and cfg.get("text_live") == "out"))
            now = time.monotonic()
            if not on or idx != self._la_idx:
                self._la_idx, self._la_t = idx, now  # đang tắt hoặc có người vừa đổi tên: đếm lại
            elif now - self._la_t >= sec:
                idx = (idx + 1) % len(items)
                save_config_fields({"list_index": idx}, recompose=True, persist=False)
                self._la_idx, self._la_t = idx, now
                self.list_items, self.list_index = items, idx
                paint = getattr(self, "_text_panel_paint", None)
                if paint is not None:
                    try: paint()
                    except tk.TclError: self._text_panel_paint = None
        except Exception as e:
            logging.error(f"Loi tu chuyen ten: {e}")
        self.root.after(1000, self.list_auto_loop)

    def publish_remote_state(self):
        sel = self.listbox.curselection()
        files = [os.path.basename(v) for v in self.current_videos_list[:500]]
        _, _, size_text, _ = SCALE_MODES[self.scale_mode]
        REMOTE_STATE_BOX[0] = {
            "ready": True,
            "status": self.lbl_status.cget("text"), "status_color": str(self.lbl_status.cget("fg")),
            "now": re.sub(r"^\d+/\d+\s+", "", self.lbl_now_playing.cget("text")), "time": self.lbl_time.cget("text"),
            "pos": self._pos if isinstance(self._pos, (int, float)) else None,
            "dur": self._dur if isinstance(self._dur, (int, float)) else None,
            "paused": self.is_paused, "playing": bool(self.current_videos_list),
            "folder": self.current_folder if self.current_videos_list else None,
            "categories": [{"id": c, "name": t, "color": col} for t, col, c in HMI_CATEGORIES],
            "files": files, "files_key": f"{self.current_folder}|{len(files)}|{files[0] if files else ''}",
            "index": sel[0] if sel else -1,
            "loop_single": self.is_single_loop,
            "mode": self.video_mode, "mode_label": self.video_mode_label(),
            "scale_label": size_text.split(": ", 1)[-1],
            "volume": self._volume, "usb": bool(self.current_usb_path),
            "text": {
                "enabled": self.text_enabled, "show_mode": self.show_mode, "live": self.text_live,
                "effect": self.text_effect, "effect_name": TEXT_EFFECT_NAMES.get(self.text_effect, self.text_effect),
                "border_name": BORDER_NAMES.get(self.text_border, self.text_border),
                "border_size": self.border_size_label(),
                "letter_spacing": self.text_letter_spacing,
                "list_enabled": self.list_enabled, "list": self.list_items[:MAX_LIST_ITEMS],
                "list_index": self.list_index,
                "list_auto": self.list_auto, "list_auto_sec": self.list_auto_sec,
                "two_rows": self.text_layout == "title_name",
                "ef_cap": self.row_style_view("ef")[0], "ef_value": self.row_style_view("ef")[1],
                "bd_cap": self.row_style_view("bd")[0], "bd_value": self.row_style_view("bd")[1],
            },
        }

    # ------------------------------------------------------------------ căn chỉnh cảm ứng
    def apply_touch_calibration_on_start(self):
        try:
            if apply_saved_touch_calibration(load_config()):
                logging.info("Da ap can chinh cam ung tu cau hinh")
        except Exception:
            logging.exception("Loi ap can chinh cam ung")

    def open_touch_calibration(self):
        """Màn mở đầu: bắt đầu căn / về mặc định / đóng."""
        dev = find_touch_device((load_config().get("touch_cal") or {}).get("device"))
        if not dev:
            names = list_pointer_devices()
            self.big_dialog(self.root, "KHÔNG THẤY CẢM ỨNG",
                            "Không nhận ra màn cảm ứng nên chưa căn được.\nThiết bị đang thấy: "
                            + (", ".join(names[:5]) if names else "không có"),
                            HMI_AMBER, [("ĐÓNG", HMI_CARD, None)])
            return
        pop = self._popup()
        pop.title("Touch")
        self._header(pop, "✛ CĂN CẢM ỨNG", "ĐÓNG ✕", HMI_CARD)
        has_cal = isinstance(load_config().get("touch_cal"), dict)
        info = tk.Frame(pop, bg=HMI_PANEL)
        info.pack(fill=tk.BOTH, expand=True, padx=6, pady=(6, 3))
        tk.Label(info, text="Chạm thật chính giữa từng dấu + (4 dấu).\nXong phải bấm GIỮ trong 15 giây,\n"
                            "không bấm thì máy tự trả về như cũ.",
                 font=(HMI_FONT, 11, "bold"), bg=HMI_PANEL, fg=HMI_TEXT, justify=tk.CENTER).pack(expand=True)
        usb_txt = "Lưu vào USB cùng file cấu hình." if self.current_usb_path else \
                  "Chưa có USB: căn xong vẫn dùng được, nhưng tắt máy sẽ mất."
        tk.Label(info, text=("Đang dùng bản căn đã lưu.  " if has_cal else "Đang dùng mặc định.  ") + usb_txt,
                 font=(HMI_FONT, 8, "bold"), bg=HMI_PANEL, fg=HMI_MUTED, wraplength=440).pack(pady=(0, 8))
        row = self._row(pop, 64, pady=(3, 8))

        def start():
            pop.destroy()
            self.root.after(50, lambda: self.run_touch_calibration(dev))

        def reset():
            pop.destroy()
            set_touch_matrix(dev, TOUCH_IDENTITY)
            cfg = load_config()
            if "touch_cal" in cfg:
                cfg.pop("touch_cal")
                atomic_write_json(JSON_FILE, cfg)
                try:
                    usb_path = find_usb_path()
                    if usb_path:
                        atomic_write_json(os.path.join(usb_path, "haituevent_config.json"), cfg)
                except Exception:
                    pass
            self.big_dialog(self.root, "ĐÃ VỀ MẶC ĐỊNH", "Cảm ứng dùng lại thông số gốc của máy.",
                            HMI_GREEN, [("OK", HMI_CARD, None)])

        self._btn(row, "↺ VỀ MẶC ĐỊNH", HMI_CARD, reset, fg=HMI_AMBER, size=12).pack(side=tk.LEFT, expand=True, fill=tk.BOTH, padx=3)
        self._btn(row, "✛ BẮT ĐẦU CĂN", HMI_BLUE, start, size=13).pack(side=tk.LEFT, expand=True, fill=tk.BOTH, padx=3)
        return pop

    def run_touch_calibration(self, dev):
        old = get_touch_matrix(dev) or list(TOUCH_IDENTITY)
        set_touch_matrix(dev, TOUCH_IDENTITY)  # lấy toạ độ gốc, không bị bản căn cũ làm lệch
        W, H = self.root.winfo_screenwidth() or 480, self.root.winfo_screenheight() or 320
        targets = [(int(W * fx), int(H * fy)) for fx, fy in ((0.1, 0.12), (0.9, 0.12), (0.9, 0.88), (0.1, 0.88))]
        raw = []
        state = {"job": None, "last": 0.0, "done": False}

        win = tk.Toplevel(self.root)
        win.geometry(f"{W}x{H}+0+0")
        win.configure(bg="black")
        win.config(cursor="none")
        win.transient(self.root)
        try: win.grab_set()
        except tk.TclError: pass
        cv = tk.Canvas(win, width=W, height=H, bg="black", highlightthickness=0)
        cv.pack(fill=tk.BOTH, expand=True)

        def restore(msg):
            if state["done"]: return
            state["done"] = True
            set_touch_matrix(dev, old)
            try: win.destroy()
            except tk.TclError: pass
            self.big_dialog(self.root, "ĐÃ TRẢ VỀ NHƯ CŨ", msg, HMI_AMBER, [("OK", HMI_CARD, None)])

        def idle_timer():
            if state["job"]: win.after_cancel(state["job"])
            state["job"] = win.after(30000, lambda: restore("Không thấy chạm trong 30 giây, cảm ứng giữ như trước khi căn."))

        def draw():
            cv.delete("all")
            i = len(raw)
            tx, ty = targets[i]
            cv.create_text(W // 2, H // 2 - 14, text=f"Chạm vào tâm dấu +   ({i + 1}/4)",
                           fill=HMI_TEXT, font=(HMI_FONT, 13, "bold"))
            cv.create_text(W // 2, H // 2 + 14, text="Dùng bút hoặc đầu móng tay cho chính xác",
                           fill=HMI_MUTED, font=(HMI_FONT, 9, "bold"))
            cv.create_line(tx - 18, ty, tx + 19, ty, fill=HMI_ACCENT, width=2)
            cv.create_line(tx, ty - 18, tx, ty + 19, fill=HMI_ACCENT, width=2)
            cv.create_oval(tx - 6, ty - 6, tx + 6, ty + 6, outline=HMI_ACCENT, width=2)
            for j in range(i):
                px, py = targets[j]
                cv.create_oval(px - 4, py - 4, px + 4, py + 4, fill=HMI_GREEN, outline="")

        def on_tap(event):
            now = time.monotonic()
            if state["done"] or now - state["last"] < 0.4: return  # bỏ chạm đúp / rung tay
            state["last"] = now
            raw.append((event.x_root / W, event.y_root / H))
            idle_timer()
            if len(raw) < 4:
                draw()
                return
            norm_t = [(x / W, y / H) for x, y in targets]
            m, err = fit_touch_matrix(raw, norm_t)
            if m is None or err is None or err > 0.08 or not valid_touch_matrix(m):
                raw.clear()
                cv.delete("all")
                cv.create_text(W // 2, H // 2, text="Các điểm chạm không khớp, làm lại từ đầu",
                               fill=HMI_AMBER, font=(HMI_FONT, 12, "bold"))
                win.after(1500, draw)
                return
            if not set_touch_matrix(dev, m):
                restore("Máy không nhận thông số mới, cảm ứng giữ như trước khi căn.")
                return
            if state["job"]: win.after_cancel(state["job"])
            confirm(m)

        def confirm(m):
            cv.unbind("<ButtonPress-1>")
            cv.delete("all")
            left = {"n": 15}
            lbl = cv.create_text(W // 2, 40, text="", fill=HMI_TEXT, font=(HMI_FONT, 12, "bold"))
            frame = tk.Frame(win, bg="black")
            cv.create_window(W // 2, H // 2 + 20, window=frame, width=int(W * 0.8), height=int(H * 0.5))

            def keep():
                if state["done"]: return
                state["done"] = True
                if state["job"]: win.after_cancel(state["job"])
                saved = self.current_usb_path is not None
                try:
                    save_config_fields({"touch_cal": {"device": dev, "matrix": [round(v, 6) for v in m]}})
                except Exception:
                    logging.exception("Loi luu can chinh cam ung")
                    saved = False
                try: win.destroy()
                except tk.TclError: pass
                self.big_dialog(self.root, "ĐÃ CĂN XONG",
                                "Đã lưu vào USB, lần bật máy sau tự áp lại." if saved else
                                "Đang dùng bản căn mới. Chưa lưu được vào USB, tắt máy sẽ mất.",
                                HMI_GREEN if saved else HMI_AMBER, [("OK", HMI_CARD, None)])

            def redo():
                if state["done"]: return
                state["done"] = True
                if state["job"]: win.after_cancel(state["job"])
                set_touch_matrix(dev, old)
                try: win.destroy()
                except tk.TclError: pass
                self.root.after(50, lambda: self.run_touch_calibration(dev))

            self._btn(frame, "↺ LÀM LẠI", HMI_CARD, redo, size=12).pack(side=tk.LEFT, fill=tk.BOTH, expand=True, padx=4)
            self._btn(frame, "✓ GIỮ", HMI_GREEN, keep, size=18).pack(side=tk.LEFT, fill=tk.BOTH, expand=True, padx=4)

            def tick():
                if state["done"]: return
                if left["n"] <= 0:
                    restore("Không bấm GIỮ trong 15 giây, cảm ứng giữ như trước khi căn.")
                    return
                cv.itemconfigure(lbl, text=f"Bấm thử GIỮ. Tự trả về như cũ sau {left['n']} giây")
                left["n"] -= 1
                state["job"] = win.after(1000, tick)
            tick()

        cv.bind("<ButtonPress-1>", on_tap)
        draw()
        idle_timer()
        return win

    def big_dialog(self, parent, title, text, color, buttons):
        """Hộp thoại phủ kín 480x320, nút to dễ chạm (messagebox mặc định nút bé tí trên LCD 3.5").
        buttons: [(nhãn, màu, hàm hoặc None)] — bấm nút nào cũng đóng hộp thoại trước."""
        dlg = tk.Toplevel(parent)
        dlg.geometry("480x320+0+0")
        dlg.configure(bg=HMI_BG)
        dlg.config(cursor="none")
        dlg.transient(parent)
        try: dlg.grab_set()
        except tk.TclError: pass
        tk.Frame(dlg, bg=color, height=6).pack(fill=tk.X)
        card = tk.Frame(dlg, bg=HMI_PANEL)
        card.pack(expand=True, fill=tk.BOTH, padx=10, pady=(10, 4))
        tk.Label(card, text=title, font=(HMI_FONT, 16, "bold"), bg=HMI_PANEL, fg=color).pack(pady=(20, 6))
        tk.Label(card, text=text, font=(HMI_FONT, 11, "bold"), bg=HMI_PANEL, fg="#cbd5e1",
                 justify=tk.CENTER, wraplength=430).pack(expand=True, fill=tk.BOTH, padx=12)
        row = tk.Frame(dlg, bg=HMI_BG, height=76)
        row.pack(fill=tk.X, padx=8, pady=(4, 8))
        row.pack_propagate(False)

        def run(fn):
            def go():
                try: dlg.grab_release()
                except tk.TclError: pass
                dlg.destroy()
                if parent is not self.root:
                    try: parent.grab_set()  # trả lại quyền chạm cho cửa sổ Cài đặt
                    except tk.TclError: pass
                if fn: fn()
            return go

        for label, bg, fn in buttons:
            self._btn(row, label, bg, run(fn), size=14).pack(side=tk.LEFT, expand=True, fill=tk.BOTH, padx=4)
        return dlg

    def confirm_power(self, parent, action):
        # FIX: trước đây Reboot/Shutdown chạy ngay khi chạm — lỡ tay giữa show là tắt luôn màn LED.
        label = "KHỞI ĐỘNG LẠI" if action == "reboot" else "TẮT MÁY"
        title = "KHỞI ĐỘNG LẠI MÁY PHÁT?" if action == "reboot" else "TẮT MÁY PHÁT?"
        self.big_dialog(parent, title, "Màn LED sẽ mất hình cho tới khi máy chạy lại.", "#fbbf24",
                        [("HUỶ", HMI_CARD, None),
                         (label, "#ca8a04" if action == "reboot" else "#b91c1c", lambda: os.system(action))])

    # ------------------------------------------------------------------ màn khoá logo
    def _touch_activity(self, event=None):
        self._last_touch = time.monotonic()

    def cycle_lock_sec(self):
        i = HMI_LOCK_STEPS.index(self.lock_sec) if self.lock_sec in HMI_LOCK_STEPS else 0
        self.lock_sec = HMI_LOCK_STEPS[(i + 1) % len(HMI_LOCK_STEPS)]
        try:
            save_config_fields({"hmi_lock_sec": self.lock_sec})
        except Exception:
            logging.exception("Loi luu thoi gian tu khoa")

    def lock_loop(self):
        try:
            if (self.lock_sec and self._lock_win is None
                    and time.monotonic() - self._last_touch >= self.lock_sec
                    and self.root.grab_current() is None):  # đang mở Cài đặt / căn cảm ứng thì chưa khoá
                self.lock_screen()
        except Exception:
            logging.exception("Loi tu khoa man hinh")
        self.root.after(1000, self.lock_loop)

    def lock_screen(self):
        """Màn nghỉ: nền đen + logo giữa màn. Mọi chạm đều bị chặn, chỉ bấm giữ logo đủ 2 giây mới mở."""
        if self._lock_win is not None: return
        W, H = self.root.winfo_screenwidth() or 480, self.root.winfo_screenheight() or 320
        W, H = min(W, 480), min(H, 320)
        win = tk.Toplevel(self.root)
        win.geometry(f"{W}x{H}+0+0")
        win.configure(bg="black")
        win.config(cursor="none")
        win.transient(self.root)
        try: win.grab_set()
        except tk.TclError: pass
        self._lock_win = win
        cv = tk.Canvas(win, width=W, height=H, bg="black", highlightthickness=0)
        cv.pack(fill=tk.BOTH, expand=True)
        cx, cy = W // 2, H // 2 - 14
        img = load_logo_image(find_logo_file(), int(W * 0.6), int(H * 0.8))
        if img is not None:
            win._logo = img  # giữ tham chiếu, không thì Tk xoá ảnh
            cv.create_image(cx, cy, image=img)
            hw, hh = img.width() / 2, img.height() / 2
        else:
            cv.create_oval(cx - 62, cy - 62, cx + 62, cy + 62, fill="#0ea5e9", outline="")
            cv.create_text(cx, cy, text="HT", fill="white", font=(HMI_FONT, 40, "bold"))
            hw = hh = 62
        r = min(max(hw, hh) + 10, cy - 6, H - 40 - cy)
        ring = cv.create_arc(cx - r, cy - r, cx + r, cy + r, start=90, extent=0, style=tk.ARC,
                             outline="#d4a64a", width=5, state=tk.HIDDEN)
        hint = cv.create_text(cx, H - 22, text="🔒  Giữ logo 2 giây để mở khoá",
                              fill="#3b4a66", font=(HMI_FONT, 10, "bold"))
        st = {"t0": None, "job": None}

        def on_logo(x, y):
            return abs(x - cx) <= hw + 30 and abs(y - cy) <= hh + 30

        def tick():
            if st["t0"] is None: return
            p = (time.monotonic() - st["t0"]) / HMI_UNLOCK_HOLD
            if p >= 1:
                self.unlock_screen()
                return
            cv.itemconfigure(ring, extent=-359.9 * p, state=tk.NORMAL)
            st["job"] = win.after(40, tick)

        def press(e):
            if on_logo(e.x, e.y):
                st["t0"] = time.monotonic()
                cv.itemconfigure(hint, text="Giữ tiếp...", fill="#d4a64a")
                tick()
            else:
                cv.itemconfigure(hint, text="🔒  Giữ logo 2 giây để mở khoá", fill=HMI_MUTED)

        def release(e):
            st["t0"] = None
            if st["job"]:
                try: win.after_cancel(st["job"])
                except tk.TclError: pass
                st["job"] = None
            try:
                cv.itemconfigure(ring, extent=0, state=tk.HIDDEN)
                cv.itemconfigure(hint, text="🔒  Giữ logo 2 giây để mở khoá", fill="#3b4a66")
            except tk.TclError: pass

        cv.bind("<ButtonPress-1>", press)
        cv.bind("<ButtonRelease-1>", release)
        win.lift()

    def unlock_screen(self):
        win, self._lock_win = self._lock_win, None
        self._last_touch = time.monotonic()
        if win is not None:
            try: win.grab_release()
            except tk.TclError: pass
            try: win.destroy()
            except tk.TclError: pass

    def open_settings(self):
        pop = self._popup()
        pop.title("Settings")
        self._header(pop, "⚙ CÀI ĐẶT HỆ THỐNG", "ĐÓNG ✕", HMI_CARD)

        net = get_network_info()
        wifi_mode = get_wifi_mode()
        wifi_status_text = {"ap": "Đang phát Wi-Fi dự phòng (AP)", "client": "Đang kết nối mạng bình thường"}.get(wifi_mode, "Không xác định")
        wifi_status_color = {"ap": "#2dd4bf", "client": "#4ade80"}.get(wifi_mode, HMI_MUTED)

        # Thẻ mạng
        frame_net = tk.Frame(pop, bg=HMI_PANEL)
        frame_net.pack(fill=tk.X, padx=6, pady=(6, 3))
        frame_ip = tk.Frame(frame_net, bg=HMI_PANEL)
        frame_ip.pack(fill=tk.X, padx=8, pady=(5, 0))
        tk.Label(frame_ip, text="IP", font=(HMI_FONT, 8, "bold"), bg=HMI_PANEL, fg=HMI_MUTED).pack(side=tk.LEFT, padx=(0, 6))
        tk.Label(frame_ip, text=net['ip'], font=(HMI_FONT, 13, "bold"), bg=HMI_PANEL, fg=HMI_ACCENT).pack(side=tk.LEFT)
        performance_result = tk.Label(frame_ip, text="", font=(HMI_FONT, 8, "bold"), bg=HMI_PANEL, fg="#cbd5e1")
        performance_result.pack(side=tk.LEFT, padx=5)
        performance_button = self._btn(frame_ip, "FPS/CPU", HMI_CARD, lambda: self.show_performance(pop, performance_button, performance_result), size=9, padx=10)
        performance_button.pack(side=tk.RIGHT, ipady=3)
        tk.Label(frame_net, text=f"Máy: {net['hostname']}   •   Wi-Fi: {net['ssid'] or 'Không dùng'}", font=(HMI_FONT, 9), bg=HMI_PANEL, fg=HMI_MUTED, anchor="w").pack(fill=tk.X, padx=8)
        tk.Label(frame_net, text=f"● {wifi_status_text}", font=(HMI_FONT, 9, "bold"), bg=HMI_PANEL, fg=wifi_status_color, anchor="w").pack(fill=tk.X, padx=8, pady=(0, 5))

        # Âm lượng: số to bên trái, 4 nút bên phải
        current_vol = get_volume()
        if current_vol is None: current_vol = 100
        frame_vol = tk.Frame(pop, bg=HMI_PANEL, height=50)
        frame_vol.pack(fill=tk.X, padx=6, pady=3)
        frame_vol.pack_propagate(False)
        vol_box = tk.Frame(frame_vol, bg=HMI_PANEL, width=104)
        vol_box.pack(side=tk.LEFT, fill=tk.Y)
        vol_box.pack_propagate(False)
        tk.Label(vol_box, text="ÂM LƯỢNG", font=(HMI_FONT, 7, "bold"), bg=HMI_PANEL, fg=HMI_MUTED).pack(pady=(5, 0))
        vol_label = tk.Label(vol_box, text=f"{current_vol}%", font=(HMI_FONT, 14, "bold"), bg=HMI_PANEL, fg="#4ade80")
        vol_label.pack()

        for delta, label in [(-10, "−10"), (-5, "−5"), (5, "+5"), (10, "+10")]:
            self._btn(frame_vol, label, HMI_CARD, lambda d=delta: self.adjust_volume(d, vol_label), size=12).pack(
                side=tk.LEFT, expand=True, fill=tk.BOTH, padx=2, pady=5)

        def open_after_close(fn):
            pop.destroy()  # đóng Cài đặt trước để màn QR nhận chạm (tránh 2 cửa sổ cùng giữ grab)
            self.root.after(50, fn)

        frame_sys = self._row(pop, 44, pady=3)
        self._btn(frame_sys, "📡 Wi-Fi + QR", "#0d9488", lambda: open_after_close(self.enable_wifi_hotspot), size=10).pack(side=tk.LEFT, expand=True, fill=tk.BOTH, padx=2)
        self._btn(frame_sys, "▦ QR web", HMI_BLUE, lambda: open_after_close(self.show_qr_panel), size=10).pack(side=tk.LEFT, expand=True, fill=tk.BOTH, padx=2)
        self._btn(frame_sys, "✛ Căn cảm ứng", HMI_VIOLET, lambda: open_after_close(self.open_touch_calibration), size=10).pack(side=tk.LEFT, expand=True, fill=tk.BOTH, padx=2)
        frame_pwr = self._row(pop, 40, pady=3)
        self._btn(frame_pwr, "🔒 Khoá", HMI_CARD, lambda: open_after_close(self.lock_screen), fg=HMI_ACCENT, size=9).pack(side=tk.LEFT, expand=True, fill=tk.BOTH, padx=2)
        lock_btn = self._btn(frame_pwr, "", HMI_CARD, None, size=9)
        def paint_lock():
            self._set_btn(lock_btn, text=f"Tự khoá: {lock_sec_label(self.lock_sec).lower()}",
                          fg=HMI_TEXT if self.lock_sec else HMI_MUTED)
        lock_btn.config(command=lambda: (self.cycle_lock_sec(), paint_lock()))
        paint_lock()
        lock_btn.pack(side=tk.LEFT, expand=True, fill=tk.BOTH, padx=2)
        self._btn(frame_pwr, "↻ Khởi động", HMI_CARD, lambda: self.confirm_power(pop, "reboot"), fg="#fbbf24", size=9).pack(side=tk.LEFT, expand=True, fill=tk.BOTH, padx=2)
        self._btn(frame_pwr, "⏻ Tắt máy", HMI_CARD, lambda: self.confirm_power(pop, "poweroff"), fg="#f87171", size=9).pack(side=tk.LEFT, expand=True, fill=tk.BOTH, padx=2)
        tk.Label(pop, text=f"HaiTuEvent.com  •  v{APP_VERSION}", font=(HMI_FONT, 8), bg=HMI_BG, fg=HMI_DIM).pack(side=tk.BOTTOM, pady=3)
        return pop

    # ------------------------------------------------------------------ cập nhật định kỳ
    def format_time(self, seconds):
        if seconds is None: return "00:00"
        try:
            m, s = divmod(int(float(seconds)), 60)
            h, m = divmod(m, 60)
            return f"{h:02d}:{m:02d}:{s:02d}" if h > 0 else f"{m:02d}:{s:02d}"
        except (TypeError, ValueError): return "00:00"

    def update_info_loop(self):
        self._tick += 1
        try:
            self.player.maintain()
            if self._tick % 4 == 0:
                self.reload_toggles_from_config()  # thấy ngay thay đổi từ trang web (~2 giây)
            if self.player.process is not None and self.current_videos_list:
                pos = self.player.send_cmd(["get_property", "time-pos"])
                dur = self.player.send_cmd(["get_property", "duration"])
                self._pos, self._dur = pos, dur
                media_title = self.player.send_cmd(["get_property", "media-title"])
                playlist_pos = self.player.send_cmd(["get_property", "playlist-pos"])
                paused = self.player.send_cmd(["get_property", "pause"])
                if isinstance(paused, bool) and paused != self.is_paused:
                    self.is_paused = paused  # đồng bộ khi bị pause/play từ nơi khác
                    self.update_pause_button()

                if pos is not None and dur is not None:
                    try:
                        pos_float, dur_float = float(pos), float(dur)
                        if self.is_seeking:
                            self.lbl_time.config(text=f"{self.format_time(self.progress_var.get())} / {self.format_time(dur_float)}")
                        else:
                            self.lbl_time.config(text=f"{self.format_time(pos_float)} / {self.format_time(dur_float)}")
                            if self.scale_progress.cget("to") != dur_float: self.scale_progress.config(to=max(1.0, dur_float))
                            self.progress_var.set(pos_float)
                    except (TypeError, ValueError): pass
                if media_title:
                    total = len(self.current_videos_list)
                    idx_text = ""
                    if isinstance(playlist_pos, int) and total:
                        idx_text = f"{playlist_pos + 1}/{total}  "
                    self.lbl_now_playing.config(text=f"{idx_text}{media_title}")
                if isinstance(playlist_pos, int) and 0 <= playlist_pos < self.listbox.size():
                    sel = self.listbox.curselection()
                    if not sel or sel[0] != playlist_pos:
                        self._select_index(playlist_pos)
            else:
                self._pos = self._dur = None
            if self._tick % 4 == 1 and self.player.process is not None:
                vol = self.player.send_cmd(["get_property", "volume"])
                if isinstance(vol, (int, float)):
                    self._volume = int(vol)
            self.publish_remote_state()
        except Exception:
            logging.exception("Loi cap nhat HMI")
        self.root.after(500, self.update_info_loop)

if __name__ == "__main__":
    root = tk.Tk()
    app = HMIApp(root)
    root.mainloop()
