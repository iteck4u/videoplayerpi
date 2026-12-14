import os, json, socket, subprocess, time, logging, threading
from config import MPV_SOCKET, BG_IMAGE, ASSETS_DIR, BASE_DIR
logger = logging.getLogger(__name__)

class MPVBackend:
    def __init__(self):
        self.process = None
        self._sock = None
        self._sock_lock = threading.Lock()
        self.start_mpv()

    def start_mpv(self):
        if self.process is not None and self.process.poll() is None: return
        self._close_socket()
        if os.path.exists(MPV_SOCKET):
            try: os.remove(MPV_SOCKET)
            except OSError: pass
        clean_env = os.environ.copy()
        clean_env.pop("DISPLAY", None)
        
        lua_script = os.path.join(ASSETS_DIR, "marquee.lua")
        mpv_log = os.path.join(BASE_DIR, "mpv_debug.log")
        cmd = [
            "mpv", "--idle=yes", "--fs", "--vo=drm", "--drm-connector=HDMI-A-1",
            "--ao=alsa", "--hwdec=auto-safe", "--no-osd-bar", "--image-display-duration=10",
            f"--script={lua_script}",
            f"--input-ipc-server={MPV_SOCKET}",
            f"--log-file={mpv_log}",   # FIX: trước đây stderr bị DEVNULL nuốt hết, không cách nào
                                        # thấy lỗi lua/mpv khi có sự cố. Giờ mpv tự ghi log riêng ra
                                        # file này (bao gồm cả lỗi script "VJ Text: ...") để chẩn
                                        # đoán khi chữ VJ hoặc phát video có vấn đề.
        ]
        try:
            self.process = subprocess.Popen(cmd, env=clean_env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            time.sleep(0.5)
            self.show_background()
        except Exception:
            logger.exception("Failed to start MPV process.")

    def maintain(self):
        if self.process is None or self.process.poll() is not None:
            self.start_mpv()

    def _close_socket(self):
        self._buf = b""
        if self._sock is not None:
            try: self._sock.close()
            except OSError: pass
            self._sock = None

    def _get_socket(self):
        # FIX: trước đây mở/đóng 1 socket UNIX mới cho MỖI lệnh gửi tới mpv (update_info_loop
        # gọi 4 lệnh mỗi 500ms -> ~8 kết nối/giây). Ngoài tốn tài nguyên, mpv tự ghi log
        # "Client connected/disconnected" cho mỗi kết nối, làm mpv_debug.log ngập rác chỉ
        # trong vài chục giây, che mất các dòng log lỗi thật sự cần để chẩn đoán sự cố.
        # Giờ dùng lại 1 kết nối bền, chỉ mở lại khi kết nối cũ chết hoặc chưa từng mở.
        if self._sock is not None:
            return self._sock
        if not os.path.exists(MPV_SOCKET):
            return None
        try:
            s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            s.settimeout(0.3)
            s.connect(MPV_SOCKET)
            self._sock = s
            return s
        except OSError:
            return None

    def send_cmd(self, cmd_list, timeout=0.3):
        # FIX BUG: trước đây đọc recv(4096) MỘT lần rồi lấy dòng đầu tiên có "data". Vì giữ 1 kết
        # nối bền, mpv còn đẩy event (file-loaded, playback-restart...) vào cùng socket, và nếu 1
        # lệnh trước bị timeout thì câu trả lời muộn của nó nằm lại trong buffer -> lệnh sau đọc
        # nhầm câu trả lời của lệnh trước (vd "duration" nhận giá trị của "time-pos", "playlist-pos"
        # nhận tên file...). Giờ mỗi lệnh gắn request_id riêng và chỉ nhận đúng dòng trả lời có
        # request_id đó; event và trả lời cũ bị bỏ qua.
        with self._sock_lock:
            s = self._get_socket()
            if s is None:
                return None
            self._req_id = (getattr(self, "_req_id", 0) + 1) % 1000000
            req_id = self._req_id
            try:
                msg = json.dumps({"command": cmd_list, "request_id": req_id}) + "\n"
                s.sendall(msg.encode("utf-8"))
                deadline = time.monotonic() + timeout
                buf = getattr(self, "_buf", b"")
                while True:
                    while b"\n" in buf:
                        line, buf = buf.split(b"\n", 1)
                        try:
                            obj = json.loads(line.decode("utf-8", errors="ignore"))
                        except ValueError:
                            continue
                        if isinstance(obj, dict) and obj.get("request_id") == req_id:
                            self._buf = buf
                            return obj.get("data") if obj.get("error") == "success" else None
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        raise socket.timeout()
                    s.settimeout(remaining)
                    chunk = s.recv(65536)
                    if not chunk:
                        raise OSError("mpv closed IPC socket")
                    buf += chunk
            except OSError:
                # Kết nối chết hoặc quá giờ -> đóng hẳn để câu trả lời muộn không lẫn vào lệnh sau.
                self._close_socket()
            return None

    def play(self, videos, single_loop=False, scale_mode=0):
        self.start_mpv()
        if not videos: return False
        
        modes = [("yes", 0.0), ("no", 0.0), ("yes", 1.0)]
        keepaspect, panscan = modes[scale_mode]
        self.send_cmd(["set_property", "keepaspect", keepaspect])
        self.send_cmd(["set_property", "panscan", panscan])
        
        self.set_loop_mode(single_loop)
        self.send_cmd(["loadfile", videos[0], "replace"])
        for v in videos[1:]: self.send_cmd(["loadfile", v, "append"])
        return True

    def set_loop_mode(self, single_loop):
        self.send_cmd(["set_property", "loop-file", "inf" if single_loop else "no"])
        self.send_cmd(["set_property", "loop-playlist", "no" if single_loop else "inf"])

    def show_background(self):
        self.start_mpv()
        if os.path.exists(BG_IMAGE):
            self.send_cmd(["set_property", "loop-file", "inf"])
            self.send_cmd(["set_property", "loop-playlist", "no"])
            self.send_cmd(["loadfile", BG_IMAGE, "replace"])

    def stop(self): self.show_background()
    def play_specific_index(self, index): self.send_cmd(["set_property", "playlist-pos", index])
