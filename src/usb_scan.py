import os, subprocess, logging, shutil
logger = logging.getLogger(__name__)
CATEGORIES = ["DJ", "Bolero", "AnhCuoi", "HieuUng"]

def mount_usbs():
    subprocess.run("umount /media/kiosk_usb_* 2>/dev/null", shell=True)
    try:
        lsblk_out = subprocess.check_output(["lsblk", "-rno", "NAME,TYPE"]).decode()
        usb_count = 0
        for line in lsblk_out.strip().split('\n'):
            parts = line.split()
            if len(parts) >= 2:
                dev = parts[0]
                dev_type = parts[1]
                if dev.startswith("sd") and dev_type == "part":
                    mount_dir = f"/media/kiosk_usb_{usb_count}"
                    os.makedirs(mount_dir, exist_ok=True)
                    if subprocess.run(["sudo", "mount", f"/dev/{dev}", mount_dir], capture_output=True).returncode == 0:
                        for cat in CATEGORIES:
                            cat_path = os.path.join(mount_dir, cat)
                            os.makedirs(cat_path, exist_ok=True)
                            subprocess.run(["sudo", "chmod", "777", cat_path])
                        
                        # Tự động tạo thư mục Fonts trên USB nếu chưa có
                        fonts_path = os.path.join(mount_dir, "Fonts")
                        os.makedirs(fonts_path, exist_ok=True)
                        subprocess.run(["sudo", "chmod", "777", fonts_path])
                    usb_count += 1
    except Exception as e: 
        logger.error(f"Loi mount USB: {e}")

def _install_fonts_from_usb(full_path):
    """Copy font (.ttf/.otf) từ thư mục Fonts trên USB vào thư mục font của mpv để
    libass thực sự nhìn thấy và render được (chỉ liệt kê tên trong web UI thôi thì
    KHÔNG đủ để mpv vẽ đúng font, phải copy file thật vào đây).

    FIX: trước đây dùng os.system() không kiểm tra lỗi -> nếu hệ điều hành đang ở
    chế độ khoá/đóng băng (overlay read-only, xem lock-system.sh) thì lệnh copy sẽ
    ÂM THẦM THẤT BẠI: font vẫn hiện trong danh sách chọn trên web (vì danh sách đó
    chỉ đọc tên file trên USB) nhưng mpv sẽ không có font thật để dùng, tự động
    fallback về font mặc định mà không báo lỗi gì. Giờ kiểm tra và ghi log rõ ràng.
    """
    usb_fonts = os.path.join(full_path, "Fonts")
    if not os.path.exists(usb_fonts):
        return
    dest_dir = os.path.join(os.path.expanduser("~"), ".config", "mpv", "fonts")
    try:
        os.makedirs(dest_dir, exist_ok=True)
    except OSError as e:
        logger.error(f"Khong the tao thu muc font mpv (he thong co the dang o che do READ-ONLY/dong bang): {e}")
        return
    copied, failed = 0, 0
    for fname in os.listdir(usb_fonts):
        if not fname.lower().endswith((".ttf", ".otf")):
            continue
        src = os.path.join(usb_fonts, fname)
        dst = os.path.join(dest_dir, fname)
        try:
            # Chỉ copy khi file mới hoặc khác kích thước, tránh ghi ổ đĩa liên tục mỗi lần quét.
            if os.path.exists(dst) and os.path.getsize(dst) == os.path.getsize(src):
                continue
            shutil.copy2(src, dst)
            copied += 1
        except OSError as e:
            failed += 1
            logger.error(f"Loi copy font '{fname}' vao mpv (co the do he thong dang khoa/read-only): {e}")
    if copied:
        logger.info(f"Da cai {copied} font tu USB vao mpv.")
    if failed:
        logger.error(f"{failed} font copy that bai — kiem tra 'mount | grep \" / \"', neu thay 'overlay' thi chay unlock-system.sh roi reboot truoc khi cam USB font.")

_cached_usb_path = None

VIDEO_EXTENSIONS = (".mp4", ".mkv", ".avi", ".mov", ".ts")
IMAGE_EXTENSIONS = (".jpg", ".jpeg", ".png", ".webp", ".bmp")

def find_usb_path(force_remount=False):
    """Tìm USB đang chứa video/font.

    FIX BUG: trước đây hàm này LUÔN gọi mount_usbs() (umount + mount lại toàn bộ USB)
    mỗi lần được gọi — kể cả khi chỉ để liệt kê tên font cho trang web (get_available_fonts()
    gọi hàm này mỗi lần trang web load). Việc unmount/remount liên tục trong lúc video
    đang phát từ chính USB đó gây tranh chấp I/O -> giật hình. Giờ chỉ remount thật sự khi
    force_remount=True (lúc khởi động app hoặc bấm nút "USB" trên kiosk) hoặc khi chưa từng
    tìm thấy USB nào — còn lại tái sử dụng đường dẫn USB đã biết mà không đụng vào mount.
    """
    global _cached_usb_path

    def _scan_existing():
        for base in ["/media", "/mnt"]:
            if not os.path.exists(base): continue
            for d in os.listdir(base):
                full_path = os.path.join(base, d)
                if os.path.ismount(full_path) or "usb" in full_path.lower():
                    for root, dirs, files in os.walk(full_path):
                        if root[len(full_path):].count(os.sep) > 2: dirs.clear(); continue
                        if any(c.lower() in [d_name.lower() for d_name in dirs] for c in CATEGORIES):
                            return full_path
        return None

    if not force_remount and _cached_usb_path and os.path.ismount(_cached_usb_path):
        return _cached_usb_path

    if not force_remount:
        found = _scan_existing()
        if found:
            _cached_usb_path = found
            return found

    mount_usbs()
    found = _scan_existing()
    if found:
        _install_fonts_from_usb(found)
        _cached_usb_path = found
        return found
    _cached_usb_path = None
    return None

def get_media_files_from_folder(usb_path, category, include_images=False):
    if not usb_path: return []
    target_dir = None
    for root, dirs, files in os.walk(usb_path):
        for d in dirs:
            if d.lower() == category.lower():
                target_dir = os.path.join(root, d); break
        if target_dir: break
    if not target_dir: return []
    exts = VIDEO_EXTENSIONS + IMAGE_EXTENSIONS if include_images else VIDEO_EXTENSIONS
    return sorted([os.path.join(target_dir, f) for f in os.listdir(target_dir) if f.lower().endswith(exts)])

def get_videos_from_folder(usb_path, category):
    return get_media_files_from_folder(usb_path, category)
