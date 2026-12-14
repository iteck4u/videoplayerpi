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
    text_scale_x = 100, text_scale_y = 100
}
local current_raw = ""
local applied_mapping_key = nil
local last_mapping_error = nil
local applied_scale_mode = nil

local function is_standby_background()
    return mp.get_property("path", "") == BACKGROUND_PATH
end

local function apply_video_mapping(config, force)
    local mode = config.mode
    if mode ~= "crop" and mode ~= "portrait_crop" then mode = "full" end

    local w = math.max(1, math.min(1920, math.floor(tonumber(config.w) or 1920)))
    local h = math.max(1, math.min(1080, math.floor(tonumber(config.h) or 1080)))
    local x = math.max(0, math.min(1920 - w, math.floor(tonumber(config.x) or 0)))
    local y = math.max(0, math.min(1080 - h, math.floor(tonumber(config.y) or 0)))
    local standby = is_standby_background()
    local key = table.concat({mode, w, h, x, y, standby and "standby" or "media"}, ":")
    if not force and key == applied_mapping_key then return true end

    local ok, result, command_error
    if standby or mode == "full" then
        ok, result, command_error = pcall(mp.commandv, "change-list", "vf", "clr", "")
    else
        local vf_filter
        if mode == "crop" then
            vf_filter = string.format("scale=%d:%d,pad=1920:1080:%d:%d:black", w, h, x, y)
        else
            vf_filter = "scale=608:1080:force_original_aspect_ratio=increase,crop=608:1080:(iw-608)/2:(ih-1080)/2,scale=1920:1080"
        end
        ok, result, command_error = pcall(mp.commandv, "vf", "set", "lavfi=[" .. vf_filter .. "]")
    end

    if not ok or result == false or command_error ~= nil then
        local err = tostring(not ok and result or command_error or "MPV rejected the video filter")
        if last_mapping_error ~= key .. ":" .. err then
            mp.msg.error("Mapping: ap dung filter that bai (" .. mode .. "): " .. err)
            last_mapping_error = key .. ":" .. err
        end
        return false
    end

    applied_mapping_key = key
    last_mapping_error = nil
    mp.msg.info("Mapping: da ap dung " .. mode .. (standby and " (standby)" or ""))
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

local function set_osd_ass_if_changed(text)
    if text == last_osd_text and screen_w == last_osd_w and screen_h == last_osd_h then
        return
    end
    mp.set_osd_ass(screen_w, screen_h, text)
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
local function scale_tag(extra_x, extra_y)
    extra_x = extra_x or 100
    extra_y = extra_y or 100
    local sx = (tonumber(data.text_scale_x) or 100) * extra_x / 100
    local sy = (tonumber(data.text_scale_y) or 100) * extra_y / 100
    return string.format("\\fscx%.0f\\fscy%.0f", sx, sy)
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

local function border_tag(border, bgr)
    if border == "glow" then return "\\bord6\\blur10\\3c" .. bgr
    elseif border == "pulse_outline" then return "\\bord4\\3c&H000000&"
    elseif border == "double_edge" then return "\\bord4\\3c&H101820&\\shad2\\4c" .. bgr
    elseif border == "contrast_outline" then return contrast_outline_tag(bgr)
    elseif border == "shadow_3d" then return "\\shad5\\4c&H000000&"
    elseif border == "outline_white" then return "\\bord4\\3c&HFFFFFF&"
    elseif border == "chunky_glow" then return "\\bord7\\blur6\\3c&H000000&\\shad3\\4c" .. bgr
    elseif border == "metal_chrome" then return "\\bord3\\3c&H808080&\\shad4\\4c&H202020&\\blur1"
    elseif border == "none" then return "\\bord0\\shad0"
    else return "\\bord5\\3c&H000000&" end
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
    local tags = text_bgr and ("\\c" .. text_bgr) or ""
    if data.border == "rainbow_outline" then
        tags = tags .. "\\bord4\\3c" .. outline_bgr
    elseif data.border == "pulse_outline" then
        local pulse = (math.sin(mp.get_time() * 2.4) + 1) / 2
        local width = 3 + math.floor(pulse * 3 + 0.5)
        tags = tags .. string.format("\\bord%d\\3c&H000000&", width)
    elseif data.border == "double_edge" then
        tags = tags .. "\\bord4\\3c&H101820&\\shad2\\4c" .. (text_bgr or hex_to_ass_bgr(data.color))
    elseif data.border == "contrast_outline" then
        tags = tags .. contrast_outline_tag(text_bgr or hex_to_ass_bgr(data.color))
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

    local ass = assdraw.ass_new()
    ass:new_event()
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
            set_osd_ass_if_changed("")
            return
        end
        ass:pos(base_x, base_y)
        ass:append(string.format("{\\an%d%s}", an, scale_tag()) .. inject_fade(apply_border_style(data.ass, outline_bgr, text_bgr)))

    elseif data.effect == "char_pop" then
        -- FIX: hiệu ứng "Lượn sóng" giờ chạy SIN theo TỪNG KÝ TỰ thật (đúng nghĩa
        -- char_pop/wave của phần mềm VJ), thay vì dịch cả khối chữ lên xuống như bản cũ.
        -- Mỗi ký tự là 1 dialogue event ASS riêng (bắt buộc: \pos chỉ có tác dụng nếu
        -- đặt riêng từng event — nhiều \pos trong cùng 1 event sẽ bị libass bỏ qua).
        local t = mp.get_time()
        local text = data.text_raw or ""
        local size = tonumber(data.size) or 80
        local bgr = text_bgr or hex_to_ass_bgr(data.color)
        local style = apply_border_style(string.format("{\\fn%s\\c%s%s\\fs%d%s}", data.font or "Arial Black", bgr, border_tag(data.border, bgr), size, scale_tag()), outline_bgr, text_bgr)
        local chars = utf8_chars(text)
        local total_w = #chars * size * 0.62
        local start_x = base_x - total_w / 2
        if data.pos_h == "left" then start_x = base_x
        elseif data.pos_h == "right" then start_x = base_x - total_w end

        for i, ch in ipairs(chars) do
            if ch ~= " " then
                local cx = start_x + (i - 1) * size * 0.62
                local dy = math.sin(t * data.speed * 2 + i * 0.5) * (size * 0.22)
                ass:new_event()
                ass:pos(cx, base_y + dy)
                ass:append(string.format("{\\an%d}", an) .. style .. ch)
            end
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
        local size = tonumber(data.size) or 80
        local hue = (t * data.speed * 40) % 360
        local bgr = text_bgr or hsv_to_ass_bgr(hue)
        local text = data.text_raw or ""
        local safe = text:gsub("\\", "\\\\"):gsub("{", "｛"):gsub("}", "｝"):gsub(" ", "\\h")
        local style = apply_border_style(string.format("{\\fn%s\\c%s%s\\fs%d%s}", data.font or "Arial Black", bgr, border_tag(data.border, bgr), size, scale_tag()), outline_bgr, text_bgr)
        ass:pos(base_x, base_y)
        ass:append(string.format("{\\an%d}", an) .. style .. safe)

    elseif data.effect == "typewriter" then
        -- Gõ chữ dần từng ký tự rồi giữ nguyên một lúc, có con trỏ nhấp nháy, sau đó lặp lại.
        local t = mp.get_time()
        local text = data.text_raw or ""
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
        local safe = table.concat(shown):gsub("\\", "\\\\"):gsub("{", "｛"):gsub("}", "｝"):gsub(" ", "\\h")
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

    else -- static
        ass:pos(base_x, base_y)
        ass:append(string.format("{\\an%d%s}", an, scale_tag()) .. inject_fade(apply_border_style(data.ass, outline_bgr, text_bgr)))
    end

    if _debug_tick % 180 == 1 then
        mp.msg.info("VJ Text debug: goi mp.set_osd_ass voi do dai text=" .. #ass.text)
    end

    if is_standby_background() then append_standby_footer(ass) end
    set_osd_ass_if_changed(ass.text)
end

mp.add_periodic_timer(0.5, check_file)   -- FIX: 0.5s thay vì 1s -> chữ VJ cập nhật nhạy hơn khi vận hành show
mp.add_periodic_timer(0.016, draw_marquee)
mp.register_event("file-loaded", function()
    last_osd_text = nil
    applied_mapping_key = nil
    applied_scale_mode = nil
    mp.add_timeout(0.1, function()
        apply_video_mapping(data, true)
        apply_scale_mode(data.scale_mode, true)
    end)
end)
