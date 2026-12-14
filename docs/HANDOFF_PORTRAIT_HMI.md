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
- Cài đặt: Reboot/Shutdown hỏi xác nhận trước (trước đây chạm là tắt luôn).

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
7. Chữ VJ ở chế độ tỉ lệ LED: processor co ngang khung 1920 về màn thật nên chữ bị hẹp lại;
   tạm bù bằng "Tỉ lệ ngang" của chữ trên web (vd 2:3 cần khoảng 267%).

## 4. Chưa xác minh

- Không có Pi / màn SPI / processor ở đây; đã thử bằng mpv 0.37 + ffmpeg 6.1 trên PC và chụp
  HMI trong màn ảo 480×320.
- Phiên bản mpv/ffmpeg trên Pi cần có `force_divisible_by` (ffmpeg 4.3 trở lên) và
  `current-tracks` (mpv 0.33 trở lên).
