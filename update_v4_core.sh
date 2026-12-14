#!/bin/bash
set -e
echo ">> Bat dau cap nhat Core V4..."

# 1. Tao file config.py
cat << 'PYEOF' > /home/congtuan2011/led-video-kiosk/src/config.py
import os

BASE_DIR = "/home/congtuan2011/led-video-kiosk"
ASSETS_DIR = os.path.join(BASE_DIR, "assets")

MPV_SOCKET = "/tmp/mpv.sock"
BG_IMAGE = os.path.join(ASSETS_DIR, "background.jpg")
LOG_FILE = os.path.join(BASE_DIR, "kiosk_error.log")
PYEOF

# 2. Tao file usb_scan.py (Toi uu, bo os.walk, mount thong minh)
cat << 'PYEOF' > /home/congtuan2011/led-video-kiosk/src/usb_scan.py
import os
import subprocess
import logging

logger = logging.getLogger(__name__)
CATEGORIES = ["DJ", "Bolero", "AnhCuoi", "HieuUng"]

def mount_usbs():
    try:
        # Tim cac phan vung sdX chua duoc mount
        lsblk_out = subprocess.check_output(["lsblk", "-rno", "NAME,MOUNTPOINT"]).decode()
        usb_count = 0
        for line in lsblk_out.strip().split('\n'):
            parts = line.split()
            if len(parts) >= 1:
                dev = parts[0]
                # Neu la the/USB ngoai (sdX) va chua co mountpoint
                if dev.startswith("sd") and any(c.isdigit() for c in dev) and len(parts) == 1:
                    mount_dir = f"/media/kiosk_usb_{usb_count}"
                    os.makedirs(mount_dir, exist_ok=True)
                    try:
                        subprocess.run(["sudo", "mount", f"/dev/{dev}", mount_dir], check=True, stderr=subprocess.DEVNULL)
                        usb_count += 1
                    except subprocess.CalledProcessError:
                        pass
    except Exception as e:
        logger.error(f"Loi mount USB: {e}")

def find_usb_path():
    mount_usbs()
    search_dirs = ["/media", "/mnt"]
    for base in search_dirs:
        if not os.path.exists(base): continue
        for d in os.listdir(base):
            full_path = os.path.join(base, d)
            if os.path.ismount(full_path) or full_path.startswith("/media/kiosk_usb"):
                # Kiem tra nhanh xem co thu muc danh muc khong
                for cat in CATEGORIES:
                    if os.path.isdir(os.path.join(full_path, cat)):
                        return full_path
    return None

def get_videos_from_folder(usb_path, category):
    if not usb_path: return []
    cat_dir = os.path.join(usb_path, category)
    if not os.path.isdir(cat_dir): return []
    
    exts = (".mp4", ".mkv", ".avi", ".mov", ".ts")
    videos = []
    try:
        for f in sorted(os.listdir(cat_dir)):
            if f.lower().endswith(exts):
                videos.append(os.path.join(cat_dir, f))
    except Exception as e:
        logger.error(f"Loi doc thu muc {cat_dir}: {e}")
    return videos
PYEOF

# 3. Tao file mpv_backend.py (Chay 1 instance duy nhat, dung IPC Loadfile)
cat << 'PYEOF' > /home/congtuan2011/led-video-kiosk/src/mpv_backend.py
import os
import json
import socket
import subprocess
import time
import logging
from config import MPV_SOCKET, BG_IMAGE

logger = logging.getLogger(__name__)

class MPVBackend:
    def __init__(self):
        self.process = None
        self.start_mpv()

    def start_mpv(self):
        # Neu mpv dang chay thi khong tao them
        if self.process is not None and self.process.poll() is None:
            return
            
        if os.path.exists(MPV_SOCKET):
            try: os.remove(MPV_SOCKET)
            except OSError: pass
            
        clean_env = os.environ.copy()
        clean_env.pop("DISPLAY", None)
        
        cmd = [
            "mpv",
            "--idle=yes",  # Quan trong: MPV khong tat khi het video
            "--fs", "--vo=drm", "--drm-connector=HDMI-A-1",
            "--ao=alsa", "--hwdec=auto-safe", "--no-osd-bar",
            f"--input-ipc-server={MPV_SOCKET}"
        ]
        try:
            self.process = subprocess.Popen(cmd, env=clean_env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            time.sleep(0.5) # Cho tao socket
            self.show_background()
        except Exception as e:
            logger.error(f"Loi khoi dong MPV: {e}")

    def send_cmd(self, cmd_list):
        if not os.path.exists(MPV_SOCKET): return None
        try:
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
                s.settimeout(0.2)
                s.connect(MPV_SOCKET)
                msg = json.dumps({"command": cmd_list}) + "\n"
                s.sendall(msg.encode("utf-8"))
                res = s.recv(4096)
                if res:
                    for line in res.decode("utf-8", errors="ignore").splitlines():
                        if "data" in line:
                            return json.loads(line).get("data")
        except socket.timeout:
            pass # Timeout bo qua
        except Exception as e:
            pass
        return None

    def play(self, videos, single_loop=False, scale_mode=0):
        self.start_mpv()
        if not videos: return False
        
        # Thiet lap Scale
        if scale_mode == 0:
            self.send_cmd(["set_property", "keepaspect", "yes"])
            self.send_cmd(["set_property", "panscan", 0.0])
        elif scale_mode == 1:
            self.send_cmd(["set_property", "keepaspect", "no"])
            self.send_cmd(["set_property", "panscan", 0.0])
        elif scale_mode == 2:
            self.send_cmd(["set_property", "keepaspect", "yes"])
            self.send_cmd(["set_property", "panscan", 1.0])

        # Thiet lap Loop
        self.set_loop_mode(single_loop)

        # Nap danh sach file truc tiep vao MPV dang chay
        self.send_cmd(["loadfile", videos[0], "replace"])
        for v in videos[1:]:
            self.send_cmd(["loadfile", v, "append"])
        return True

    def set_loop_mode(self, single_loop):
        loop_file = "inf" if single_loop else "no"
        loop_playlist = "inf" if not single_loop else "no"
        self.send_cmd(["set_property", "loop-file", loop_file])
        self.send_cmd(["set_property", "loop-playlist", loop_playlist])

    def show_background(self):
        self.start_mpv()
        self.send_cmd(["set_property", "loop-file", "inf"])
        self.send_cmd(["set_property", "loop-playlist", "no"])
        self.send_cmd(["loadfile", BG_IMAGE, "replace"])

    def stop(self):
        self.show_background()

    def play_specific_index(self, index):
        self.send_cmd(["set_property", "playlist-pos", index])
PYEOF

# 4. Tao file gui.py (Sua loi Threading, Cache USB)
cat << 'PYEOF' > /home/congtuan2011/led-video-kiosk/src/gui.py
import os
import tkinter as tk
import time
import logging
from usb_scan import find_usb_path, get_videos_from_folder
from mpv_backend import MPVBackend
from config import LOG_FILE

logging.basicConfig(filename=LOG_FILE, level=logging.INFO, format='%(asctime)s - %(levelname)s - %(message)s')

class HMIApp:
    def __init__(self, root):
        self.root = root
        self.root.title("HMI Controller V4")
        self.root.geometry("480x320")
        self.root.configure(bg="#0f172a")
        self.root.attributes('-fullscreen', True)
        self.root.config(cursor="none")

        self.player = MPVBackend()
        self.current_usb_path = None
        self.current_folder = "DJ"
        self.current_videos_list = []
        self.is_paused = False
        self.is_single_loop = False
        self.scale_mode = 0

        self.setup_ui()
        
        # Dung Tkinter after() thay vi Threading doc hai
        self.root.after(500, self.update_info_loop)
        self.root.after(1000, self.auto_start)

    def setup_ui(self):
        self.lbl_status = tk.Label(self.root, text="HMI V4 SAN SANG", font=("Arial", 10, "bold"), bg="#1e293b", fg="#00ff00")
        self.lbl_status.pack(fill=tk.X, side=tk.TOP)

        frame_btn = tk.Frame(self.root, bg="#0f172a")
        frame_btn.pack(fill=tk.X, padx=4, pady=2)

        btn_specs = [
            ("DJ", "#dc2626", lambda: self.play_category("DJ")),
            ("BOLERO", "#0284c7", lambda: self.play_category("Bolero")),
            ("ẢNH CƯỚI", "#db2777", lambda: self.play_category("AnhCuoi")),
            ("HIỆU ỨNG", "#7c3aed", lambda: self.play_category("HieuUng"))
        ]

        for text, color, cmd in btn_specs:
            btn = tk.Button(frame_btn, text=text, font=("Arial", 11, "bold"), bg=color, fg="white",
                            activebackground="#334155", activeforeground="white", height=2, command=cmd)
            btn.pack(side=tk.LEFT, expand=True, fill=tk.X, padx=2)

        frame_ctrl = tk.Frame(self.root, bg="#0f172a")
        frame_ctrl.pack(fill=tk.X, padx=2, pady=2)

        btn_prev = tk.Button(frame_ctrl, text="<<", font=("Arial", 9, "bold"), bg="#0284c7", fg="white", command=self.prev_track)
        btn_prev.pack(side=tk.LEFT, expand=True, fill=tk.X, padx=1)

        self.btn_loop = tk.Button(frame_ctrl, text="LẶP: DS", font=("Arial", 8, "bold"), bg="#2563eb", fg="white", command=self.toggle_loop_mode)
        self.btn_loop.pack(side=tk.LEFT, expand=True, fill=tk.X, padx=1)

        self.btn_pause = tk.Button(frame_ctrl, text="PAUSE", font=("Arial", 8, "bold"), bg="#eab308", fg="black", command=self.toggle_pause)
        self.btn_pause.pack(side=tk.LEFT, expand=True, fill=tk.X, padx=1)

        btn_stop = tk.Button(frame_ctrl, text="STOP", font=("Arial", 8, "bold"), bg="#ef4444", fg="white", command=self.stop)
        btn_stop.pack(side=tk.LEFT, expand=True, fill=tk.X, padx=1)

        btn_next = tk.Button(frame_ctrl, text=">>", font=("Arial", 9, "bold"), bg="#0284c7", fg="white", command=self.next_track)
        btn_next.pack(side=tk.LEFT, expand=True, fill=tk.X, padx=1)

        btn_mount = tk.Button(frame_ctrl, text="USB", font=("Arial", 9, "bold"), bg="#16a34a", fg="white", command=self.reload_usb)
        btn_mount.pack(side=tk.LEFT, expand=True, fill=tk.X, padx=1)

        frame_info = tk.Frame(self.root, bg="#1e293b", padx=6, pady=2)
        frame_info.pack(fill=tk.X, padx=4, pady=2)

        self.lbl_now_playing = tk.Label(frame_info, text="Đang phát: Chưa chọn", font=("Arial", 9, "bold"), bg="#1e293b", fg="#f59e0b", anchor="w")
        self.lbl_now_playing.pack(side=tk.LEFT, expand=True, fill=tk.X)

        self.lbl_time = tk.Label(frame_info, text="00:00 / 00:00", font=("Arial", 10, "bold"), bg="#1e293b", fg="#00ff00")
        self.lbl_time.pack(side=tk.RIGHT)

        frame_list = tk.Frame(self.root, bg="#0f172a")
        frame_list.pack(expand=True, fill=tk.BOTH, padx=4, pady=2)

        scrollbar = tk.Scrollbar(frame_list)
        scrollbar.pack(side=tk.RIGHT, fill=tk.Y)

        self.listbox = tk.Listbox(
            frame_list, font=("Arial", 9), bg="#1e293b", fg="white",
            selectbackground="#0284c7", selectforeground="white", yscrollcommand=scrollbar.set
        )
        self.listbox.pack(side=tk.LEFT, expand=True, fill=tk.BOTH)
        scrollbar.config(command=self.listbox.yview)
        self.listbox.bind('<<ListboxSelect>>', self.on_listbox_select)

        self.btn_scale = tk.Button(self.root, text="SIZE: GỐC", font=("Arial", 8, "bold"), bg="#8b5cf6", fg="white", command=self.toggle_scale, padx=4, pady=2)
        self.btn_scale.place(relx=1.0, rely=1.0, anchor="se", x=-25, y=-5)

    def on_listbox_select(self, event):
        selection = self.listbox.curselection()
        if not selection: return
        index = selection[0]
        if self.is_paused: self.toggle_pause()
        self.player.play_specific_index(index)

    def auto_start(self):
        self.current_usb_path = find_usb_path()
        if self.current_usb_path:
            self.play_category("DJ")
        else:
            self.lbl_status.config(text="CẢNH BÁO: CHƯA CẮM USB!", fg="red")
            self.player.show_background()

    def toggle_scale(self):
        self.scale_mode = (self.scale_mode + 1) % 3
        if self.scale_mode == 0:
            self.btn_scale.config(text="SIZE: GỐC", bg="#8b5cf6")
            self.player.send_cmd(["set_property", "keepaspect", "yes"])
            self.player.send_cmd(["set_property", "panscan", 0.0])
        elif self.scale_mode == 1:
            self.btn_scale.config(text="SIZE: TRÀN", bg="#d946ef")
            self.player.send_cmd(["set_property", "keepaspect", "no"])
            self.player.send_cmd(["set_property", "panscan", 0.0])
        elif self.scale_mode == 2:
            self.btn_scale.config(text="SIZE: ZOOM", bg="#0ea5e9")
            self.player.send_cmd(["set_property", "keepaspect", "yes"])
            self.player.send_cmd(["set_property", "panscan", 1.0])

    def next_track(self):
        self.player.send_cmd(["playlist-next"])

    def prev_track(self):
        self.player.send_cmd(["playlist-prev"])

    def reload_usb(self):
        self.lbl_status.config(text="ĐANG QUET USB...", fg="#eab308")
        self.root.update()
        
        # Xoa cache va tim lai
        self.current_usb_path = find_usb_path()
        if self.current_usb_path:
            self.lbl_status.config(text="ĐÃ NẠP USB THÀNH CÔNG!", fg="#00ff00")
            self.play_category(self.current_folder)
        else:
            self.lbl_status.config(text="LỖI: KHÔNG TÌM THẤY USB!", fg="red")
            self.player.show_background()

    def toggle_loop_mode(self):
        self.is_single_loop = not self.is_single_loop
        if self.is_single_loop:
            self.btn_loop.config(text="LẶP: 1 B", bg="#a855f7")
        else:
            self.btn_loop.config(text="LẶP: DS", bg="#2563eb")
        self.player.set_loop_mode(self.is_single_loop)

    def play_category(self, cat):
        if not self.current_usb_path:
            self.current_usb_path = find_usb_path()
            
        videos = get_videos_from_folder(self.current_usb_path, cat)
        if not videos:
            self.lbl_status.config(text=f"KHÔNG CÓ VIDEO TRONG: '{cat}'", fg="red")
            self.player.show_background()
            return

        self.current_folder = cat
        self.current_videos_list = videos
        self.is_paused = False
        self.btn_pause.config(text="PAUSE", bg="#eab308", fg="black")

        self.listbox.delete(0, tk.END)
        for v in videos:
            self.listbox.insert(tk.END, os.path.basename(v))

        if self.player.play(videos, single_loop=self.is_single_loop, scale_mode=self.scale_mode):
            self.lbl_status.config(text=f"ĐANG PHÁT: {cat} ({len(videos)} video)", fg="#00ff00")

    def stop(self):
        self.player.stop()
        self.is_paused = False
        self.btn_pause.config(text="PAUSE", bg="#eab308", fg="black")
        self.listbox.delete(0, tk.END)
        self.lbl_status.config(text="ĐÃ DỪNG PHÁT VIDEO", fg="#94a3b8")
        self.lbl_time.config(text="00:00 / 00:00")
        self.lbl_now_playing.config(text="Đang phát: Không có")

    def toggle_pause(self):
        self.is_paused = not self.is_paused
        self.player.send_cmd(["set_property", "pause", self.is_paused])
        if self.is_paused:
            self.btn_pause.config(text="PLAY", bg="#22c55e", fg="white")
            self.lbl_status.config(text="ĐANG TẠM DỪNG", fg="#eab308")
        else:
            self.btn_pause.config(text="PAUSE", bg="#eab308", fg="black")
            self.lbl_status.config(text=f"ĐANG PHÁT: {self.current_folder}", fg="#00ff00")

    def format_time(self, seconds):
        if seconds is None: return "00:00"
        try:
            seconds = int(float(seconds))
            m, s = divmod(seconds, 60)
            h, m = divmod(m, 60)
            return f"{h:02d}:{m:02d}:{s:02d}" if h > 0 else f"{m:02d}:{s:02d}"
        except Exception:
            return "00:00"

    def update_info_loop(self):
        try:
            if self.player.process is not None and not self.is_paused:
                pos = self.player.send_cmd(["get_property", "time-pos"])
                dur = self.player.send_cmd(["get_property", "duration"])
                media_title = self.player.send_cmd(["get_property", "media-title"])

                if pos is not None and dur is not None:
                    self.lbl_time.config(text=f"{self.format_time(pos)} / {self.format_time(dur)}")
                if media_title:
                    self.lbl_now_playing.config(text=f"Đang phát: {media_title}")
        except Exception as e:
            logging.error(f"Loi cap nhat UI: {e}")
        finally:
            # Tiep tuc goi lai ham nay sau 500ms (Chuan Tkinter)
            self.root.after(500, self.update_info_loop)

if __name__ == "__main__":
    root = tk.Tk()
    app = HMIApp(root)
    root.mainloop()
PYEOF

chmod +x /home/congtuan2011/led-video-kiosk/update_v4_core.sh
echo ">> Xong. Chuan bi reset dich vu..."
sudo systemctl restart videoplayer-gui.service
