# Handoff: sửa "màn dọc ra LED không full" + làm lại HMI cảm ứng

Nhánh: `fix/portrait-led-full` (main không đụng tới). Chưa chạy trên Pi thật.
Không đổi số phiên bản (APP_VERSION vẫn 2.0).

## 1. Nguyên nhân LED không full

`assets/marquee.lua` dựng bộ lọc ffmpeg cho chế độ Màn dọc / PIP:

- Màn dọc cũ: `scale=608:1080,...,crop=608:1080,scale=1920:1080`
- PIP cũ: `scale=W:H,pad=1920:1080:X:Y`

Bộ lọc `scale` của ffmpeg khi kéo giãn không đều **tự gán lại tỉ lệ điểm ảnh (SAR)** để giữ
tỉ lệ hiển thị cũ. Frame ra đúng 1920×1080 nhưng mang SAR 608/1920, nên mpv (keepaspect=yes,
SIZE: GỐC) vẫn vẽ nó thành khung dọc 9:16 nhỏ ở giữa, hai bên đen. Processor nhận HDMI chỉ có
khoảng 1/3 giữa là hình -> LED không full. PIP bị y hệt (khung bị bóp lại theo một chiều).

Đo bằng mpv 0.37 trên máy dev (thuộc tính `video-out-params/dw×dh` = kích thước mpv thực sự vẽ):

| Nguồn / chế độ | Bản cũ | Bản mới |
|---|---|---|
| video dọc 1080×1920, Màn dọc | 1920×3410 (bị thu thành dải giữa) | 1920×1080 |
| video ngang, PIP 800×1080 | 4608×1080 | 1920×1080 |
| video quay điện thoại (cờ xoay 90°), Màn dọc | 1080×6063, crop sai dải | 1920×1080, xoay đúng |

## 2. Thay đổi

### assets/marquee.lua
- Mọi chuỗi lọc kết thúc bằng `setsar=1` -> frame ra luôn là 1920×1080 điểm vuông.
- Chế độ `portrait_crop` (trên giao diện: "Theo tỉ lệ màn LED") lấy tỉ lệ từ
  `portrait_rw : portrait_rh` trong `led_mapping.json` (mặc định 9:16 như cũ). Cắt giữa nguồn
  đúng tỉ lệ đó rồi kéo ra 1920×1080; processor co lại theo màn thật nên hình không méo.
  Ví dụ 2:3 -> vùng cắt 720×1080; 3:2,5 -> 1296×1080. Tỉ lệ rộng hơn 16:9 bị kẹp về 16:9.
- Video có cờ xoay (quay dọc bằng điện thoại): mpv chỉ xoay SAU bộ lọc của mình (vo=drm không
  tự xoay), nên trước đây cắt nhầm. Giờ tự `transpose` trong bộ lọc và đặt `video-rotate=no`
  khi đang mapping; chế độ Tràn viền trả lại `video-rotate=0` (mpv tự xoay như thường).
- PIP giờ theo nút SIZE trong vùng W×H: GỐC = vừa khung (viền đen), TRÀN = kéo giãn,
  ZOOM = cắt viền lấp đầy. (Trước đây luôn kéo giãn.)
- Bộ lọc đặt ở hook `on_preloaded` (trước khung hình đầu), không còn chớp sai khung 0,1 giây
  đầu mỗi clip và không dựng lại chuỗi lọc lần hai.

### src/mpv_backend.py, src/gui.py (`send_mpv_cmd`)
- IPC với mpv gắn `request_id` và chỉ nhận đúng dòng trả lời của lệnh đó. Trước đây đọc 1 lần
  recv rồi lấy dòng đầu có "data", nên event của mpv hoặc trả lời muộn của lệnh trước bị đọc
  nhầm (thời gian, vị trí bài, tên bài có lúc nhảy lung tung).

### src/gui.py — trang web
- Ô tỉ lệ Rộng : Cao có nút − / + (bước 0,5), nút nhanh 2×3, 3×4, 9:16, 1×2, Vuông, dòng xem
  trước vùng cắt. Nhận cả số lẻ có dấu phẩy (2,5).
- Field mới lưu: `portrait_rw`, `portrait_rh`.

### src/gui.py — HMI cảm ứng 480×320 (class HMIApp viết lại)
- Thanh trạng thái đổi màu: xanh đang phát, vàng tạm dừng, xám dừng, đỏ lỗi.
- 4 mục phát to; mục đang phát sáng màu, mục khác tối.
- Tên bài kèm số thứ tự (2/15), thời gian to, thanh tua dày dễ kéo.
- Hàng điều khiển to: ◀◀ | PAUSE/PLAY | STOP | ▶▶.
- Hàng chế độ: MÀN (mở bảng chọn Tràn viền / PIP / Theo tỉ lệ LED + chỉnh tỉ lệ bằng − / +),
  SIZE, CHỮ bật/tắt, LẶP, USB.
- Bấm − / + liên tục chỉ ghi file 1 lần sau khi ngừng bấm nửa giây.
- Nút trên HMI tự cập nhật khi đổi cấu hình từ web (khoảng 2 giây).
- PAUSE đồng bộ theo trạng thái thật của mpv.
- Cài đặt: Khởi động lại / Tắt máy hỏi xác nhận bằng hộp thoại nút to (trước đây chạm là tắt luôn).
- Bật Wi-Fi dự phòng xong tự bung màn QR: (1) QR vào Wi-Fi, (2) QR mở trang chỉnh
  http://<IP card Wi-Fi>:8080. Lấy IP của chính card Wi-Fi, không lấy IP cổng dây.
- Nút "QR trang chỉnh" trong Cài đặt: QR mở trang web khi máy đang có mạng; chưa có mạng thì
  hiện nút bật Wi-Fi dự phòng ngay tại đó.
- Lỗi bật Wi-Fi hiện bằng hộp thoại to thay cho messagebox nhỏ.
- Bảng MÀN có nút "CHỮ VJ: TỰ BÙ THEO TỈ LỆ LED / CHỈNH TAY" (field `text_auto_fit`).

### Chữ VJ tự bù theo tỉ lệ LED (assets/marquee.lua + web tab Chữ VJ)
- Ở chế độ "Theo tỉ lệ màn LED", processor co khung 1920×1080 về màn thật nên chữ bị bóp ngang.
  Bật `text_auto_fit` (mặc định bật) thì chữ tự giãn ngang 1920/(1080 × R/C): 2:3 → 267%,
  3:2,5 → 148%. "Tỉ lệ Ngang/Dọc" của chữ vẫn nhân thêm để tinh chỉnh.
- Tắt thì chỉnh tay như cũ. Chế độ Tràn viền / PIP không bị ảnh hưởng.
- Đã kiểm bằng mpv: hệ số ra đúng 267% / 148% / 100% (tắt) / 100% (chế độ khác).

### src/qrcodegen.py (mới)
- Thư viện tạo QR thuần Python của Project Nayuki (giấy phép MIT), chép nguyên vào repo để Pi
  không cần cài thêm gói. Cần Python 3.9 trở lên. QR đã quét thử bằng zbarimg ra đúng nội dung.

### Chữ VJ: 5 tính năng mới (src/gui.py + assets/marquee.lua)
- Python ghép sẵn chữ cuối cùng vào JSON để Lua chỉ việc vẽ: `ass` (hiệu ứng cũ), `display_text`
  (lượn sóng, gõ chữ), `text_lines` = [{t, fs, c}] (chase, giải mã). Hàm `compose_text_fields(cfg)`.
- **Chase sáng từng chữ** (`effect: "chase"`, `chase_width` 1–8): vệt sáng chạy qua, chữ còn lại mờ.
  Gộp luôn kiểu "quét sáng" (vệt rộng).
- **Giải mã chữ** (`effect: "decode"`): ký tự ngẫu nhiên khoá dần trái sang phải. Luôn hiện thì
  giải mã xong giữ 3 giây rồi lặp; chế độ bấm tay thì giải mã 1 lần khi bấm VÀO.
- **Vào – giữ – ra** (`show_mode: always|manual`, `text_live: in|out`): HMI bấm VÀO (hiện dần +
  trồi lên 0,6 s) / RA (mờ 0,4 s). Lúc đứng yên không vẽ lại.
- **Tiêu đề + tên (2 hàng chỉnh riêng)** (`layout: title_name`, `title_text`, `title_rows`): hàng 1 là
  tiêu đề, hàng 2 là tên (ô Nội dung hoặc tên đang chọn trong danh sách). Mỗi hàng trong `title_rows`
  có `font`, `size`, `color`, `sx`/`sy` (%), `ox`/`oy` (px), `effect` và `border` ("" = theo kiểu chung).
  HMI: chạm ô HIỆU ỨNG / KIỂU VIỀN đổi Chung → Hàng 1 → Hàng 2 (lệnh `text_ef_tgt` / `text_bd_tgt`), ◀ ▶ đổi
  của hàng đang chọn, có cả THEO CHUNG.
  Python dựng `rows` (mỗi hàng 1 chuỗi ass riêng); marquee.lua `draw_rows` vẽ từng hàng bằng
  `render_effect` với hiệu ứng và bộ đếm thời gian riêng, xếp 2 hàng quanh điểm neo theo vị trí chung.
  `sub_text`, `title_size_pct`, `title_color` cũ không còn trên web, chỉ dùng làm mặc định khi chưa có
  `title_rows`.
- **Danh sách tên** (`list_enabled`, `text_list` tối đa 60 dòng, `list_index`): HMI bấm TIẾP / LÙI.
  Tự chuyển tên (`list_auto: on|off`, `list_auto_sec` theo mốc 5, 8, 10, 15, 20, 30, 45, 60 giây): vòng `list_auto_loop` trong gui.py
  mỗi giây đọc cấu hình, đủ giây thì sang tên kế (vòng lại tên đầu), chỉ ghi file đang chạy, không
  ghi USB. Dừng khi chữ tắt, đang RA, danh sách dưới 2 tên hoặc bố cục Phông cưới. HMI có nút AUTO
  (mỗi lần bấm sang mốc kế: Tắt → 5 → … → 60 giây → Tắt), web điều khiển có nút "Tự chuyển tên" (lệnh `text_auto`, cùng cách bấm).
  Web lưu giữ nguyên `list_index`, `text_live` (chỉ HMI đổi), tự kẹp index khi danh sách ngắn lại.
- Hiệu ứng nặng (lượn sóng, zoom, nảy, rung) vẽ tối đa ~30 lần/giây thay vì ~60 để nhẹ Pi 4.
- Đã kiểm bằng mpv: chữ tĩnh chỉ vẽ 1 lần; chase ~7 lần/giây; giải mã chỉ vẽ lại lúc đang giải mã.

### Giao diện màn cảm ứng v2.2 (HMI)
- Màn chính: danh sách bài bên trái có nút ▲▼ cuộn trang; bên phải 6 ô chức năng 2 dòng
  (MÀN LED, CỠ HÌNH, CHỮ VJ, LẶP, USB, ĐIỆN THOẠI = QR trang web) với vạch màu trạng thái.
- Mọi màn phụ dùng chung thanh tiêu đề (`_header`), bảng màu `HMI_*` và cửa sổ `_popup`.
- Nút CHỮ VJ mở bảng chữ: bật/tắt, cách hiện, VÀO / RA to, TIẾP / LÙI danh sách, ◀ hiệu ứng ▶.
- `activebackground` = màu nút: trên màn cảm ứng con trỏ nằm lại chỗ vừa chạm nên không dùng màu hover.

### Trang web làm lại
- 4 tab: Chữ VJ, Màn LED, Hệ thống, File USB. Mỗi phần là 1 thẻ đánh số; phần ít dùng
  (vị trí, vùng chữ, tải phông, reset) thu gọn, bấm tiêu đề để mở.
- Thanh Lưu cố định ở đáy. Màu viết thẳng (không dùng biến CSS) để chạy cả trình duyệt cũ.
- Giữ nguyên mọi id, tên field POST và JS cũ (`saveData`, `switchTab`, quản lý file).

### Căn cảm ứng (HMI > Cài đặt > ✛ Căn cảm ứng)
- Màn tft35a (ADS7846) qua X/evdev. Căn bằng thuộc tính X chuẩn "Coordinate Transformation
  Matrix" (evdev và libinput đều có), đặt bằng ctypes gọi thẳng libX11 + libXi (Pi không có lệnh
  `xinput`; libXi.so.6 có sẵn). Có lệnh `xinput` thì dùng làm dự phòng. Chạm 4 dấu + (10–12% từ mép), khớp
  ma trận affine bằng bình phương nhỏ nhất; sai số lớn hoặc ma trận vô lý thì bắt làm lại.
- Sau khi áp phải bấm GIỮ trong 15 giây, không bấm thì trả ma trận cũ; 30 giây không chạm
  ở màn dấu + cũng trả về. "Về mặc định" đặt ma trận đơn vị và xoá bản căn.
- Lưu ở key `touch_cal` {device, matrix} trong cấu hình, ghi kèm haituevent_config.json trên
  USB (phân vùng hệ thống khoá vẫn giữ). Áp lại ở `auto_start` và khi bấm USB. Lưu trên web
  giữ nguyên `touch_cal`.
- Không nhận ra màn cảm ứng thì hộp thoại liệt kê tên các thiết bị trỏ đang thấy để dò.

### Trang web: tab Điều khiển (mặc định khi mở web)
- `GET /api/remote` trả ảnh chụp trạng thái (bài đang phát, thời gian, thư mục, danh sách bài,
  chế độ LED, cỡ hình, lặp, âm lượng, chữ VJ, danh sách tên). `?k=` = files_key đã có thì bỏ
  danh sách bài để nhẹ. Trang hỏi mỗi giây khi đang mở tab này.
- `POST /api/remote` JSON {cmd, arg} với danh sách lệnh cố định `REMOTE_COMMANDS`; lệnh xếp vào
  hàng đợi, chạy trên luồng Tk qua `HMIApp.remote_pump` (120 ms), nên web và màn cảm ứng
  không chạy chồng nhau. Nút chữ VJ dùng chung `HMIApp.text_action`.
- Web server đổi sang `ThreadingHTTPServer` để trang điều khiển vẫn chạy khi đang tải video lên.

### Thêm 6 hiệu ứng chữ + cỡ viền chỉnh tay
- Hiệu ứng mới (marquee.lua, nhẹ cho Pi 4, không vẽ từng ký tự): `breathe` thở sáng (đổi
  \alpha theo bậc), `neon_flicker` neon chập chờn, `sweep` quét sáng (bản sao trắng cắt bằng
  \clip, 2 lớp chữ), `split_reveal` mở từ giữa (\clip; chế độ VÀO/RA thì mở 1 lần lúc VÀO),
  `flip` lật chữ (co bề ngang \fscx, không dùng xoay 3D vì méo phối cảnh), `glitch` nhiễu
  (chỉ 4 lớp trong ~0,2 giây mỗi lần giật). Các hiệu ứng đổi theo khung được giới hạn ~30 lần/giây
  như chase. `text_span()` ước lượng bề ngang chữ (0,62 × cỡ) để quét/mở khớp chữ.
- Kiểu viền mới: `outline_color` (màu viền `border_color`), `outline_shadow`, `soft_shadow`.
  `BORDER_STYLES` / `BORDER_NAMES` trong gui.py.
- `border_size` (-1 = theo kiểu, 0..20 px) ghi đè \bordN của kiểu viền, ở cả Python
  (`border_tag_for`) lẫn Lua (`border_size_tag`, kể cả viền thở / cầu vồng / kép / tương phản).
- Web tab Chữ VJ: Cỡ viền − / + và Màu viền. Web tab Điều khiển + bảng CHỮ VJ trên HMI: hàng
  Kiểu viền ◀ ▶ và Cỡ viền − +; lệnh `text_bd-/+`, `text_bs-/+`. Bảng HMI đang mở tự vẽ lại khi
  bấm từ web.

### Khoảng cách chữ + 4 kiểu chữ typo
- `letter_spacing` (−10..60 px, mặc định 0) thêm `\fsp` vào khối thẻ đầu của chuỗi ASS
  (`build_ass_string`), nên mọi hiệu ứng dùng chung. Lua: `letter_spacing()` cộng vào bước chữ của
  `char_pop` và vào `text_span()`.
- Web tab Chữ VJ: hàng Cỡ chữ + Khoảng cách chữ − / + (bước 2). Web tab Điều khiển: hàng
  KHOẢNG CÁCH CHỮ − +, lệnh `text_sp-/+`. HMI bảng CHỮ VJ: hàng Hiệu ứng ◀ ▶ + Cách chữ − +
  (ghi cùng lần với viền qua `save_border_later`, 400 ms). Tên hiệu ứng/viền dài tự thu cỡ chữ.
- Hiệu ứng mới: `tracking_in` giãn chữ khép vào (đổi \fsp + \alpha của cả dòng, chèn bằng
  `inject_after_header`), `stamp` đóng dấu (scale 320% → 100% nhanh dần, nảy nhẹ), `word_pop`
  từng từ bật (giãn dọc vượt cỡ rồi về, bề ngang từ giữ nguyên nên dòng không xô), `grow_up` chữ
  mọc lên (từng chữ \fscy 0 → 100). Hai cái sau dùng `build_char_event` (char_fn giờ nhận số từ và
  trả thêm thẻ riêng từng ký tự; `scale_values()` cho cỡ gốc). Tất cả chạy 1 lần rồi giữ 2,6 giây
  (`anim_phase`); chế độ VÀO/RA thì chạy 1 lần lúc bấm VÀO. Giới hạn ~30 lần/giây như chase.

### Sửa Lượn sóng (char_pop) xếp chữ sai
- Bản cũ đặt từng chữ cách đều 0,62 × cỡ chữ nên chữ thưa/lệch, gộp mọi dòng thành 1 dòng.
- Giờ `wave_layout()` đo vị trí từng chữ bằng chính libass (overlay ẩn `compute_bounds`, đo 1 lần
  khi đổi chữ/cỡ/khoảng cách/co giãn): bút chữ j = mép phải(đoạn đầu tới j) − mép phải(chữ j đứng
  riêng). Mỗi chữ 1 event chỉ chứa chữ đó, các dòng khác là `\h` giữ chỗ để dòng nào ở đúng
  dòng đó; neo trái cùng hàng dọc với \an. CPU đo trên máy thử ngang bản cũ (39% so với 42%).
  Bản thử vẽ nguyên dòng cho mỗi chữ thì đúng nhưng tốn gấp đôi CPU nên bỏ.
- mpv quá cũ không có `compute_bounds` thì tự quay về ước lượng 0,62 × cỡ (vẫn căn giữa đúng).

### Bố cục Phông cưới (mỗi dòng chỉnh riêng)
- Web > Nội dung > Bố cục: thêm "Phông cưới (từng dòng chỉnh riêng)". Chọn vào thì ẩn ô Nội dung chữ, hiện danh sách dòng.
- Mỗi dòng: chữ, phông (hoặc "Theo phông chung"), cỡ chữ px (−/+ bước 5, 10–300), màu; nút ↑ ↓ đổi chỗ, ✕ xoá, "+ Thêm dòng" (tối đa 8). Dòng trống bị bỏ qua.
- Config: `layout = "wedding"`, `wedding_lines = [{t, font, size, color}]` (lọc bởi `sanitize_wedding_lines`). Form web không gửi field này thì giữ bản đang lưu.
- `compose_text_lines` giờ trả `(chữ, cỡ px, màu, phông)`; bố cục cũ vẫn tính cỡ từ % như trước. Khi có dòng chọn phông riêng, `ass` ghi `\fn` cho từng dòng và `text_lines` có thêm `fn`.
- `marquee.lua`: `line_font_tag()` thêm `\fn` vào đầu mỗi dòng cho các hiệu ứng vẽ từng chữ (chase, giải mã, lượn sóng, từng từ bật, chữ mọc...). Lượn sóng đo chữ theo đúng phông của dòng.
- Hiệu ứng, viền, khoảng cách chữ, vị trí, tự bù rộng vẫn dùng chung phần Kiểu chữ.
- Xếp ngang: mỗi dòng (trừ dòng đầu) có ô "Cùng hàng với dòng trên" (`join`). Python nối bằng `\h` thay `\N`, `text_lines` có `j = true`; Lua `build_char_event` nối bằng `\h`, `wave_layout` gom các đoạn cùng hàng (`lines[r].segs`) và đo vị trí chữ trên cả hàng.
- Mặc định các dòng để trống chữ (tránh bật nhầm tên đám trước), web hiện gợi ý mờ: Lễ Thành Hôn / Tên chú rể / ღ / Tên cô dâu / Ngày cưới; tên chú rể, tim, tên cô dâu mặc định cùng 1 hàng. Nút "Xoá chữ, giữ kiểu" xoá chữ mọi dòng, giữ phông/cỡ/màu.
- Co giãn từng dòng (bù màn LED sai tỉ lệ): `sx` / `sy` (%, 20–300, mặc định 100). Python ghi thẻ riêng `\lsxN\lsyN` vào `ass` (libass bỏ qua), `text_lines` có `sx`/`sy`. Lua `apply_line_scale()` đổi ra `\fscx`/`\fscy` = co chung × co dòng lúc vẽ (cả khi đo chữ cho lượn sóng), nhân luôn các `\fscx`/`\fscy` của hiệu ứng từng chữ.
- Dời vị trí từng hàng (chỉ trên web): `ox` / `oy` (px, ±1920 / ±1080). Lấy theo dòng đầu hàng, các dòng "cùng hàng" đi theo (nhóm). Python ghi `\lpxN\lpyN` ở đầu hàng, `text_lines` có `ox`/`oy` (cả dòng cùng hàng). Lua `apply_row_offsets()` (chỉ lúc gửi OSD, không lúc đo) tách event thành vài bản giống hệt, mỗi bản chỉ hiện các hàng cùng độ dời (hàng khác `\alpha&HFF&`, giữ đúng trạng thái mờ dần), cộng độ dời vào `\pos` và `\clip`/`\iclip`. Không hàng nào dời thì không tách.
- Kèm sửa: Cầu vồng giờ vẽ từ `ass` (đúng tên đang chọn, đủ dòng/phông/cỡ) thay vì `text_raw`; Gõ chữ giữ xuống dòng của bố cục nhiều dòng.

### 6 kiểu chữ VJ + màn khoá logo

- `marquee.lua` `render_effect`: thêm `beat_pulse` (phình theo nhịp 72–180/phút + lớp chớp trắng), `rgb_split` (2 bóng đỏ/xanh lơ trôi êm hai bên), `letter_drop` (từng chữ rơi + nảy, mỗi chữ 1 event như Lượn sóng, chỉ lúc đang rơi), `echo_trail` (đung đưa ngang + 3 bóng mờ), `color_wave` (1 event, màu từng chữ, đổi 15 lần/giây), `blinds` (8 lá `\clip` mở lần lượt, chỉ trong lúc mở). Cả 6 vào `HEAVY_EFFECTS` (vẽ 30/giây); `color_wave`, `letter_drop` vào `OWN_FADE`. Đường vẽ 1 hàng giờ dùng 2 bảng này thay vì danh sách viết tay.
- `gui.py`: thêm vào `TEXT_EFFECTS` / `TEXT_EFFECT_NAMES` (HMI ◀ ▶, web, hiệu ứng từng hàng tự có).
- Màn khoá HMI: `lock_loop` mỗi giây, khoá khi để yên `hmi_lock_sec` giây (bước 0/15/30/60/120/300, mặc định 30, 0 = không tự khoá) và không có cửa sổ nào đang giữ chạm (Cài đặt, căn cảm ứng). Chạm ở mọi cửa sổ đặt lại đồng hồ (`bind_all`). Màn khoá là Toplevel đen giữ chạm; logo = `logo.png`/`.gif`/`.jpg` ở gốc USB, không có thì `assets/logo.png` (logo Hải Tú Event, cắt từ banner, bỏ phần số điện thoại), không có nữa thì vòng tròn chữ HT. Có Pillow thì đọc mọi định dạng và thu nhỏ mịn, không có thì tk đọc PNG/GIF. Bấm giữ trong vùng logo 2 giây (vòng tiến độ) mới mở. `hmi_lock_sec` lưu USB, Lưu trên web giữ nguyên.

## 3. Cách kiểm tra trên Pi + LED

1. `git fetch && git checkout fix/portrait-led-full`, khởi động lại service
   `videoplayer-gui.service`.
2. Web > Mapping > "Theo tỉ lệ màn LED", tỉ lệ đúng màn (vd 2 : 3), Lưu. Phát 1 video dọc,
   1 video ngang, 1 video quay bằng điện thoại: LED phải kín, không méo, đúng chiều.
3. Trên HMI: MÀN -> đổi 2:3 sang 3:2,5 bằng − / +, LED đổi theo trong khoảng 1 giây.
4. PIP: kiểm tra vùng W/H/X/Y cũ còn đúng chỗ; thử SIZE GỐC / TRÀN / ZOOM.
5. Bấm FPS/CPU trong Cài đặt khi đang phát chế độ tỉ lệ LED với video 1080p: bộ lọc chạy bằng
   CPU nên cần xem có tụt khung không.
6. Xem `mpv_debug.log`: dòng `Mapping: da ap dung ... vf=...` và không có `ap dung filter that bai`.
7. Chữ VJ ở chế độ tỉ lệ LED: bật chữ, nhìn trên LED thật chữ phải đúng dáng (không bị hẹp).
   Tắt "tự bù" trên HMI thì chữ phải hẹp lại như cũ.
8. Cài đặt > Bật Wi-Fi dự phòng + QR: quét QR 1 bằng điện thoại vào Wi-Fi, quét QR 2 mở được
   trang chỉnh. Thử thêm khi đang cắm dây mạng.
9. Cài đặt > Tắt máy / Khởi động lại: bấm HUỶ không có gì xảy ra; bấm nút đỏ/vàng mới chạy.
10. Python trên Pi phải 3.9 trở lên (`python3 --version`) vì qrcodegen.py.
11. Chữ VJ mới: thử chase, giải mã, bố cục tiêu đề + tên, danh sách tên TIẾP / LÙI trên HMI,
    chế độ bấm VÀO / RA. Bấm FPS/CPU khi chạy chase trên video 1080p.
12. Web trên điện thoại: mở từng thẻ thu gọn, Lưu, xem HMI và LED đổi theo trong ~2 giây.
13. Cài đặt > Căn cảm ứng: chạm 4 dấu +, bấm GIỮ; khởi động lại
    (khoá chỉ đọc) và thử bấm các góc: vẫn đúng. Thử không bấm GIỮ: 15 giây sau trả về như cũ.
14. Web tab Điều khiển trên điện thoại: đổi thư mục, chạm bài trong danh sách, tạm dừng, VÀO / RA,
    tên tiếp theo, âm lượng; màn cảm ứng và LED đổi theo trong khoảng 1 giây.
15. Chữ VJ: thử 6 hiệu ứng mới và cỡ viền − + (HMI và web), mỗi cái bấm FPS/CPU khi đang phát
16. Khoảng cách chữ − + (HMI, web) và 4 kiểu typo mới; với `word_pop` / `grow_up` xem CPU khi tên dài
17. Lượn sóng: chữ phải xếp giống hệt chữ tĩnh (thử cả bố cục tiêu đề + tên); xem `mpv --version` (cần 0.33 trở lên để đo chữ thật)
18. Phông cưới: chọn bố cục, đổi phông/cỡ/màu từng dòng, thêm/xoá/đổi chỗ dòng, Lưu; xem LED với Đứng yên, Lượn sóng, Từng từ bật. Phông phải có trên Pi (danh sách phông của web), không có thì libass tự thay phông khác; thử tick "Cùng hàng với dòng trên" và nút "Xoá chữ, giữ kiểu"; chỉnh Ngang % / Dọc % một dòng (chỉ dòng đó co giãn) và Dời ngang / dọc một hàng (cả nhóm cùng hàng đi theo), xem với Đứng yên, Lượn sóng, Chạy đuổi, Mờ dần VÀO/RA, Cầu vồng
19. Tiêu đề + tên: chỉnh 2 hàng (phông, cỡ, màu, Ngang/Dọc %, Dời, hiệu ứng riêng mỗi hàng), Lưu; xem LED hàng 1 Thở sáng + hàng 2 Lượn sóng; bật danh sách tên + Tự chuyển tên 5 giây (bấm AUTO nhiều lần xem đổi mốc), xem tên đổi và vòng lại; bấm RA thì dừng đếm; nút AUTO trên màn cảm ứng và trên web điều khiển; chạm ô HIỆU ỨNG / KIỂU VIỀN trên màn cảm ứng chọn Hàng 1, Hàng 2 rồi ◀ ▶; xem CPU khi cả 2 hàng là hiệu ứng nặng
20. 6 kiểu chữ VJ mới (đập theo nhịp, tách màu RGB, rơi từng chữ, vệt bóng, sóng màu, cửa chớp): thử từng kiểu, cả 1 hàng và Tiêu đề + tên mỗi hàng 1 kiểu, bấm FPS/CPU khi đang phát video 1080p
21. Màn khoá: để yên 30 giây xem hiện logo; chạm ngoài logo không mở; giữ logo dưới 2 giây không mở, đủ 2 giây thì mở; Cài đặt > Khoá và Tự khoá (bấm đổi mốc, tắt máy bật lại vẫn giữ); chép logo.png vào gốc USB rồi bấm USB, khoá lại xem logo
    video 1080p; glitch và quét sáng là 2 cái tốn nhất.

## 4. Chưa xác minh

- Không có Pi / màn SPI / processor ở đây; đã thử bằng mpv 0.37 + ffmpeg 6.1 trên PC và chụp
  HMI trong màn ảo 480×320.
- Phiên bản mpv/ffmpeg trên Pi cần có `force_divisible_by` (ffmpeg 4.3 trở lên) và
  `current-tracks` (mpv 0.33 trở lên).
