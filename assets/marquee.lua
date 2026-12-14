-- marquee.lua - VJ text overlay cho mpv (HaiTuEvent kiosk)
local mp = require 'mp'
local assdraw = require 'mp.assdraw'
local utils = require 'mp.utils'

-- FIX BUG: không hard-code "/home/congtuan2011/..." nữa. Đường dẫn được suy ra
-- từ vị trí thực tế của chính script này (assets/marquee.lua), nên led_mapping.json
-- luôn được tìm thấy đúng chỗ (BASE_DIR/led_mapping.json) dù cài ở máy/user nào,
-- và luôn khớp với đường dẫn mà gui.py ghi ra (config.JSON_FILE).
-- FIX BUG (lỗi phát sinh ở bản sửa trước): không dùng mp.get_script_directory() vì hàm này
-- CHỈ hoạt động khi script được nạp dạng thư mục (packaged script). Ở đây marquee.lua được nạp
-- qua `--script=/path/marquee.lua` (single-file script) nên mp.get_script_directory() luôn trả
-- về nil -> rơi vào "." (thư mục làm việc hiện tại của tiến trình mpv, KHÔNG phải thư mục assets)
-- -> JSON_PATH sai -> io.open() luôn thất bại -> chữ VJ không bao giờ cập nhật dù đã bấm Lưu.
-- Cách đúng: lấy đường dẫn file .lua đang chạy qua debug.getinfo(), rồi tách thư mục từ đó.
-- Toàn bộ bọc trong pcall: nếu vì lý do gì đó (bản mpv lạ, thiếu quyền, ...) mà việc dò đường
-- dẫn bị lỗi, script vẫn phải tiếp tục chạy được thay vì chết ngay từ đầu khiến CHỮ KHÔNG
-- BAO GIỜ HIỂN THỊ (không có periodic timer nào được đăng ký nếu script crash lúc load).
local function get_this_script_path()
    local info = debug.getinfo(1, "S")
    local source = info.source
    if source:sub(1, 1) == "@" then return source:sub(2) end
    return source
end

local JSON_PATH
local BACKGROUND_PATH
local ok_path, path_or_err = pcall(function()
    local script_dir = utils.split_path(get_this_script_path())
    return {
        json_path = utils.join_path(script_dir, "../led_mapping.json"),
        background_path = utils.join_path(script_dir, "background.jpg")
    }
end)
if ok_path and path_or_err then
    JSON_PATH = path_or_err.json_path
    BACKGROUND_PATH = path_or_err.background_path
else
    -- Fallback cuối cùng nếu debug.getinfo/utils lỗi vì lý do bất khả kháng: vẫn thử đường dẫn
    -- tương đối theo thư mục làm việc, còn hơn là script chết hẳn không hiển thị gì.
    JSON_PATH = "led_mapping.json"
    BACKGROUND_PATH = "assets/background.jpg"
    mp.msg.error("VJ Text: khong xac dinh duoc duong dan script, dung fallback: " .. tostring(path_or_err))
end
mp.msg.info("VJ Text: doc du lieu tu " .. JSON_PATH)

local data = {
    mode = "full", w = 1920, h = 1080, x = 0, y = 0, scale_mode = 0,
    effect = "static", speed = 5, ass = "", text_enabled = "off",
    text_color_mode = "fixed", color_cycle_seconds = 24,
    pos_v = "bottom", pos_h = "center", pos_margin = 80, fade = "on",
    pos_mode = "anchor", text_pos_x = 960, text_pos_y = 1000,
    text_x1 = 0, text_y1 = 0, text_x2 = 1920, text_y2 = 1080,
    text_scale_x = 100, text_scale_y = 100, text_auto_fit = "on",
    chase_width = 2, show_mode = "always", text_live = "in"
}
-- Mốc thời gian bấm VÀO/RA (chế độ hiện chữ bằng tay) và lần vẽ gần nhất của hiệu ứng nặng.
local live_change_time = -100
local loaded_once = false
local last_heavy_draw = 0
local current_raw = ""
local applied_mapping_key = nil
local last_mapping_error = nil
local applied_scale_mode = nil

local function is_standby_background()
    return mp.get_property("path", "") == BACKGROUND_PATH
end

-- ---------------------------------------------------------------------------------------
-- MAPPING VIDEO -> KHUNG HDMI 1920x1080
--
-- FIX BUG "màn dọc ra LED không full": bộ lọc ffmpeg `scale=W:H` khi kéo giãn KHÔNG đều tự
-- gán lại tỉ lệ điểm ảnh (SAR) để giữ nguyên tỉ lệ hiển thị cũ. Ví dụ crop dọc 608x1080 rồi
-- scale=1920:1080 -> frame 1920x1080 nhưng SAR = 608/1920, nên mpv (keepaspect=yes, chế độ
-- SIZE: GỐC) vẫn vẽ nó thành khung dọc 9:16 ở giữa, hai bên đen -> processor nhận HDMI chỉ có
-- 1/3 giữa có hình -> LED không full. Chế độ PIP (scale=W:H,pad) bị y hệt.
-- Cách sửa: luôn kết thúc chuỗi lọc bằng `setsar=1` để frame ra đúng là 1920x1080 điểm vuông,
-- lấp kín toàn bộ HDMI, mọi chế độ SIZE.
--
-- FIX: tỉ lệ màn dọc không còn cố định 9:16. Lấy theo portrait_rw:portrait_rh trong
-- led_mapping.json (vd 2:3 cho màn LED 2m x 3m). Crop giữa nguồn đúng tỉ lệ đó rồi kéo giãn
-- phủ kín 1920x1080; processor LED co lại theo màn thật nên hình về đúng tỉ lệ, không méo.
--
-- FIX: video quay dọc bằng điện thoại thường lưu ngang + cờ xoay (rotate=90). mpv xoay hình
-- SAU bộ lọc của mình (vo=drm không tự xoay được), nên trước đây crop cắt nhầm dải giữa của
-- frame ngang rồi mới xoay -> sai nội dung + lại thành khung dọc nhỏ. Giờ tự xoay trong bộ lọc
-- (transpose) và tắt xoay tự động của mpv khi đang mapping.
-- ---------------------------------------------------------------------------------------
local OUT_W, OUT_H = 1920, 1080

local function even(v)
    v = math.floor(v + 0.5)
    if v % 2 == 1 then v = v + 1 end
    return math.max(2, v)
end

-- Tỉ lệ màn dọc người dùng nhập (rộng : cao). Mặc định 9:16 như bản cũ nếu chưa cấu hình.
local function portrait_ratio(config)
    local rw = tonumber(config.portrait_rw) or 9
    local rh = tonumber(config.portrait_rh) or 16
    if rw <= 0 or rh <= 0 then rw, rh = 9, 16 end
    local r = rw / rh
    -- Giới hạn để vùng crop luôn nằm gọn trong 1920x1080 và không mỏng quá mức vô lý.
    return math.max(0.1, math.min(OUT_W / OUT_H, r))
end

-- Độ xoay của video (0/90/180/270) theo cờ trong file. Đọc từ decoder nếu đã có, nếu chưa
-- (lúc on_preloaded) thì đọc từ track đang chọn.
local function video_rotation()
    local rot = mp.get_property_number("video-dec-params/rotate")
    if rot == nil then rot = mp.get_property_number("current-tracks/video/demux-rotation") end
    rot = math.floor(tonumber(rot) or 0) % 360
    if rot ~= 90 and rot ~= 180 and rot ~= 270 then rot = 0 end
    return rot
end

-- Tiền xử lý chung: xoay theo cờ file + đưa về điểm ảnh vuông (nguồn anamorphic).
local function pre_filters(rot)
    local parts = {}
    if rot == 90 then table.insert(parts, "transpose=clock")
    elseif rot == 270 then table.insert(parts, "transpose=cclock")
    elseif rot == 180 then table.insert(parts, "hflip,vflip") end
    local par = mp.get_property_number("video-dec-params/par")
    if par ~= nil and math.abs(par - 1) > 0.01 then
        -- Chỉ thêm khi nguồn thật sự không vuông, tránh tốn CPU Pi cho bước scale thừa.
        -- (Khi đã transpose 90/270 thì bước này phải đổi trục; nguồn xoay + anamorphic cực hiếm, bỏ qua.)
        if rot == 0 or rot == 180 then
            table.insert(parts, "scale=trunc(iw*sar/2)*2:ih,setsar=1")
        end
    end
    return parts
end

-- Đưa nguồn vào khung w x h theo chế độ SIZE: 0 GỐC = vừa khung (viền đen), 1 TRÀN = kéo
-- giãn, 2 ZOOM = cắt viền để lấp đầy.
local function fit_into(w, h, scale_mode)
    if scale_mode == 1 then
        return string.format("scale=%d:%d", w, h)
    elseif scale_mode == 2 then
        return string.format("scale=%d:%d:force_original_aspect_ratio=increase:force_divisible_by=2,crop=%d:%d", w, h, w, h)
    end
    return string.format("scale=%d:%d:force_original_aspect_ratio=decrease:force_divisible_by=2,pad=%d:%d:(ow-iw)/2:(oh-ih)/2:black", w, h, w, h)
end

local function build_mapping_filter(mode, config, rot, scale_mode)
    local parts = pre_filters(rot)
    if mode == "crop" then
        local w = math.max(2, math.min(OUT_W, math.floor(tonumber(config.w) or OUT_W)))
        local h = math.max(2, math.min(OUT_H, math.floor(tonumber(config.h) or OUT_H)))
        local x = math.max(0, math.min(OUT_W - w, math.floor(tonumber(config.x) or 0)))
        local y = math.max(0, math.min(OUT_H - h, math.floor(tonumber(config.y) or 0)))
        table.insert(parts, fit_into(w, h, scale_mode))
        table.insert(parts, string.format("pad=%d:%d:%d:%d:black", OUT_W, OUT_H, x, y))
    else -- portrait_crop
        local r = portrait_ratio(config)
        local cw, ch = even(OUT_H * r), OUT_H
        if cw > OUT_W then cw, ch = OUT_W, even(OUT_W / r) end
        -- Màn dọc luôn crop giữa để phủ kín (đúng tên chế độ), rồi kéo giãn ra full 1920x1080.
        table.insert(parts, string.format("scale=%d:%d:force_original_aspect_ratio=increase:force_divisible_by=2,crop=%d:%d", cw, ch, cw, ch))
        table.insert(parts, string.format("scale=%d:%d", OUT_W, OUT_H))
    end
    table.insert(parts, "setsar=1")
    return table.concat(parts, ",")
end

local applied_rotate_opt = nil
local function set_auto_rotate(enabled)
    local want = enabled and "0" or "no"
    if applied_rotate_opt == want then return end
    local ok, err = pcall(mp.set_property, "video-rotate", want)
    if ok then applied_rotate_opt = want
    else mp.msg.error("Mapping: khong dat duoc video-rotate=" .. want .. ": " .. tostring(err)) end
end

local function apply_video_mapping(config, force)
    local mode = config.mode
    if mode ~= "crop" and mode ~= "portrait_crop" then mode = "full" end
    local standby = is_standby_background()
    local scale_mode = tonumber(config.scale_mode) or 0
    local rot = (standby or mode == "full") and 0 or video_rotation()
    local vf_filter = (standby or mode == "full") and "" or build_mapping_filter(mode, config, rot, scale_mode)
    local key = mode .. "|" .. vf_filter .. "|" .. (standby and "standby" or "media")
    if not force and key == applied_mapping_key then return true end

    local ok, result, command_error
    if vf_filter == "" then
        set_auto_rotate(true)
        ok, result, command_error = pcall(mp.commandv, "change-list", "vf", "clr", "")
    else
        set_auto_rotate(false)  -- đã tự xoay trong bộ lọc, không để mpv xoay thêm lần nữa
        ok, result, command_error = pcall(mp.commandv, "vf", "set", "lavfi=[" .. vf_filter .. "]")
    end

    if not ok or result == false or command_error ~= nil then
        local err = tostring(not ok and result or command_error or "MPV rejected the video filter")
        if last_mapping_error ~= key .. ":" .. err then
            mp.msg.error("Mapping: ap dung filter that bai (" .. mode .. "): " .. err .. " | " .. vf_filter)
            last_mapping_error = key .. ":" .. err
        end
        return false
    end

    applied_mapping_key = key
    last_mapping_error = nil
    mp.msg.info("Mapping: da ap dung " .. mode .. (standby and " (standby)" or "") .. " vf=" .. vf_filter)
    return true
end

local function apply_scale_mode(raw_mode, force)
    local mode = tonumber(raw_mode) or 0
    if mode ~= 1 and mode ~= 2 then mode = 0 end
    if not force and mode == applied_scale_mode then return true end

    local ok, err = pcall(function()
        if mode == 1 then
            mp.set_property_bool("keepaspect", false)
            mp.set_property_number("panscan", 0.0)
        elseif mode == 2 then
            mp.set_property_bool("keepaspect", true)
            mp.set_property_number("panscan", 1.0)
        else
            mp.set_property_bool("keepaspect", true)
            mp.set_property_number("panscan", 0.0)
        end
    end)
    if not ok then
        mp.msg.error("Mapping: ap dung scale mode that bai: " .. tostring(err))
        return false
    end
    applied_scale_mode = mode
    return true
end

-- FIX BUG: không còn giả định cứng 1920x1080. Lấy kích thước OSD thực tế từ mpv,
-- cập nhật lại mỗi lần check_file() để hiệu ứng cuộn/căn lề luôn đúng trên mọi
-- độ phân giải / chế độ crop-PIP.
local screen_w = 1920
local screen_h = 1080
local last_osd_text = nil
local last_osd_w = nil
local last_osd_h = nil

-- Co ngang/dọc riêng từng dòng (Phông cưới): Python ghi \lsxN\lsyN (thẻ libass bỏ qua) ở đầu
-- dòng. Trước khi vẽ, đổi thành \fscx/\fscy = co chung của event × N%. Các \fscx/\fscy ghi riêng
-- từng chữ (hiệu ứng mọc chữ, từng từ bật...) sau đó cũng nhân theo dòng đang đứng.
local function apply_line_scale_event(ev)
    if not ev:find("\\ls[xy]") then return ev end
    local bx, by, lx, ly, seen = 100, 100, 100, 100, false
    return (ev:gsub("\\(%a+)(%-?[%d%.]+)", function(tag, val)
        local v = tonumber(val)
        if not v then return nil end
        if tag == "lsx" then seen = true; lx = v; return string.format("\\fscx%.0f", bx * lx / 100) end
        if tag == "lsy" then seen = true; ly = v; return string.format("\\fscy%.0f", by * ly / 100) end
        if tag == "fscx" then
            if seen then return string.format("\\fscx%.0f", v * lx / 100) end
            bx = v
        elseif tag == "fscy" then
            if seen then return string.format("\\fscy%.0f", v * ly / 100) end
            by = v
        end
        return nil
    end))
end

local function apply_line_scale(text)
    if not text or not text:find("\\ls[xy]") then return text end
    return (text:gsub("[^\n]+", apply_line_scale_event))
end

-- Dịch vị trí riêng từng hàng (Phông cưới): đầu mỗi hàng có \lpxN\lpyN (px, thẻ libass bỏ qua).
-- Một event nhiều hàng không dời được từng hàng, nên tách thành vài event giống hệt nhau (giữ đúng
-- bố cục), mỗi event chỉ hiện các hàng cùng độ dịch (hàng khác \alpha trong suốt) và cộng độ dịch
-- vào \pos / \clip. Không hàng nào dịch thì không tách -> không tốn thêm.
local function row_visible(row)
    local plain = row:gsub("{[^}]*}", ""):gsub("\\h", ""):gsub("%s", "")
    return plain ~= ""
end

local function apply_row_offsets_event(ev)
    if not ev:find("\\lp[xy]") then return ev end
    local rows, offs, groups, order = {}, {}, {}, {}
    for row in (ev .. "\\N"):gmatch("(.-)\\N") do rows[#rows + 1] = row end
    local any = false
    for i, row in ipairs(rows) do
        local dx = tonumber(row:match("\\lpx(%-?%d+)")) or 0
        local dy = tonumber(row:match("\\lpy(%-?%d+)")) or 0
        if dx ~= 0 or dy ~= 0 then any = true end
        offs[i] = { dx, dy }
        if row_visible(row) then
            local key = dx .. "," .. dy
            if not groups[key] then groups[key] = { dx = dx, dy = dy, rows = {} }; order[#order + 1] = key end
            groups[key].rows[i] = true
        end
    end
    if not any then return ev end
    -- trạng thái \alpha / \4a gốc ở đầu từng hàng, để hàng được hiện khôi phục đúng (mờ dần, VÀO/RA...)
    local start_alpha, a, a4 = {}, "&H00&", nil
    for i, row in ipairs(rows) do
        start_alpha[i] = { a, a4 }
        for tag, val in row:gmatch("\\(%w+)(&H%x+&)") do
            if tag == "alpha" then a = val; a4 = nil elseif tag == "4a" then a4 = val end
        end
    end
    local out = {}
    for _, key in ipairs(order) do
        local g = groups[key]
        local parts = {}
        for i, row in ipairs(rows) do
            if g.rows[i] then
                local sa = start_alpha[i]
                local restore = "{\\alpha" .. sa[1] .. (sa[2] and ("\\4a" .. sa[2]) or "") .. "}"
                if i == 1 then
                    parts[i] = row  -- hàng đầu mang luôn trạng thái gốc của event
                else
                    parts[i] = restore .. row
                end
            else
                local hidden = row:gsub("\\alpha&H%x+&", "\\alpha&HFF&"):gsub("\\4a&H%x+&", "\\4a&HFF&")
                if i == 1 then
                    -- giữ khối thẻ đầu event (\an \pos ...) trước, rồi mới ẩn
                    local head, rest = hidden:match("^({[^}]*})(.*)$")
                    if head then parts[i] = head .. "{\\alpha&HFF&}" .. rest else parts[i] = "{\\alpha&HFF&}" .. hidden end
                else
                    parts[i] = "{\\alpha&HFF&}" .. hidden
                end
            end
        end
        local e = table.concat(parts, "\\N")
        if g.dx ~= 0 or g.dy ~= 0 then
            e = e:gsub("\\pos%(([%-%d%.]+),([%-%d%.]+)%)", function(x, y)
                return string.format("\\pos(%.1f,%.1f)", tonumber(x) + g.dx, tonumber(y) + g.dy)
            end)
            e = e:gsub("\\(i?clip)%(([%-%d%.]+),([%-%d%.]+),([%-%d%.]+),([%-%d%.]+)%)", function(t, x1, y1, x2, y2)
                return string.format("\\%s(%.0f,%.0f,%.0f,%.0f)", t, tonumber(x1) + g.dx, tonumber(y1) + g.dy,
                    tonumber(x2) + g.dx, tonumber(y2) + g.dy)
            end)
        end
        out[#out + 1] = e
    end
    return table.concat(out, "\n")
end

local function apply_row_offsets(text)
    if not text or not text:find("\\lp[xy]") then return text end
    return (text:gsub("[^\n]+", apply_row_offsets_event))
end

local function set_osd_ass_if_changed(text)
    if text == last_osd_text and screen_w == last_osd_w and screen_h == last_osd_h then
        return
    end
    mp.set_osd_ass(screen_w, screen_h, apply_row_offsets(apply_line_scale(text)))
    last_osd_text = text
    last_osd_w = screen_w
    last_osd_h = screen_h
end

local STANDBY_FOOTER = "VERSION 2.0  |  CÔNG TUẤN  |  0967497680 - 0898.578.567"
local function append_standby_footer(ass)
    ass:new_event()
    ass:pos(screen_w / 2, screen_h - 24)
    ass:append("{\\an2\\fnArial\\fs28\\b1\\bord2\\shad1\\1c&H00D7FF&\\3c&H000000&}" .. STANDBY_FOOTER)
end

local function render_standby_footer()
    if not is_standby_background() then
        set_osd_ass_if_changed("")
        return
    end
    local ass = assdraw.ass_new()
    append_standby_footer(ass)
    set_osd_ass_if_changed(ass.text)
end

local blink_state = true
local last_change_time = 0
local scroll_start_time = 0
-- Mốc hiệu ứng riêng từng hàng của bố cục Tiêu đề + tên (xem draw_rows).
local row_state = {}

local function update_screen_size()
    local dim = mp.get_property_native("osd-dimensions")
    if dim and dim.w and dim.h and dim.w > 0 and dim.h > 0 then
        screen_w, screen_h = dim.w, dim.h
    end
end

-- Tính pos_y neo theo lựa chọn Trên/Giữa/Dưới + lề (margin) — TRONG VÙNG HIỂN THỊ CHỮ
-- tuỳ chỉnh (x1,y1 → x2,y2), thay vì luôn theo toàn màn hình 1920x1080. Nhờ vậy chữ có thể
-- né các phần màn LED bị che tại hiện trường, và khớp với vùng video đã bị "bóp" qua mapping.
local function anchor_y(pos_v, margin, y1, y2)
    if pos_v == "top" then return y1 + margin
    elseif pos_v == "middle" then return (y1 + y2) / 2
    else return y2 - margin end
end

local function anchor_x(pos_h, margin, x1, x2)
    if pos_h == "left" then return x1 + margin
    elseif pos_h == "right" then return x2 - margin
    else return (x1 + x2) / 2 end
end

-- Trả về thẻ \fscx\fscy kết hợp giữa tỉ lệ chữ người dùng đặt (data.text_scale_x/y, bù méo
-- hình khi mapping PIP) VÀ tỉ lệ riêng của từng hiệu ứng (extra_x/extra_y, ví dụ hiệu ứng
-- Zoom/Bounce tự phóng to thu nhỏ theo nhịp) — 2 tỉ lệ này nhân với nhau (base 100%).
-- Hệ số tự bù độ rộng chữ ở chế độ "Theo tỉ lệ màn LED": vùng cắt cw×1080 bị kéo ra 1920
-- rồi processor co lại đúng màn thật, nên chữ vẽ trên khung 1920 sẽ bị HẸP NGANG đi cw/1920
-- trên LED. Kéo giãn chữ trước theo 1920/cw để trên LED chữ giữ đúng dáng.
-- Tắt bằng text_auto_fit = "off" (khi đó chỉnh tay bằng text_scale_x như cũ).
local function text_fit_factor_x()
    if data.mode ~= "portrait_crop" or data.text_auto_fit == "off" then return 1 end
    local r = portrait_ratio(data)
    local cw, ch = even(OUT_H * r), OUT_H
    if cw > OUT_W then cw, ch = OUT_W, even(OUT_W / r) end
    -- Vùng cắt rộng hơn 16:9 (bị kẹp) thì processor giãn dọc thay vì bóp ngang: bù chiều ngược lại
    -- bằng cách giãn ngang tương đương (giữ tỉ lệ rộng/cao của chữ trên LED).
    return (OUT_W / cw) * (ch / OUT_H)
end

local function scale_values(extra_x, extra_y)
    extra_x = extra_x or 100
    extra_y = extra_y or 100
    local sx = (tonumber(data.text_scale_x) or 100) * extra_x / 100 * text_fit_factor_x()
    local sy = (tonumber(data.text_scale_y) or 100) * extra_y / 100
    return sx, sy
end

local function scale_tag(extra_x, extra_y)
    local sx, sy = scale_values(extra_x, extra_y)
    return string.format("\\fscx%.0f\\fscy%.0f", sx, sy)
end

-- Khoảng cách chữ thêm (px, \fsp) người dùng chỉnh trên web/màn cảm ứng; 0 = mặc định của font.
local function letter_spacing()
    local v = tonumber(data.letter_spacing) or 0
    if v < -10 then v = -10 elseif v > 60 then v = 60 end
    return v
end

-- Chuẩn hoá vùng hiển thị chữ hiện tại từ data, kẹp về vùng hợp lệ (đề phòng dữ liệu cũ/thiếu
-- field, hoặc x2<=x1 / y2<=y1 do lỗi nhập liệu bất thường nào đó chưa được chặn ở phía web).
local function get_text_box()
    local x1 = tonumber(data.text_x1) or 0
    local y1 = tonumber(data.text_y1) or 0
    local x2 = tonumber(data.text_x2) or screen_w
    local y2 = tonumber(data.text_y2) or screen_h
    if x2 <= x1 then x2 = x1 + 10 end
    if y2 <= y1 then y2 = y1 + 10 end
    return x1, y1, x2, y2
end

local function an_code(pos_v, pos_h)
    -- Mã \an của ASS: 7=trên-trái 8=trên-giữa 9=trên-phải
    --                 4=giữa-trái 5=giữa-giữa  6=giữa-phải
    --                 1=dưới-trái 2=dưới-giữa  3=dưới-phải
    local row = { top = 7, middle = 4, bottom = 1 }
    local col = { left = 0, center = 1, right = 2 }
    return row[pos_v] + col[pos_h]
end

-- Tách chuỗi UTF-8 thành từng ký tự (mpv chạy LuaJIT/Lua5.1, KHÔNG có thư viện
-- utf8 chuẩn của Lua 5.3, nên phải tự tách theo byte-length của UTF-8 để không
-- làm vỡ chữ có dấu tiếng Việt).
local function utf8_chars(str)
    local chars = {}
    local i, len = 1, #str
    while i <= len do
        local b = str:byte(i)
        local n = 1
        if b >= 240 then n = 4
        elseif b >= 224 then n = 3
        elseif b >= 192 then n = 2 end
        table.insert(chars, str:sub(i, i + n - 1))
        i = i + n
    end
    return chars
end

local function hex_to_ass_bgr(c)
    if not c or not c:match("^#%x%x%x%x%x%x$") then c = "#00ffff" end
    return "&H" .. c:sub(6, 7) .. c:sub(4, 5) .. c:sub(2, 3) .. "&"
end

local function contrast_outline_tag(bgr)
    local blue_hex, green_hex, red_hex = bgr:match("^&H(%x%x)(%x%x)(%x%x)&$")
    local r = tonumber(red_hex or "", 16) or 0
    local g = tonumber(green_hex or "", 16) or 0
    local blue = tonumber(blue_hex or "", 16) or 0
    local luminance = (299 * r + 587 * g + 114 * blue) / 1000
    return luminance > 140 and "\\bord5\\3c&H000000&" or "\\bord5\\3c&HFFFFFF&"
end

-- Cỡ viền chỉnh tay (border_size 0..20, -1 = theo kiểu): thẻ \bordN đặt SAU thẻ của kiểu viền
-- để ghi đè độ dày, giữ nguyên màu viền/bóng của kiểu.
local function border_size_tag()
    local n = tonumber(data.border_size)
    if n and n >= 0 and data.border ~= "none" then
        return string.format("\\bord%d", math.floor(math.min(20, n)))
    end
    return ""
end

local function border_tag_base(border, bgr)
    if border == "glow" then return "\\bord6\\blur10\\3c" .. bgr
    elseif border == "pulse_outline" then return "\\bord4\\3c&H000000&"
    elseif border == "double_edge" then return "\\bord4\\3c&H101820&\\shad2\\4c" .. bgr
    elseif border == "contrast_outline" then return contrast_outline_tag(bgr)
    elseif border == "shadow_3d" then return "\\shad5\\4c&H000000&"
    elseif border == "outline_white" then return "\\bord4\\3c&HFFFFFF&"
    elseif border == "chunky_glow" then return "\\bord7\\blur6\\3c&H000000&\\shad3\\4c" .. bgr
    elseif border == "metal_chrome" then return "\\bord3\\3c&H808080&\\shad4\\4c&H202020&\\blur1"
    elseif border == "outline_color" then return "\\bord5\\3c" .. hex_to_ass_bgr(data.border_color or "#ff0000")
    elseif border == "soft_shadow" then return "\\bord2\\3c&H000000&\\shad5\\4c&H000000&\\4a&H60&\\blur3"
    elseif border == "outline_shadow" then return "\\bord4\\3c&H000000&\\shad8\\4c&H000000&\\4a&H40&"
    elseif border == "none" then return "\\bord0\\shad0"
    else return "\\bord5\\3c&H000000&" end
end

local function border_tag(border, bgr)
    return border_tag_base(border, bgr) .. border_size_tag()
end

-- HSV -> chuỗi màu BGR dạng ASS (&HBBGGRR&), dùng cho hiệu ứng đổi màu cầu vồng.
local function hsv_to_ass_bgr(h)
    h = h % 360
    local c = 1
    local x = 1 - math.abs((h / 60) % 2 - 1)
    local r, g, b
    if h < 60 then r, g, b = c, x, 0
    elseif h < 120 then r, g, b = x, c, 0
    elseif h < 180 then r, g, b = 0, c, x
    elseif h < 240 then r, g, b = 0, x, c
    elseif h < 300 then r, g, b = x, 0, c
    else r, g, b = c, 0, x end
    return string.format("&H%02X%02X%02X&", b * 255, g * 255, r * 255)
end

local function rainbow_outline_color()
    local frame = math.floor(mp.get_time() * 10)
    local speed = tonumber(data.speed) or 5
    local degrees_per_second = 12 + math.max(1, math.min(10, speed)) * 5
    local hue = math.floor((frame * degrees_per_second / 10) / 6) * 6
    return hsv_to_ass_bgr(hue)
end

local function apply_border_style(ass_line, outline_bgr, text_bgr)
    if text_bgr then
        -- Bố cục nhiều dòng ghi màu chung ở từng dòng: đổi luôn các chỗ đó sang màu cầu vồng.
        ass_line = ass_line:gsub("\\c" .. hex_to_ass_bgr(data.color), "\\c" .. text_bgr)
    end
    local tags = text_bgr and ("\\c" .. text_bgr) or ""
    if data.border == "rainbow_outline" then
        tags = tags .. "\\bord4\\3c" .. outline_bgr .. border_size_tag()
    elseif data.border == "pulse_outline" then
        local pulse = (math.sin(mp.get_time() * 2.4) + 1) / 2
        local base = tonumber(data.border_size)
        local width
        if base and base >= 0 then
            width = math.max(0, base - 1) + math.floor(pulse * 3 + 0.5)
        else
            width = 3 + math.floor(pulse * 3 + 0.5)
        end
        tags = tags .. string.format("\\bord%d\\3c&H000000&", width)
    elseif data.border == "double_edge" then
        tags = tags .. "\\bord4\\3c&H101820&\\shad2\\4c" .. (text_bgr or hex_to_ass_bgr(data.color)) .. border_size_tag()
    elseif data.border == "contrast_outline" then
        tags = tags .. contrast_outline_tag(text_bgr or hex_to_ass_bgr(data.color)) .. border_size_tag()
    end
    if tags == "" then
        return ass_line
    end
    local header_end = ass_line:find("}", 1, true)
    if not header_end then return ass_line end
    return ass_line:sub(1, header_end - 1) .. tags .. ass_line:sub(header_end)
end

-- Chèn thẻ \alpha (độ trong suốt) vào NGAY sau khối override đầu tiên "{...}" của 1 dòng ASS
-- đã dựng sẵn, để tạo hiệu ứng mờ dần khi vừa đổi chữ/hiệu ứng — thay thế an toàn cho \fad
-- (xem lý do \fad gây mất chữ hoàn toàn ở phần ghi chú trên cùng file).
-- AN TOÀN TUYỆT ĐỐI: mọi giá trị bất thường (thiếu field, NaN, âm, quá lớn...) đều khiến
-- hàm trả về NGUYÊN VĂN dòng ASS gốc (tức CHỮ HIỆN BÌNH THƯỜNG) — không bao giờ có đường nào
-- dẫn tới việc chữ bị kẹt vô hình vĩnh viễn nữa, dù logic tính fade có sai ở đâu đi nữa.
local DEFAULT_FADE_DURATION = 0.3
local function inject_fade(ass_line)
    if data.fade ~= "on" then return ass_line end

    local dur = tonumber(data.fade_duration) or DEFAULT_FADE_DURATION
    if dur ~= dur or dur <= 0 then dur = DEFAULT_FADE_DURATION end  -- dur ~= dur -> phát hiện NaN
    dur = math.max(0.2, math.min(2.0, dur))

    local now = mp.get_time()
    if type(now) ~= "number" then return ass_line end
    local elapsed = now - (last_change_time or now)
    if elapsed ~= elapsed then return ass_line end  -- NaN guard
    if elapsed < 0 or elapsed >= dur then return ass_line end

    local alpha = math.floor(255 * (1 - elapsed / dur) + 0.5)
    if alpha < 0 then alpha = 0 elseif alpha > 255 then alpha = 255 end
    local tag = string.format("\\alpha&H%02X&", alpha)
    local header_end = ass_line:find("}")
    if not header_end then return ass_line end
    return ass_line:sub(1, header_end - 1) .. tag .. ass_line:sub(header_end)
end

-- ---------------------------------------------------------------------------------------
-- CHỮ VJ v2.1: chase sáng từng chữ, giải mã chữ, VÀO/GIỮ/RA bấm tay, tiêu đề + tên.
-- Mọi hiệu ứng mới chỉ đổi chuỗi ASS khi THẬT SỰ có thay đổi (bước chase, bước giải mã),
-- nên set_osd_ass_if_changed bỏ qua phần lớn khung hình — nhẹ cho Pi 4.
-- ---------------------------------------------------------------------------------------
local LIVE_IN_DUR, LIVE_OUT_DUR, LIVE_RISE = 0.6, 0.4, 40
local DECODE_POOL = { "A","B","C","D","E","F","G","H","K","M","N","P","R","S","T","X","Y","Z",
                      "0","1","2","3","4","5","6","7","8","9","#","$","%","&","@","?" }

local function ass_char(ch)
    if ch == "\\" then return "\\\\" end
    if ch == "{" then return "｛" end
    if ch == "}" then return "｝" end
    if ch == " " then return "\\h" end
    return ch
end

-- Các dòng chữ đã dựng sẵn từ Python (bố cục tiêu đề + tên, tên đang chọn trong danh sách).
-- Cấu hình cũ chưa có text_lines thì lấy text_raw, 1 dòng.
local function text_lines()
    if type(data.text_lines) == "table" and #data.text_lines > 0 then return data.text_lines end
    return { { t = data.display_text or data.text_raw or "", fs = tonumber(data.size) or 80, c = "" } }
end

-- Phông riêng của dòng (bố cục phông cưới). Không có thì để trống: dòng theo phông chung ở header.
local function line_font_tag(line)
    local t = ""
    if type(line.fn) == "string" and line.fn ~= "" then t = "\\fn" .. line.fn end
    -- co ngang/dọc riêng của dòng (đổi ra \fscx/\fscy lúc vẽ, xem apply_line_scale)
    if line.ox or line.oy then  -- đầu hàng: độ dịch riêng của hàng (xem apply_row_offsets)
        t = t .. string.format("\\lpx%d\\lpy%d", tonumber(line.ox) or 0, tonumber(line.oy) or 0)
    end
    if line.sx or line.sy then
        t = t .. string.format("\\lsx%d\\lsy%d", tonumber(line.sx) or 100, tonumber(line.sy) or 100)
    end
    return t
end

local function display_text()
    return data.display_text or data.text_raw or ""
end

local function hash01(a, b)
    local x = math.sin(a * 12.9898 + b * 78.233) * 43758.5453
    return x - math.floor(x)
end

-- Độ hiện (0..1) và độ nâng chữ khi VÀO/RA. Chế độ "luôn hiện" thì luôn 1.
local function live_visibility(now)
    if data.show_mode ~= "manual" then return 1, 0 end
    local e = now - live_change_time
    if data.text_live == "out" then
        if e >= LIVE_OUT_DUR then return 0, 0 end
        return 1 - math.max(0, e) / LIVE_OUT_DUR, 0
    end
    if e >= LIVE_IN_DUR then return 1, 0 end
    local p = math.max(0, e) / LIVE_IN_DUR
    local eased = 1 - (1 - p) ^ 3
    return eased, (1 - eased) * LIVE_RISE
end

local function mix_alpha(a, vis)
    -- a: 0 (đặc) .. 255 (trong suốt); vis: 0..1 độ hiện chung
    return math.floor(255 - (255 - a) * vis + 0.5)
end

-- Dựng 1 event nhiều dòng, mỗi ký tự có thể có alpha / ký tự thay riêng.
-- char_fn(k, ch, w) -> (alpha 0..255, ký tự hiển thị, thẻ thêm hoặc nil); k đếm ký tự không phải
-- khoảng trắng, w đếm từ (1, 2, ...). Thẻ thêm (vd \\fscx\\fscy) ghi riêng cho từng ký tự.
local function build_char_event(header, vis, char_fn)
    local parts = {}
    local k, w, in_word = 0, 0, false
    for li, line in ipairs(text_lines()) do
        if li > 1 then parts[#parts + 1] = line.j and "\\h" or "\\N" end
        in_word = false
        local ctag = "\\c" .. ((line.c and line.c ~= "") and line.c or hex_to_ass_bgr(data.color))
        parts[#parts + 1] = "{" .. line_font_tag(line) .. string.format("\\fs%d%s}", tonumber(line.fs) or 80, ctag)
        local last_alpha = nil
        for _, ch in ipairs(utf8_chars(line.t or "")) do
            if ch == " " then
                parts[#parts + 1] = "\\h"
                in_word = false
            else
                k = k + 1
                if not in_word then w = w + 1; in_word = true end
                local a, shown, extra = char_fn(k, ch, w)
                a = mix_alpha(a, vis)
                if extra then
                    parts[#parts + 1] = string.format("{\\alpha&H%02X&%s}", a, extra)
                    last_alpha = a
                elseif a ~= last_alpha then
                    parts[#parts + 1] = string.format("{\\alpha&H%02X&}", a)
                    last_alpha = a
                end
                parts[#parts + 1] = ass_char(shown or ch)
            end
        end
    end
    return header .. table.concat(parts)
end

-- Chèn thẻ ngay sau khối thẻ đầu của dòng chữ (để ghi đè \\fsp/\\alpha có sẵn trong khối đầu).
local function inject_after_header(line, tags)
    local head, rest = line:match("^({[^}]-})(.*)$")
    if not head then return "{" .. tags .. "}" .. line end
    return head .. "{" .. tags .. "}" .. rest
end

-- Đếm số từ của toàn bộ chữ (cho hiệu ứng từng từ bật).
local function count_words()
    local n = 0
    for _, line in ipairs(text_lines()) do
        for _ in (line.t or ""):gmatch("%S+") do n = n + 1 end
    end
    return n
end

-- Pha hoạt cảnh 1 lần rồi giữ: luôn hiện thì lặp (chạy dur rồi nghỉ hold), bấm VÀO/RA thì chạy
-- 1 lần đúng lúc bấm VÀO.
local function anim_phase(now, dur, hold)
    if data.show_mode == "manual" then return now - live_change_time end
    return (now - last_change_time) % (dur + hold)
end

-- Ước lượng bề ngang chữ (px trên khung 1920) để hiệu ứng quét/mở chạy khớp chữ thật, không
-- phải quét cả màn hình. Không đo font thật (tốn CPU) — chữ hoa đậm rộng khoảng 0,62 cỡ chữ.
local function text_span(base_x)
    local w, row = 0, 0
    for li, line in ipairs(text_lines()) do
        local fs = tonumber(line.fs) or 80
        local n = #utf8_chars(line.t or "")
        if li > 1 and line.j then row = row + fs * 0.3 else row = 0 end  -- dòng cùng hàng cộng nối tiếp
        row = row + n * (fs * 0.62 * (tonumber(line.sx) or 100) / 100 + letter_spacing())
        w = math.max(w, row)
    end
    w = w * (tonumber(data.text_scale_x) or 100) / 100 * text_fit_factor_x()
    if data.pos_h == "left" then return base_x, base_x + w end
    if data.pos_h == "right" then return base_x - w, base_x end
    return base_x - w / 2, base_x + w / 2
end

-- Bố cục cho Lượn sóng: vị trí ngang (bút) của từng chữ trong dòng + bề ngang từng dòng, đo bằng
-- chính libass qua overlay ẩn (compute_bounds) — chỉ đo lại khi chữ/cỡ/khoảng cách/co giãn đổi.
-- mpv cũ không có compute_bounds thì ước lượng 0,62 × cỡ chữ như trước.
local wave_cache_key, wave_cache = nil, nil
local measure_ov = nil

local function ink_right(text)
    if not mp.create_osd_overlay then return nil end
    if not measure_ov then
        measure_ov = mp.create_osd_overlay("ass-events")
        measure_ov.hidden = true
        measure_ov.compute_bounds = true
    end
    measure_ov.res_x, measure_ov.res_y = screen_w, screen_h
    measure_ov.data = apply_line_scale(text)
    local ok, r = pcall(function() return measure_ov:update() end)
    if ok and type(r) == "table" and r.x1 then return r.x1 end
    return nil
end

local function wave_layout()
    local key = (data.ass or "") .. "|" .. scale_tag() .. "|" .. screen_w .. "x" .. screen_h
    if key == wave_cache_key and wave_cache then return wave_cache end
    local header = (data.ass or ""):match("^{[^}]-}") or "{}"
    local pre = "{\\an7\\pos(0,0)" .. scale_tag() .. "}" .. header
    local sx = select(1, scale_values())
    -- lines[r] = 1 hàng, gồm các đoạn (segs) nằm ngang: dòng "cùng hàng" (j) nối vào hàng trước.
    local lay = { lines = {}, widths = {}, chars = {} }
    local k, r = 0, 0
    local prefix, est = {}, 0
    for li, line in ipairs(text_lines()) do
        local fs = tonumber(line.fs) or 80
        local head = "{" .. line_font_tag(line) .. string.format("\\fs%d\\c%s}", fs,
            (line.c and line.c ~= "") and line.c or hex_to_ass_bgr(data.color))
        local step = fs * 0.62 * sx / 100 + letter_spacing()
        if li == 1 or not line.j then
            if r > 0 then lay.widths[r] = ink_right(pre .. table.concat(prefix)) or est end
            r = r + 1
            lay.lines[r] = { segs = {} }
            prefix, est = {}, 0
        else
            prefix[#prefix + 1] = "\\h"
            est = est + step * 0.5
        end
        local row = lay.lines[r]
        row.segs[#row.segs + 1] = head
        local sidx = #row.segs
        prefix[#prefix + 1] = head
        for _, ch in ipairs(utf8_chars(line.t or "")) do
            local a = ass_char(ch)
            prefix[#prefix + 1] = a
            if ch ~= " " then
                k = k + 1
                local x
                local r1 = ink_right(pre .. table.concat(prefix))
                local r2 = r1 and ink_right(pre .. head .. a)
                if r1 and r2 then x = r1 - r2 else x = est end
                lay.chars[#lay.chars + 1] = { line = r, seg = sidx, ch = a, x = x, k = k }
            end
            est = est + step
        end
    end
    if r > 0 then lay.widths[r] = ink_right(pre .. table.concat(prefix)) or est end
    wave_cache_key, wave_cache = key, lay
    return lay
end

local function count_chars()
    local n = 0
    for _, line in ipairs(text_lines()) do
        for _, ch in ipairs(utf8_chars(line.t or "")) do
            if ch ~= " " then n = n + 1 end
        end
    end
    return n
end

function check_file()
    local ok, err = pcall(check_file_impl)
    if not ok then mp.msg.error("VJ Text check_file loi: " .. tostring(err)) end
end

function check_file_impl()
    update_screen_size()
    local ok, file = pcall(io.open, JSON_PATH, "r")
    if not ok or not file then return end
    local content = file:read("*all")
    file:close()

    if content == "" then return end
    if content == current_raw then
        apply_video_mapping(data, false)
        apply_scale_mode(data.scale_mode, false)
        return
    end

    local json = utils.parse_json(content)
    if not json then return end  -- JSON lỗi/đọc dở -> bỏ qua, giữ frame cũ, thử lại lần sau
    current_raw = content

    if json.effect ~= data.effect or json.ass ~= data.ass then
        blink_state = true
        last_change_time = mp.get_time()
        if json.effect == "scroll_left" or json.effect == "scroll_right" then
            scroll_start_time = mp.get_time()
        end
    end

    -- Lần đọc đầu (vừa bật máy) thì không chạy hiệu ứng VÀO/RA, hiện đúng trạng thái đã lưu.
    if loaded_once and (json.text_live ~= data.text_live or json.show_mode ~= data.show_mode) then
        live_change_time = mp.get_time()
    end
    loaded_once = true

    apply_video_mapping(json, false)
    apply_scale_mode(json.scale_mode, false)

    data = json
    data.pos_v = data.pos_v or "bottom"
    data.pos_h = data.pos_h or "center"
    data.pos_margin = data.pos_margin or 80
    data.text_color_mode = data.text_color_mode == "rainbow" and "rainbow" or "fixed"
    data.color_cycle_seconds = tonumber(data.color_cycle_seconds) or 24
    data.color_cycle_seconds = math.max(3, math.min(120, data.color_cycle_seconds))
    -- Giới hạn tốc độ nhấp nháy để tránh strobe khó chịu ở speed cao (>= ~4Hz đủ nhanh, không cần strobe 20Hz)
    data.speed = math.max(1, math.min(10, data.speed or 5))
    -- Hàng nào đổi chữ / đổi hiệu ứng thì chạy lại hiệu ứng của riêng hàng đó.
    if type(data.rows) == "table" then
        local t = mp.get_time()
        for i, r in ipairs(data.rows) do
            local st = row_state[i]
            local eff = (type(r.effect) == "string" and r.effect ~= "") and r.effect or data.effect
            if not st then
                st = { lct = t, sst = t }; row_state[i] = st
            elseif st.ass ~= r.ass or st.eff ~= eff then
                st.lct, st.sst = t, t
            end
            st.ass, st.eff = r.ass, eff
        end
        for i = #data.rows + 1, #row_state do row_state[i] = nil end
    else
        row_state = {}
    end
end

-- Vẽ chữ theo hiệu ứng của `data` vào `ass` (đã new_event). Tách riêng để bố cục nhiều hàng
-- (Tiêu đề + tên) vẽ mỗi hàng 1 lần với hiệu ứng riêng của hàng đó.
local function render_effect(ass, an, base_x, base_y, box_x1, box_y1, box_x2, box_y2, vis, now)
    local text_hue = nil
    local text_bgr = nil
    local color_frame = math.floor(mp.get_time() * 10)
    if data.text_color_mode == "rainbow" then
        local elapsed = color_frame / 10
        text_hue = (elapsed % data.color_cycle_seconds) * 360 / data.color_cycle_seconds
        text_bgr = hsv_to_ass_bgr(text_hue)
    elseif data.effect == "rainbow_cycle" then
        text_hue = (color_frame / 10 * data.speed * 40) % 360
        text_bgr = hsv_to_ass_bgr(text_hue)
    end
    local outline_bgr = nil
    if data.border == "rainbow_outline" then
        outline_bgr = text_hue and hsv_to_ass_bgr(text_hue + 180) or rainbow_outline_color()
    end

    if data.effect == "scroll_left" then
        -- FIX: chuyển sang tính vị trí THUẦN THEO THỜI GIAN THỰC (mp.get_time()) thay vì
        -- lùi 1 khoảng cố định mỗi lần hàm được gọi. Timer của mpv không đảm bảo chạy đúng
        -- tuyệt đối 60 lần/giây (dao động do decode video, IPC...), nên cách tính cũ khiến
        -- chữ chạy lúc nhanh lúc chậm = giật. Cách mới: vị trí là hàm số của elapsed time,
        -- luôn mượt bất kể timer có dao động bao nhiêu, đúng chuẩn animation loop chuyên nghiệp.
        -- Cuộn giờ chạy TRONG vùng hiển thị chữ (box_x1..box_x2) thay vì toàn màn hình, để
        -- né phần LED bị che nếu người dùng thu hẹp vùng.
        local an_scroll = an_code(data.pos_v, "left")
        local px_per_sec = data.speed * 130
        local travel = (box_x2 - box_x1) + 3000
        local elapsed = mp.get_time() - scroll_start_time
        local pos = box_x2 - ((elapsed * px_per_sec) % travel)
        ass:pos(pos, base_y)
        ass:append(string.format("{\\an%d%s}", an_scroll, scale_tag()) .. inject_fade(apply_border_style(data.ass, outline_bgr, text_bgr)))

    elseif data.effect == "scroll_right" then
        local an_scroll = an_code(data.pos_v, "left")
        local px_per_sec = data.speed * 130
        local travel = (box_x2 - box_x1) + 1500
        local elapsed = mp.get_time() - scroll_start_time
        local pos = box_x1 - 1500 + ((elapsed * px_per_sec) % travel)
        ass:pos(pos, base_y)
        ass:append(string.format("{\\an%d%s}", an_scroll, scale_tag()) .. inject_fade(apply_border_style(data.ass, outline_bgr, text_bgr)))

    elseif data.effect == "blink" then
        -- FIX: nhấp nháy cũng chuyển sang tính theo thời gian thực (giống scroll ở trên) thay vì
        -- đếm số lần draw_marquee được gọi — tránh nhịp nháy không đều khi timer dao động.
        local period = math.max(8 / 60, (30 / data.speed) / 60)  -- giây, tương đương công thức cũ theo frame @60fps
        local elapsed = mp.get_time() - last_change_time
        blink_state = (math.floor(elapsed / period) % 2 == 0)
        if not blink_state then
            return  -- nửa chu kỳ tắt: không vẽ gì
        end
        ass:pos(base_x, base_y)
        ass:append(string.format("{\\an%d%s}", an, scale_tag()) .. inject_fade(apply_border_style(data.ass, outline_bgr, text_bgr)))

    elseif data.effect == "char_pop" then
        -- Lượn sóng: từng chữ nhấp nhô theo sóng sin, mỗi chữ 1 event riêng (\\pos chỉ áp được cho cả
        -- event). Vị trí từng chữ lấy từ wave_layout(): đo thật bằng libass 1 lần mỗi khi đổi chữ,
        -- nên chữ xếp đúng như chữ tĩnh (đúng độ rộng từng chữ, khoảng cách chữ, nhiều dòng).
        -- Event của mỗi chữ chỉ có chữ đó + khoảng trắng giữ chỗ các dòng khác -> vẽ nhẹ như bản cũ.
        local lay = wave_layout()
        local size = tonumber(data.size) or 80
        local amp = size * 0.22 * (tonumber(data.text_scale_y) or 100) / 100
        local header = apply_border_style(data.ass:match("^{[^}]-}") or "{}", outline_bgr, text_bgr)
        local an_left = an - ((an - 1) % 3)  -- cùng hàng dọc với \\an đang chọn, neo trái
        local col = (an - 1) % 3            -- 0 trái, 1 giữa, 2 phải
        local atag = vis < 1 and string.format("\\alpha&H%02X&", mix_alpha(0, vis)) or ""
        for _, c in ipairs(lay.chars) do
            local lw = lay.widths[c.line]
            local x0 = base_x
            if col == 1 then x0 = base_x - lw / 2 elseif col == 2 then x0 = base_x - lw end
            local dy = math.sin(now * data.speed * 2 + c.k * 0.5) * amp
            dy = math.floor(dy / 2 + 0.5) * 2
            -- Hàng của chữ: chữ đó + khoảng trắng giữ chỗ theo phông/cỡ các đoạn khác trong hàng
            -- (để hàng cao đúng như chữ tĩnh); các hàng khác chỉ có khoảng trắng giữ chỗ.
            local body = {}
            for li, ln in ipairs(lay.lines) do
                if li > 1 then body[#body + 1] = "\\N" end
                if li == c.line then
                    body[#body + 1] = ln.segs[c.seg] .. c.ch
                    for si, sh in ipairs(ln.segs) do
                        if si ~= c.seg then body[#body + 1] = sh .. "\\h" end
                    end
                else
                    for _, sh in ipairs(ln.segs) do body[#body + 1] = sh .. "\\h" end
                end
            end
            local line = header .. table.concat(body)
            if text_bgr then line = line:gsub("\\c" .. hex_to_ass_bgr(data.color), "\\c" .. text_bgr) end
            ass:new_event()
            ass:pos(x0 + c.x, base_y + dy)
            ass:append(string.format("{\\an%d%s%s}", an_left, scale_tag(), atag) .. line)
        end

    elseif data.effect == "zoom" then
        local scale_factor = 100 + math.sin(mp.get_time() * data.speed) * 20
        ass:pos(base_x, base_y)
        ass:append(string.format("{\\an%d%s}", an, scale_tag(scale_factor, scale_factor)) .. inject_fade(apply_border_style(data.ass, outline_bgr, text_bgr)))

    elseif data.effect == "bounce" then
        -- Nảy như quả bóng: abs(sin) luôn dương -> rơi xuống rồi nảy lên, không trôi ngang.
        local t = mp.get_time()
        local phase = math.abs(math.sin(t * data.speed * 1.3))
        local amplitude = 26 + data.speed * 4
        local squash = 1 + (1 - phase) * 0.08  -- hơi bẹp ngang lúc chạm "đất" cho có lực
        ass:pos(base_x, base_y - phase * amplitude)
        ass:append(string.format("{\\an%d%s}", an, scale_tag(100 * squash, 100 / squash)) .. inject_fade(apply_border_style(data.ass, outline_bgr, text_bgr)))

    elseif data.effect == "shake" then
        -- Rung lắc nhanh 2 trục, biên độ nhỏ, tần số cao -> cảm giác "impact/energetic".
        local t = mp.get_time()
        local amp = 3 + data.speed * 0.8
        local dx = math.sin(t * data.speed * 16) * amp
        local dy = math.cos(t * data.speed * 13) * amp * 0.6
        ass:pos(base_x + dx, base_y + dy)
        ass:append(string.format("{\\an%d%s}", an, scale_tag()) .. inject_fade(apply_border_style(data.ass, outline_bgr, text_bgr)))

    elseif data.effect == "rainbow_cycle" then
        -- Đổi màu cầu vồng liên tục -> phải dựng lại tag màu mỗi khung hình, không dùng
        -- màu cố định đã "nướng" sẵn trong data.ass.
        local t = mp.get_time()
        -- Dùng luôn data.ass (đúng chữ đang chọn, đủ dòng / phông / cỡ của bố cục nhiều dòng như
        -- Phông cưới) rồi bỏ màu từng dòng, đặt 1 màu cầu vồng chung ở đầu.
        local hue = (t * data.speed * 40) % 360
        local bgr = text_bgr or hsv_to_ass_bgr(hue)
        local body = (data.ass or ""):gsub("\\1?c&H%x+&", "")
        ass:pos(base_x, base_y)
        ass:append(string.format("{\\an%d%s\\c%s}", an, scale_tag(), bgr) .. inject_fade(apply_border_style(body, outline_bgr, text_bgr)))

    elseif data.effect == "typewriter" then
        -- Gõ chữ dần từng ký tự rồi giữ nguyên một lúc, có con trỏ nhấp nháy, sau đó lặp lại.
        local t = mp.get_time()
        local text = display_text()   -- giữ xuống dòng của bố cục nhiều dòng
        local chars = utf8_chars(text)
        local total = math.max(1, #chars)
        local reveal_dur = total / (data.speed * 1.8) + 0.15
        local hold = 1.6
        local cycle = reveal_dur + hold
        local phase = t % cycle
        local visible
        if phase < reveal_dur then
            visible = math.floor((phase / reveal_dur) * total) + 1
        else
            visible = total
        end
        visible = math.min(total, math.max(0, visible))
        local shown = {}
        for i = 1, visible do table.insert(shown, chars[i]) end
        local cursor = ""
        if phase < reveal_dur and math.floor(t * 4) % 2 == 0 then cursor = "|" end
        local safe = table.concat(shown):gsub("\\", "\\\\"):gsub("{", "｛"):gsub("}", "｝"):gsub(" ", "\\h"):gsub("\n", "\\N")
        ass:pos(base_x, base_y)
        ass:append(string.format("{\\an%d%s}", an, scale_tag()) .. apply_border_style(data.ass:match("^{[^}]-}"), outline_bgr, text_bgr) .. safe .. cursor)

    elseif data.effect == "slide_in" then
        -- Trượt từ ngoài vùng hiển thị vào đúng vị trí rồi dừng, giữ 1 lúc, lặp lại (kiểu
        -- lower-third của phần mềm VJ chuyên nghiệp) — dùng ease-out-cubic cho mượt, không
        -- giật cục. Khoảng cách trượt tính theo BỀ RỘNG VÙNG (không phải toàn màn hình) để
        -- luôn khớp tỉ lệ dù vùng hiển thị chữ được thu hẹp.
        local t = mp.get_time()
        local slide_dur = math.max(0.35, 1.4 - data.speed * 0.1)
        local hold = 2.2
        local cycle = slide_dur + hold
        local phase = t % cycle
        local progress = math.min(1, phase / slide_dur)
        local eased = 1 - (1 - progress) ^ 3
        local box_width = box_x2 - box_x1
        local start_offset = (data.pos_h == "left") and -box_width * 0.55 or box_width * 0.55
        local x = base_x + start_offset * (1 - eased)
        ass:pos(x, base_y)
        ass:append(string.format("{\\an%d%s}", an, scale_tag()) .. inject_fade(apply_border_style(data.ass, outline_bgr, text_bgr)))

    elseif data.effect == "chase" then
        -- Vệt sáng chạy qua từng chữ, các chữ khác mờ — như đèn chase. Chỉ đổi chuỗi khi vệt
        -- sáng bước sang chữ kế (vài chục lần/giây tuỳ tốc độ), không vẽ lại mỗi khung.
        local n = math.max(1, count_chars())
        local width = math.max(1, math.min(8, tonumber(data.chase_width) or 2))
        local rate = 2 + data.speed * 1.6            -- chữ/giây
        local period = n + width + 2
        local pos = math.floor(now * rate) % period  -- đầu vệt sáng
        local header = apply_border_style(data.ass:match("^{[^}]-}") or "{}", outline_bgr, text_bgr)
        local line = build_char_event(header, vis, function(k)
            if k <= pos and k > pos - width then return 0 end
            return 0xB0
        end)
        if text_bgr then line = line:gsub("\\c" .. hex_to_ass_bgr(data.color), "\\c" .. text_bgr) end
        ass:pos(base_x, base_y)
        ass:append(string.format("{\\an%d%s}", an, scale_tag()) .. line)

    elseif data.effect == "decode" then
        -- Từng chữ quay ký tự ngẫu nhiên rồi khoá đúng chữ, trái sang phải. Chế độ luôn hiện:
        -- giải mã xong giữ 3 giây rồi lặp. Chế độ bấm VÀO/RA: chỉ giải mã 1 lần lúc bấm VÀO.
        local n = math.max(1, count_chars())
        local per = math.max(0.025, 0.12 - data.speed * 0.009)
        local reveal = n * per + 0.35
        local phase
        if data.show_mode == "manual" then
            phase = now - live_change_time
        else
            phase = (now - (last_change_time or 0)) % (reveal + 3.0)
        end
        local step = math.floor(now * 15)            -- ký tự ngẫu nhiên đổi 15 lần/giây
        local header = apply_border_style(data.ass:match("^{[^}]-}") or "{}", outline_bgr, text_bgr)
        local line = build_char_event(header, vis, function(k, ch)
            if phase >= 0.35 + k * per then return 0, ch end
            local r = hash01(step, k)
            return 0x30, DECODE_POOL[math.floor(r * #DECODE_POOL) + 1]
        end)
        if text_bgr then line = line:gsub("\\c" .. hex_to_ass_bgr(data.color), "\\c" .. text_bgr) end
        ass:pos(base_x, base_y)
        ass:append(string.format("{\\an%d%s}", an, scale_tag()) .. line)

    elseif data.effect == "breathe" then
        -- Thở sáng: cả dòng mờ đi rồi sáng lại thật chậm. Độ mờ làm tròn theo bậc nên chuỗi
        -- chỉ đổi vài chục lần/giây, Pi không phải dựng lại chữ liên tục.
        local period = math.max(1.2, 6.5 - data.speed * 0.5)
        local p = (1 - math.cos((now - last_change_time) * 2 * math.pi / period)) / 2
        local a = math.floor(p * 0xB0 / 8 + 0.5) * 8
        ass:pos(base_x, base_y)
        ass:append(string.format("{\\an%d%s\\alpha&H%02X&}", an, scale_tag(), mix_alpha(a, vis))
            .. apply_border_style(data.ass, outline_bgr, text_bgr))

    elseif data.effect == "neon_flicker" then
        -- Neon chập chờn: phần lớn thời gian sáng đứng, thỉnh thoảng tắt/mờ chớp nhoáng như bóng
        -- neon sắp hỏng. Lúc vừa đổi chữ thì "khởi động" chập chờn mạnh trong 0,8 giây.
        local slot = math.floor(now * 14)
        local r = hash01(slot, 7.31)
        local k = data.speed / 5
        local a = 0
        if now - last_change_time < 0.8 then
            if r < 0.45 then a = 0xE8 elseif r < 0.6 then a = 0x90 end
        elseif r < 0.05 * k then a = 0xE8
        elseif r < 0.10 * k then a = 0x90
        elseif r < 0.14 * k then a = 0x50 end
        ass:pos(base_x, base_y)
        ass:append(string.format("{\\an%d%s\\alpha&H%02X&}", an, scale_tag(), mix_alpha(a, vis))
            .. apply_border_style(data.ass, outline_bgr, text_bgr))

    elseif data.effect == "sweep" then
        -- Quét sáng: một dải sáng trắng lướt ngang qua chữ rồi nghỉ. Dải sáng là bản sao chữ màu
        -- trắng bị cắt (\clip) theo khung hẹp — chỉ 2 lớp chữ, không vẽ từng ký tự.
        local line = apply_border_style(data.ass, outline_bgr, text_bgr)
        ass:pos(base_x, base_y)
        ass:append(string.format("{\\an%d%s}", an, scale_tag()) .. inject_fade(line))
        local tx1, tx2 = text_span(base_x)
        local tw = tx2 - tx1
        local band = math.max(40, tw * 0.18)
        local dur = math.max(0.5, 2.0 - data.speed * 0.14)
        local ph = (now - last_change_time) % (dur + 1.4)
        if ph < dur then
            local cx = tx1 - band + (tw + 2 * band) * (ph / dur)
            local hl = line:gsub("\\c&H%x%x%x%x%x%x&", "\\c&HFFFFFF&")
            ass:new_event()
            ass:pos(base_x, base_y)
            ass:append(string.format("{\\an%d%s\\clip(%d,0,%d,%d)}", an, scale_tag(),
                math.floor(cx - band / 2), math.floor(cx + band / 2), screen_h) .. hl)
        end

    elseif data.effect == "split_reveal" then
        -- Mở từ giữa: chữ lộ dần từ giữa ra 2 bên (neo trái/phải thì lộ từ mép đó), giữ rồi lặp.
        -- Chế độ bấm VÀO/RA: chỉ mở 1 lần lúc bấm VÀO.
        local dur = math.max(0.35, 1.6 - data.speed * 0.12)
        local phase
        if data.show_mode == "manual" then
            phase = now - live_change_time
        else
            phase = (now - last_change_time) % (dur + 2.6)
        end
        local p = math.min(1, math.max(0, phase / dur))
        local e = p * p * (3 - 2 * p)  -- nhanh dần rồi chậm dần
        local clip = ""
        if p < 1 then
            local tx1, tx2 = text_span(base_x)
            local pad = 30
            local x1, x2
            if data.pos_h == "left" then
                x1, x2 = 0, tx1 + (tx2 - tx1 + pad) * e
            elseif data.pos_h == "right" then
                x1, x2 = tx2 - (tx2 - tx1 + pad) * e, screen_w
            else
                local half = ((tx2 - tx1) / 2 + pad) * e
                x1, x2 = base_x - half, base_x + half
            end
            clip = string.format("\\clip(%d,0,%d,%d)", math.floor(x1), math.ceil(x2), screen_h)
        end
        ass:pos(base_x, base_y)
        ass:append(string.format("{\\an%d%s%s}", an, scale_tag(), clip) .. apply_border_style(data.ass, outline_bgr, text_bgr))

    elseif data.effect == "flip" then
        -- Lật chữ: đứng yên một lúc rồi lật như tấm thẻ (co bề ngang về 0 rồi mở lại, 2 lần).
        -- Dùng co giãn ngang phẳng thay cho xoay 3D: không méo phối cảnh, Pi vẽ nhẹ hơn.
        local flip_dur = math.max(0.35, 1.1 - data.speed * 0.07)
        local ph = (now - last_change_time) % (flip_dur + 2.4)
        local sx = 100
        if ph < flip_dur then
            local c = math.abs(math.cos(ph / flip_dur * 2 * math.pi))
            sx = math.max(2, math.floor(c * 50 + 0.5) * 2)
        end
        ass:pos(base_x, base_y)
        ass:append(string.format("{\\an%d%s}", an, scale_tag(sx, 100)) .. inject_fade(apply_border_style(data.ass, outline_bgr, text_bgr)))

    elseif data.effect == "glitch" then
        -- Nhiễu glitch: đứng yên, cứ vài giây giật nhiễu ~0,2 giây (tách màu đỏ/xanh lệch nhau +
        -- một lát cắt ngang bị xô lệch). Ngoài lúc giật, chuỗi không đổi nên không tốn CPU.
        local line = apply_border_style(data.ass, outline_bgr, text_bgr)
        local every = math.max(0.7, 3.4 - data.speed * 0.27)
        local tb = (now - last_change_time) % every
        if tb >= 0.22 then
            ass:pos(base_x, base_y)
            ass:append(string.format("{\\an%d%s}", an, scale_tag()) .. inject_fade(line))
        else
            local slot = math.floor(now * 20)
            local size = tonumber(data.size) or 80
            local off = math.floor(size * (0.04 + hash01(slot, 2.7) * 0.06) + 0.5)
            local dx = math.floor((hash01(slot, 5.3) - 0.5) * size * 0.5 + 0.5)
            local function tint(col)
                return line:gsub("\\c&H%x%x%x%x%x%x&", "\\c" .. col):gsub("\\3c&H%x%x%x%x%x%x&", "\\3c" .. col)
            end
            local ca = mix_alpha(0x60, vis)
            ass:pos(base_x - off, base_y)
            ass:append(string.format("{\\an%d%s\\alpha&H%02X&}", an, scale_tag(), ca) .. tint("&H0000FF&"))
            ass:new_event()
            ass:pos(base_x + off, base_y)
            ass:append(string.format("{\\an%d%s\\alpha&H%02X&}", an, scale_tag(), ca) .. tint("&HFFFF00&"))
            -- bản chính bị khoét 1 dải ngang, dải đó vẽ lại lệch sang bên
            local sy = math.floor(box_y1 + hash01(slot, 8.9) * (box_y2 - box_y1))
            local sh = math.floor(size * 0.35)
            ass:new_event()
            ass:pos(base_x, base_y)
            ass:append(string.format("{\\an%d%s\\iclip(0,%d,%d,%d)}", an, scale_tag(), sy, screen_w, sy + sh) .. line)
            ass:new_event()
            ass:pos(base_x + dx, base_y)
            ass:append(string.format("{\\an%d%s\\clip(0,%d,%d,%d)}", an, scale_tag(), sy, screen_w, sy + sh) .. line)
        end

    elseif data.effect == "tracking_in" then
        -- Giãn chữ khép vào (kiểu typo quảng cáo): các chữ cách xa nhau, mờ, rồi khép dần về đúng
        -- khoảng cách đã chọn và rõ hẳn. Chỉ đổi \\fsp + độ mờ của cả dòng, không vẽ từng ký tự.
        local dur = math.max(0.5, 1.9 - data.speed * 0.13)
        local ph = anim_phase(now, dur, 2.6)
        local p = math.min(1, math.max(0, ph / dur))
        local e = 1 - (1 - p) ^ 3
        local size = tonumber(data.size) or 80
        local sp = math.floor(letter_spacing() + size * 0.9 * (1 - e) + 0.5)
        local a = math.floor((1 - math.min(1, p * 1.6)) * 0xFF / 8 + 0.5) * 8
        if a > 0xFF then a = 0xFF end
        local line = apply_border_style(data.ass, outline_bgr, text_bgr)
        ass:pos(base_x, base_y)
        ass:append(string.format("{\\an%d%s}", an, scale_tag())
            .. inject_after_header(line, string.format("\\fsp%d\\alpha&H%02X&", sp, mix_alpha(a, vis))))

    elseif data.effect == "stamp" then
        -- Đóng dấu: chữ to gấp 3 rơi đập xuống đúng chỗ (nhanh dần), nảy nhẹ khi chạm rồi đứng yên.
        local dur = math.max(0.18, 0.5 - data.speed * 0.03)
        local ph = anim_phase(now, dur + 0.12, 2.6)
        local s, a = 100, 0
        if ph < dur then
            local p = math.max(0, ph / dur)
            s = 100 + 220 * (1 - p * p)
            a = math.floor((1 - math.min(1, p * 2.5)) * 0xC0 / 8 + 0.5) * 8
        elseif ph < dur + 0.12 then
            s = 100 - 7 * math.sin((ph - dur) / 0.12 * math.pi)
        end
        s = math.floor(s / 2 + 0.5) * 2
        ass:pos(base_x, base_y)
        ass:append(string.format("{\\an%d%s\\alpha&H%02X&}", an, scale_tag(s, s), mix_alpha(a, vis))
            .. apply_border_style(data.ass, outline_bgr, text_bgr))

    elseif data.effect == "word_pop" then
        -- Từng từ bật ra: từ trái sang phải, mỗi từ phóng từ nhỏ lên hơi quá cỡ rồi về đúng cỡ.
        local nw = math.max(1, count_words())
        local per = math.max(0.1, 0.45 - data.speed * 0.03)
        local pop = 0.32
        local total = (nw - 1) * per + pop
        local ph = anim_phase(now, total, 2.6)
        local bsx, bsy = scale_values()
        local header = apply_border_style(data.ass:match("^{[^}]-}") or "{}", outline_bgr, text_bgr)
        -- Bề ngang mỗi từ giữ nguyên ngay từ đầu (từ chưa ra thì trong suốt) để cả dòng không xô
        -- lệch khi từng từ hiện; từ đang bật chỉ giãn dọc vượt cỡ rồi về + rõ dần.
        local line = build_char_event(header, vis, function(k, ch, w)
            local p = (ph - (w - 1) * per) / pop
            if p <= 0 then return 0xFF, ch, string.format("\\fscx%.0f\\fscy0", bsx) end
            if p >= 1 then return 0, ch, string.format("\\fscx%.0f\\fscy%.0f", bsx, bsy) end
            local q = p - 1
            local f = 1 + 2.70158 * q ^ 3 + 1.70158 * q ^ 2  -- vượt cỡ ~10% rồi về
            f = math.floor(f * 50 + 0.5) / 50
            local a = math.floor((1 - math.min(1, p * 2)) * 0xC0 / 16 + 0.5) * 16
            return a, ch, string.format("\\fscx%.0f\\fscy%.0f", bsx, bsy * f)
        end)
        if text_bgr then line = line:gsub("\\c" .. hex_to_ass_bgr(data.color), "\\c" .. text_bgr) end
        ass:pos(base_x, base_y)
        ass:append(string.format("{\\an%d%s}", an, scale_tag()) .. line)

    elseif data.effect == "grow_up" then
        -- Chữ mọc lên: từng chữ cao dần từ chân lên (giãn dọc 0 -> 100%), lần lượt trái sang phải.
        local n = math.max(1, count_chars())
        local per = math.max(0.03, 0.11 - data.speed * 0.008)
        local grow = 0.28
        local total = (n - 1) * per + grow
        local ph = anim_phase(now, total, 2.6)
        local bsx, bsy = scale_values()
        local header = apply_border_style(data.ass:match("^{[^}]-}") or "{}", outline_bgr, text_bgr)
        local line = build_char_event(header, vis, function(k, ch)
            local p = (ph - (k - 1) * per) / grow
            if p <= 0 then return 0xFF, ch, string.format("\\fscx%.0f\\fscy0", bsx) end
            if p >= 1 then return 0, ch, string.format("\\fscx%.0f\\fscy%.0f", bsx, bsy) end
            local e = 1 - (1 - p) ^ 2
            e = math.floor(e * 20 + 0.5) / 20
            return 0, ch, string.format("\\fscx%.0f\\fscy%.0f", bsx, bsy * e)
        end)
        if text_bgr then line = line:gsub("\\c" .. hex_to_ass_bgr(data.color), "\\c" .. text_bgr) end
        ass:pos(base_x, base_y)
        ass:append(string.format("{\\an%d%s}", an, scale_tag()) .. line)

    elseif data.effect == "beat_pulse" then
        -- Đập theo nhịp: cứ mỗi nhịp chữ phình to đột ngột rồi xẹp dần (như loa đập bass), kèm một
        -- lớp chớp trắng ngắn ngay lúc đập. Nhịp nhanh dần theo tốc độ (72..180 nhịp/phút).
        local beat = 60 / (60 + data.speed * 12)
        local ph = ((now - last_change_time) % beat) / beat
        local k = math.exp(-ph * 7)
        local s = math.floor((100 + 18 * k) / 2 + 0.5) * 2
        local line = apply_border_style(data.ass, outline_bgr, text_bgr)
        ass:pos(base_x, base_y)
        ass:append(string.format("{\\an%d%s}", an, scale_tag(s, s)) .. inject_fade(line))
        local fa = math.floor((1 - k) * 0xFF / 16 + 0.5) * 16
        if fa < 0xF0 then
            local fl = line:gsub("\\c&H%x%x%x%x%x%x&", "\\c&HFFFFFF&")
            fl = fl:gsub("\\bord[%d%.]+", ""):gsub("\\shad[%d%.]+", ""):gsub("\\blur[%d%.]+", "")
            ass:new_event()
            ass:pos(base_x, base_y)
            ass:append(string.format("{\\an%d%s\\bord0\\shad0\\alpha&H%02X&}", an, scale_tag(s, s),
                mix_alpha(math.min(255, fa + 0x18), vis)) .. fl)
        end

    elseif data.effect == "rgb_split" then
        -- Tách màu RGB: 2 bóng đỏ / xanh lơ lệch hai bên chữ, độ lệch trôi qua lại êm (khác Nhiễu
        -- glitch chỉ giật chớp nhoáng). Chữ chính nằm trên cùng nên vẫn đọc rõ.
        local line = apply_border_style(data.ass, outline_bgr, text_bgr)
        local size = tonumber(data.size) or 80
        local t = now - last_change_time
        local w = 0.5 + 0.5 * math.sin(t * (0.8 + data.speed * 0.35))
        local dx = math.floor(size * (0.025 + 0.05 * w) + 0.5)
        local dy = math.floor(size * 0.02 * math.sin(t * (0.5 + data.speed * 0.2)) + 0.5)
        local function tint(col)
            local s = line:gsub("\\c&H%x%x%x%x%x%x&", "\\c" .. col)
            s = s:gsub("\\3c&H%x%x%x%x%x%x&", "\\3c" .. col)
            return s
        end
        local ca = mix_alpha(0x40, vis)
        ass:pos(base_x - dx, base_y - dy)
        ass:append(string.format("{\\an%d%s\\alpha&H%02X&}", an, scale_tag(), ca) .. tint("&H0000FF&"))
        ass:new_event()
        ass:pos(base_x + dx, base_y + dy)
        ass:append(string.format("{\\an%d%s\\alpha&H%02X&}", an, scale_tag(), ca) .. tint("&HFFFF00&"))
        ass:new_event()
        ass:pos(base_x, base_y)
        ass:append(string.format("{\\an%d%s}", an, scale_tag()) .. inject_fade(line))

    elseif data.effect == "echo_trail" then
        -- Vệt bóng: chữ đung đưa ngang, để lại 3 bóng mờ dần phía sau (kiểu motion trail VJ).
        local line = apply_border_style(data.ass, outline_bgr, text_bgr)
        local size = tonumber(data.size) or 80
        local amp = math.min(size * 0.6, 90)
        local w = 0.6 + data.speed * 0.25
        local function xat(t)
            return math.floor(math.sin((t - last_change_time) * w) * amp + 0.5)
        end
        local ga = { 0x98, 0xB8, 0xD8 }
        for i = 3, 1, -1 do
            if i < 3 then ass:new_event() end
            ass:pos(base_x + xat(now - 0.08 * i), base_y)
            ass:append(string.format("{\\an%d%s\\alpha&H%02X&}", an, scale_tag(), mix_alpha(ga[i], vis)) .. line)
        end
        ass:new_event()
        ass:pos(base_x + xat(now), base_y)
        ass:append(string.format("{\\an%d%s}", an, scale_tag()) .. inject_fade(line))

    elseif data.effect == "color_wave" then
        -- Sóng màu: dải màu cầu vồng chạy ngang qua từng chữ (mỗi chữ lệch màu với chữ bên cạnh).
        -- Màu làm tròn 10 độ, đổi 15 lần/giây -> nhẹ.
        local tq = math.floor(now * 15) / 15
        local header = apply_border_style(data.ass:match("^{[^}]-}") or "{}", outline_bgr, nil)
        local line = build_char_event(header, vis, function(k, ch)
            local h = math.floor((k * 22 - tq * (40 + data.speed * 25)) / 10) * 10
            return 0, ch, "\\c" .. hsv_to_ass_bgr(h % 360)
        end)
        ass:pos(base_x, base_y)
        ass:append(string.format("{\\an%d%s}", an, scale_tag()) .. line)

    elseif data.effect == "letter_drop" then
        -- Rơi từng chữ: lần lượt từng chữ rơi từ trên xuống, nảy nhẹ khi chạm chỗ, rồi đứng yên.
        local n = math.max(1, count_chars())
        local per = math.max(0.03, 0.12 - data.speed * 0.009)
        local fall = 0.5
        local total = (n - 1) * per + fall
        local ph = anim_phase(now, total, 2.6)
        if ph >= total then
            ass:pos(base_x, base_y)
            ass:append(string.format("{\\an%d%s\\alpha&H%02X&}", an, scale_tag(), mix_alpha(0, vis))
                .. apply_border_style(data.ass, outline_bgr, text_bgr))
        else
            local size = tonumber(data.size) or 80
            local lay = wave_layout()
            local header = apply_border_style(data.ass:match("^{[^}]-}") or "{}", outline_bgr, text_bgr)
            local an_left = an - ((an - 1) % 3)
            local col = (an - 1) % 3
            local first = true
            for _, c in ipairs(lay.chars) do
                local p = (ph - (c.k - 1) * per) / fall
                if p > 0 then
                    p = math.min(1, p)
                    local b  -- easeOutBounce
                    if p < 1 / 2.75 then b = 7.5625 * p * p
                    elseif p < 2 / 2.75 then local q = p - 1.5 / 2.75; b = 7.5625 * q * q + 0.75
                    elseif p < 2.5 / 2.75 then local q = p - 2.25 / 2.75; b = 7.5625 * q * q + 0.9375
                    else local q = p - 2.625 / 2.75; b = 7.5625 * q * q + 0.984375 end
                    local dy = math.floor(-(1 - b) * size * 1.6 / 2 + 0.5) * 2
                    local a = math.floor((1 - math.min(1, p * 3)) * 0xFF / 16 + 0.5) * 16
                    if a > 0xFF then a = 0xFF end
                    local lw = lay.widths[c.line]
                    local x0 = base_x
                    if col == 1 then x0 = base_x - lw / 2 elseif col == 2 then x0 = base_x - lw end
                    local body = {}
                    for li, ln in ipairs(lay.lines) do
                        if li > 1 then body[#body + 1] = "\\N" end
                        if li == c.line then
                            body[#body + 1] = ln.segs[c.seg] .. c.ch
                            for si, sh in ipairs(ln.segs) do
                                if si ~= c.seg then body[#body + 1] = sh .. "\\h" end
                            end
                        else
                            for _, sh in ipairs(ln.segs) do body[#body + 1] = sh .. "\\h" end
                        end
                    end
                    local line = header .. table.concat(body)
                    if text_bgr then line = line:gsub("\\c" .. hex_to_ass_bgr(data.color), "\\c" .. text_bgr) end
                    if not first then ass:new_event() end
                    first = false
                    ass:pos(x0 + c.x, base_y + dy)
                    ass:append(string.format("{\\an%d%s\\alpha&H%02X&}", an_left, scale_tag(), mix_alpha(a, vis)) .. line)
                end
            end
        end

    elseif data.effect == "blinds" then
        -- Cửa chớp: chữ hiện ra qua 8 lá dọc mở lần lượt từ trái sang phải, giữ rồi lặp
        -- (bấm VÀO/RA thì mở 1 lần lúc bấm VÀO).
        local dur = math.max(0.4, 1.5 - data.speed * 0.1)
        local ph = anim_phase(now, dur, 2.6)
        local line = apply_border_style(data.ass, outline_bgr, text_bgr)
        if ph >= dur then
            ass:pos(base_x, base_y)
            ass:append(string.format("{\\an%d%s}", an, scale_tag()) .. inject_fade(line))
        else
            local tx1, tx2 = text_span(base_x)
            tx1, tx2 = tx1 - 30, tx2 + 30
            local N = 8
            local sw = (tx2 - tx1) / N
            local first = true
            for i = 0, N - 1 do
                local p = (math.max(0, ph) / dur - i * 0.4 / (N - 1)) / 0.6
                if p > 0 then
                    p = math.min(1, p)
                    local e = p * p * (3 - 2 * p)
                    local x1 = tx1 + i * sw
                    if not first then ass:new_event() end
                    first = false
                    ass:pos(base_x, base_y)
                    ass:append(string.format("{\\an%d%s\\clip(%d,0,%d,%d)}", an, scale_tag(),
                        math.floor(x1), math.ceil(x1 + sw * e), screen_h) .. line)
                end
            end
        end

    else -- static
        ass:pos(base_x, base_y)
        ass:append(string.format("{\\an%d%s}", an, scale_tag()) .. inject_fade(apply_border_style(data.ass, outline_bgr, text_bgr)))
    end
end

local HEAVY_EFFECTS = { char_pop = true, zoom = true, bounce = true, shake = true, breathe = true,
    sweep = true, split_reveal = true, flip = true, glitch = true, tracking_in = true, stamp = true,
    word_pop = true, grow_up = true, beat_pulse = true, rgb_split = true, echo_trail = true,
    color_wave = true, letter_drop = true, blinds = true }
-- Hiệu ứng tự xử lý mờ VÀO/RA từng chữ (không chèn \alpha chung).
local OWN_FADE = { chase = true, decode = true, char_pop = true, word_pop = true, grow_up = true,
    color_wave = true, letter_drop = true }

local function row_effect(r, base)
    local e = r.effect
    if type(e) ~= "string" or e == "" then e = base.effect end
    return e
end

-- Bố cục Tiêu đề + tên: data.rows = mỗi hàng {ass, text_lines, display_text, fs, sy, ox, oy, effect,
-- color, font}. Hàng xếp chồng quanh điểm neo chung (vị trí ở phần Kiểu chữ), cao mỗi hàng ước theo
-- cỡ chữ (không đo chữ thật -> đổi tên không làm hàng nhảy), rồi cộng độ dời riêng của hàng. Mỗi hàng
-- giữ mốc thời gian hiệu ứng riêng: đổi tên chỉ chạy lại hiệu ứng hàng tên, tiêu đề không bị giật.
local function draw_rows(an, base_x, base_y, box_x1, box_y1, box_x2, box_y2, vis, now)
    local base = data
    local rows = base.rows
    local heavy = false
    for _, r in ipairs(rows) do if HEAVY_EFFECTS[row_effect(r, base)] then heavy = true end end
    if heavy then
        if now - last_heavy_draw < 0.028 then return end
        last_heavy_draw = now
    end
    local _, sy0 = scale_values()
    local hs, total = {}, 0
    for i, r in ipairs(rows) do
        hs[i] = (tonumber(r.fs) or 80) * (tonumber(r.sy) or 100) / 100 * sy0 / 100 * 1.2
        total = total + hs[i]
    end
    local vpart = math.floor((an - 1) / 3)          -- 0 = neo dưới, 1 = giữa, 2 = trên
    local top = (vpart == 2) and base_y or ((vpart == 1) and (base_y - total / 2) or (base_y - total))
    local row_an = 3 + ((an - 1) % 3 + 1)            -- giữ trái/giữa/phải, căn giữa theo chiều dọc
    local out, y = {}, top
    for i, r in ipairs(rows) do
        local st = row_state[i]
        if not st then st = { lct = now, sst = now }; row_state[i] = st end
        last_change_time, scroll_start_time = st.lct, st.sst
        wave_cache_key, wave_cache = st.wck, st.wc
        data = setmetatable({ ass = r.ass, text_lines = r.text_lines, display_text = r.display_text,
            text_raw = r.display_text, effect = row_effect(r, base), color = r.color or base.color,
            size = r.fs, font = r.font or base.font, pos_v = "middle", rows = false,
            border = (type(r.border) == "string" and r.border ~= "") and r.border or base.border }, { __index = base })
        local a = assdraw.ass_new()
        a:new_event()
        local ok, err = pcall(render_effect, a, row_an, base_x + (tonumber(r.ox) or 0),
            y + hs[i] / 2 + (tonumber(r.oy) or 0), box_x1, box_y1, box_x2, box_y2, vis, now)
        st.wck, st.wc = wave_cache_key, wave_cache
        local t = a.text
        if not ok then
            mp.msg.error("VJ Text hang " .. i .. " loi: " .. tostring(err))
            t = ""
        elseif vis < 1 and not OWN_FADE[data.effect] then
            t = t:gsub("({\\pos%([^)]*%)})", "%1" .. string.format("{\\alpha&H%02X&}", mix_alpha(0, vis)))
        end
        data = base
        if t ~= "" then out[#out + 1] = t end
        y = y + hs[i]
    end
    data = base
    local f = assdraw.ass_new()
    if is_standby_background() then append_standby_footer(f) end
    if f.text ~= "" then out[#out + 1] = f.text end
    set_osd_ass_if_changed(table.concat(out, "\n"))
end

function draw_marquee()
    local ok, err = pcall(draw_marquee_impl)
    if not ok then mp.msg.error("VJ Text draw_marquee loi: " .. tostring(err)) end
end

function draw_marquee_impl()
    -- Công tắc bật/tắt chữ VJ từ web — mặc định "off" (không hiện gì), người dùng phải chủ
    -- động bật thì mới hiển thị. Kiểm tra sớm nhất, trước mọi tính toán khác, để tiết kiệm
    -- CPU khi tắt (không tính toán hiệu ứng/vị trí vô ích).
    if data.text_enabled ~= "on" then
        render_standby_footer()
        return
    end

    if not data.ass or data.ass == "" then
        render_standby_footer()
        return
    end

    -- Debug chẩn đoán: in ra 1 lần mỗi ~3 giây (không phải mỗi frame -> không làm ngập log)
    -- các con số THỰC TẾ script đang dùng để vẽ, để xác định chữ có bị vẽ ra ngoài vùng
    -- hiển thị thật hay không (nghi vấn chính khi không có lỗi Lua nào nhưng chữ vẫn không hiện).
    _debug_tick = (_debug_tick or 0) + 1
    if _debug_tick % 180 == 1 then
        mp.msg.info(string.format(
            "VJ Text debug: screen=%dx%d effect=%s pos_v=%s pos_h=%s margin=%d ass_len=%d",
            screen_w, screen_h, tostring(data.effect), tostring(data.pos_v), tostring(data.pos_h),
            data.pos_margin or -1, #(data.ass or "")))
    end

    local box_x1, box_y1, box_x2, box_y2 = get_text_box()
    local an = an_code(data.pos_v, data.pos_h)
    local base_x, base_y
    if data.pos_mode == "custom" then
        -- Toạ độ tuỳ chỉnh: dùng thẳng điểm người dùng đặt (theo khung 1920x1080), bỏ qua
        -- việc tính neo trong vùng. pos_v/pos_h vẫn quyết định \an (điểm nào của chữ áp vào
        -- toạ độ này — góc trên-trái, giữa, dưới-phải...), chỉ có "Lề" là không áp dụng nữa.
        base_x = tonumber(data.text_pos_x) or box_x1
        base_y = tonumber(data.text_pos_y) or box_y1
    else
        base_x = anchor_x(data.pos_h, data.pos_margin, box_x1, box_x2)
        base_y = anchor_y(data.pos_v, data.pos_margin, box_y1, box_y2)
    end

    if _debug_tick % 180 == 1 then
        mp.msg.info(string.format("VJ Text debug: an=%d base_x=%.0f base_y=%.0f pos_mode=%s box=%.0f,%.0f-%.0f,%.0f", an, base_x, base_y, tostring(data.pos_mode), box_x1, box_y1, box_x2, box_y2))
    end

    local now = mp.get_time()
    local vis, rise = live_visibility(now)
    if vis <= 0 then
        render_standby_footer()
        return
    end
    base_y = base_y + rise

    -- Hiệu ứng nặng (vẽ lại từng chữ / đổi cỡ mỗi khung) chỉ vẽ 30 lần/giây: video ra LED thường
    -- 25–30 hình/giây nên mắt không thấy khác, Pi đỡ CPU cho phần cắt/co giãn video.
    -- Cuộn chữ giữ nhịp đầy đủ để chạy mượt.
    if type(data.rows) == "table" and #data.rows > 0 then
        draw_rows(an, base_x, base_y, box_x1, box_y1, box_x2, box_y2, vis, now)
        return
    end

    local eff = data.effect
    if HEAVY_EFFECTS[eff] then
        if now - last_heavy_draw < 0.028 then return end  -- timer 16ms -> vẽ cách 1 nhịp ≈ 30/giây
        last_heavy_draw = now
    end

    local ass = assdraw.ass_new()
    ass:new_event()
    render_effect(ass, an, base_x, base_y, box_x1, box_y1, box_x2, box_y2, vis, now)

    if _debug_tick % 180 == 1 then
        mp.msg.info("VJ Text debug: goi mp.set_osd_ass voi do dai text=" .. #ass.text)
    end

    if is_standby_background() then append_standby_footer(ass) end
    local out_text = ass.text
    if vis < 1 and not OWN_FADE[data.effect] then
        local tag = string.format("{\\alpha&H%02X&}", mix_alpha(0, vis))
        out_text = out_text:gsub("({\\pos%([^)]*%)})", "%1" .. tag)
    end
    set_osd_ass_if_changed(out_text)
end

mp.add_periodic_timer(0.5, check_file)   -- FIX: 0.5s thay vì 1s -> chữ VJ cập nhật nhạy hơn khi vận hành show
mp.add_periodic_timer(0.016, draw_marquee)
-- FIX: trước đây bộ lọc mapping chỉ được đặt 0.1s SAU khi file đã chạy -> vài khung hình
-- đầu mỗi clip ra sai khung (chớp hình full/nhỏ) rồi chuỗi lọc bị dựng lại giữa chừng.
-- Giờ đặt bộ lọc ở hook on_preloaded, TRƯỚC khi giải mã khung đầu tiên.
mp.add_hook("on_preloaded", 50, function()
    applied_mapping_key = nil
    applied_scale_mode = nil
    apply_video_mapping(data, true)
    apply_scale_mode(data.scale_mode, true)
end)
mp.register_event("file-loaded", function()
    last_osd_text = nil
    -- Không ép dựng lại (force=false): chỉ áp lại nếu cấu hình/độ xoay thực sự khác.
    apply_video_mapping(data, false)
    apply_scale_mode(data.scale_mode, false)
end)
-- Khi decoder báo độ xoay thật (có thể khác cờ đọc lúc on_preloaded) thì chỉnh lại bộ lọc.
mp.observe_property("video-dec-params/rotate", "number", function()
    apply_video_mapping(data, false)
end)
