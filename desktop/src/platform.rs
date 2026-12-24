//! Windows native platform integration for Yuki Desktop:
//! - Global Hotkey (`Alt+Space`) to summon / toggle Yuki from anywhere
//! - System Tray icon (Yuki Snowy Night Snowflake) with right-click menu & native notifications
//! - Clipboard screenshot reader (`Ctrl+V` -> resized JPEG base64 + PNG preview bytes)
//! - Native Windows Open File dialog for selecting images

use std::io::Cursor;
use std::path::Path;
use std::sync::OnceLock;
use std::sync::atomic::{AtomicIsize, Ordering};

use base64::Engine;
use image::imageops::FilterType;
use image::{DynamicImage, ImageFormat, RgbaImage};

#[derive(Clone, Debug)]
pub enum PlatformEvent {
    ToggleSummon,
    ShowWindow,
    TriggerProactive,
    QuitApp,
}

#[derive(Clone)]
pub struct EncodedImage {
    pub data_url: String,
    pub png_preview: Vec<u8>,
    pub label: String,
}

/// Encode a `DynamicImage` into resized JPEG base64 data URL (for Vision API) + PNG preview bytes.
pub fn encode_dynamic_image(img: DynamicImage, label: String) -> anyhow::Result<EncodedImage> {
    let max_dim = 1280u32;
    let resized = if img.width() > max_dim || img.height() > max_dim {
        img.resize(max_dim, max_dim, FilterType::Lanczos3)
    } else {
        img
    };

    let mut jpg_buf = Cursor::new(Vec::new());
    resized.to_rgb8().write_to(&mut jpg_buf, ImageFormat::Jpeg)?;
    let b64 = base64::engine::general_purpose::STANDARD.encode(jpg_buf.into_inner());
    let data_url = format!("data:image/jpeg;base64,{b64}");

    let thumb = if resized.width() > 320 || resized.height() > 320 {
        resized.resize(320, 320, FilterType::Triangle)
    } else {
        resized
    };
    let mut png_buf = Cursor::new(Vec::new());
    thumb.write_to(&mut png_buf, ImageFormat::Png)?;

    Ok(EncodedImage {
        data_url,
        png_preview: png_buf.into_inner(),
        label,
    })
}

/// Try to read an image from the OS clipboard (e.g., Win+Shift+S / WeChat screenshot).
/// Returns `Ok(Some(...))` if clipboard contains an image, `Ok(None)` if it only contains text/empty.
pub fn read_clipboard_image() -> Option<EncodedImage> {
    let mut cb = arboard::Clipboard::new().ok()?;
    let img_data = cb.get_image().ok()?;
    let rgba = RgbaImage::from_raw(
        img_data.width as u32,
        img_data.height as u32,
        img_data.bytes.into_owned(),
    )?;
    let label = format!("剪贴板截图 {}×{}", rgba.width(), rgba.height());
    encode_dynamic_image(DynamicImage::ImageRgba8(rgba), label).ok()
}

pub fn is_image_path(path: &str) -> bool {
    let ext = Path::new(path)
        .extension()
        .and_then(|e| e.to_str())
        .map(|s| s.to_ascii_lowercase())
        .unwrap_or_default();
    matches!(ext.as_str(), "png" | "jpg" | "jpeg" | "webp" | "bmp" | "gif")
}

pub fn load_image_file(path: &Path) -> anyhow::Result<EncodedImage> {
    let img = image::open(path)?;
    let label = path
        .file_name()
        .map(|s| s.to_string_lossy().to_string())
        .unwrap_or_else(|| "图片".into());
    encode_dynamic_image(img, label)
}

#[cfg(windows)]
mod win_impl {
    use super::*;
    use windows::Win32::Foundation::{HWND, LPARAM, LRESULT, POINT, WPARAM};
    use windows::Win32::Graphics::Gdi::{
        BI_RGB, BITMAPINFO, BITMAPINFOHEADER, CreateBitmap, CreateDIBSection, DIB_RGB_COLORS,
        DeleteObject, GetDC, ReleaseDC,
    };
    use windows::Win32::System::DataExchange::{
        CloseClipboard, GetClipboardData, IsClipboardFormatAvailable, OpenClipboard,
    };
    use windows::Win32::System::LibraryLoader::GetModuleHandleW;
    use windows::Win32::System::Threading::{AttachThreadInput, GetCurrentThreadId};
    use windows::Win32::UI::Controls::Dialogs::{
        GetOpenFileNameW, OFN_EXPLORER, OFN_FILEMUSTEXIST, OFN_NOCHANGEDIR, OPENFILENAMEW,
    };
    use windows::Win32::UI::Input::KeyboardAndMouse::{
        MOD_ALT, MOD_NOREPEAT, RegisterHotKey, UnregisterHotKey, VK_SPACE,
    };
    use windows::Win32::UI::Shell::{
        DragQueryFileW, HDROP, NIF_ICON, NIF_INFO, NIF_MESSAGE, NIF_TIP, NIIF_INFO, NIM_ADD,
        NIM_DELETE, NIM_MODIFY, NOTIFYICONDATAW, Shell_NotifyIconW,
    };
    use windows::Win32::UI::WindowsAndMessaging::{
        AppendMenuW, CreateIconIndirect, CreatePopupMenu, CreateWindowExW, DefWindowProcW,
        DestroyIcon, DestroyMenu, DispatchMessageW, EnumWindows, GetCursorPos,
        GetForegroundWindow, GetMessageW, GetWindowThreadProcessId, HICON, ICON_BIG, ICON_SMALL,
        ICONINFO, IsIconic, IsWindowVisible, MF_SEPARATOR, MF_STRING, MSG, RegisterClassW,
        SW_HIDE, SW_RESTORE, SW_SHOW, SendMessageW, SetForegroundWindow, ShowWindow,
        TPM_BOTTOMALIGN, TPM_LEFTALIGN, TrackPopupMenu, TranslateMessage, WM_APP, WM_COMMAND,
        WM_DESTROY, WM_HOTKEY, WM_LBUTTONDBLCLK, WM_LBUTTONUP, WM_RBUTTONUP, WM_SETICON,
        WNDCLASSW,
    };
    use windows::core::{PCWSTR, PWSTR, w};

    const HOTKEY_SUMMON_ID: i32 = 0x594B; // 'YK'
    const WM_TRAY_ICON: u32 = WM_APP + 101;
    const MENU_SHOW: usize = 1001;
    const MENU_PROACTIVE: usize = 1002;
    const MENU_QUIT: usize = 1003;

    static TRAY_HWND: AtomicIsize = AtomicIsize::new(0);
    static MAIN_HWND: AtomicIsize = AtomicIsize::new(0);
    static EVENT_TX: OnceLock<async_channel::Sender<PlatformEvent>> = OnceLock::new();

    fn to_wide(s: &str) -> Vec<u16> {
        s.encode_utf16().chain(std::iter::once(0)).collect()
    }

    fn write_fixed_wide<const N: usize>(dst: &mut [u16; N], s: &str) {
        dst.fill(0);
        for (i, ch) in s.encode_utf16().take(N - 1).enumerate() {
            dst[i] = ch;
        }
    }

    /// Procedurally render Yuki's Snowy Night Ice-Blue Snowflake icon into a crisp 32x32 HICON.
    fn create_yuki_hicon(size: i32) -> Option<HICON> {
        let mut bgra = vec![0u8; (size * size * 4) as usize];
        let half = size as f32 * 0.5;
        let r_bg = half - 1.0;

        let blend = |buf: &mut [u8], x: i32, y: i32, r: u8, g: u8, b: u8, a: f32| {
            if x < 0 || y < 0 || x >= size || y >= size || a <= 0.0 {
                return;
            }
            let idx = ((y * size + x) * 4) as usize;
            let a = a.clamp(0.0, 1.0);
            let inv = 1.0 - a;
            buf[idx] = (b as f32 * a + buf[idx] as f32 * inv) as u8;
            buf[idx + 1] = (g as f32 * a + buf[idx + 1] as f32 * inv) as u8;
            buf[idx + 2] = (r as f32 * a + buf[idx + 2] as f32 * inv) as u8;
            buf[idx + 3] = ((255.0 * a + buf[idx + 3] as f32 * inv).min(255.0)) as u8;
        };

        // Rounded midnight circle background + soft ice aura
        for y in 0..size {
            for x in 0..size {
                let dx = x as f32 + 0.5 - half;
                let dy = y as f32 + 0.5 - half;
                let d = (dx * dx + dy * dy).sqrt();
                if d <= r_bg + 0.8 {
                    let edge_a = (r_bg + 0.8 - d).clamp(0.0, 1.0);
                    let glow = (1.0 - (d / (half * 0.72)).min(1.0)).powi(2);
                    let rr = (7.0 + glow * 32.0) as u8;
                    let gg = (11.0 + glow * 85.0) as u8;
                    let bb = (18.0 + glow * 135.0) as u8;
                    blend(&mut bgra, x, y, rr, gg, bb, edge_a);
                }
            }
        }

        // Draw anti-aliased segment helper
        let mut draw_seg = |x0: f32, y0: f32, x1: f32, y1: f32, width: f32, col: (u8, u8, u8)| {
            let min_x = (x0.min(x1) - width - 1.0).floor() as i32;
            let max_x = (x0.max(x1) + width + 1.0).ceil() as i32;
            let min_y = (y0.min(y1) - width - 1.0).floor() as i32;
            let max_y = (y0.max(y1) + width + 1.0).ceil() as i32;
            let vx = x1 - x0;
            let vy = y1 - y0;
            let len2 = (vx * vx + vy * vy).max(0.0001);
            for y in min_y..=max_y {
                for x in min_x..=max_x {
                    let px = x as f32 + 0.5 - x0;
                    let py = y as f32 + 0.5 - y0;
                    let t = ((px * vx + py * vy) / len2).clamp(0.0, 1.0);
                    let dx = px - t * vx;
                    let dy = py - t * vy;
                    let dist = (dx * dx + dy * dy).sqrt();
                    let a = (width * 0.5 + 0.65 - dist).clamp(0.0, 1.0);
                    if a > 0.0 {
                        blend(&mut bgra, x, y, col.0, col.1, col.2, a);
                    }
                }
            }
        };

        let arm_r = half * 0.68;
        let stroke = (size as f32 * 0.075).max(1.8);
        for k in 0..6 {
            let a = (k as f32) * std::f32::consts::FRAC_PI_3 - std::f32::consts::FRAC_PI_2;
            let ca = a.cos();
            let sa = a.sin();
            draw_seg(
                half + arm_r * 0.22 * ca,
                half + arm_r * 0.22 * sa,
                half + arm_r * ca,
                half + arm_r * sa,
                stroke,
                (241, 245, 249),
            );
            let bx = half + arm_r * 0.58 * ca;
            let by = half + arm_r * 0.58 * sa;
            let wing = arm_r * 0.28;
            for sgn in [-1.0f32, 1.0f32] {
                let wa = a + sgn * 0.74;
                draw_seg(
                    bx,
                    by,
                    bx + wing * wa.cos(),
                    by + wing * wa.sin(),
                    stroke * 0.85,
                    (224, 242, 254),
                );
            }
        }

        // Core ice-blue dot
        for y in 0..size {
            for x in 0..size {
                let dx = x as f32 + 0.5 - half;
                let dy = y as f32 + 0.5 - half;
                let d = (dx * dx + dy * dy).sqrt();
                if d <= half * 0.16 {
                    blend(&mut bgra, x, y, 125, 211, 252, 1.0);
                }
            }
        }

        unsafe {
            let hdc = GetDC(None);
            let bmi = BITMAPINFO {
                bmiHeader: BITMAPINFOHEADER {
                    biSize: std::mem::size_of::<BITMAPINFOHEADER>() as u32,
                    biWidth: size,
                    biHeight: -size, // top-down DIB
                    biPlanes: 1,
                    biBitCount: 32,
                    biCompression: BI_RGB.0,
                    ..Default::default()
                },
                ..Default::default()
            };
            let mut bits: *mut core::ffi::c_void = std::ptr::null_mut();
            let color_bmp = CreateDIBSection(Some(hdc), &bmi, DIB_RGB_COLORS, &mut bits, None, 0).ok()?;
            if !bits.is_null() {
                std::ptr::copy_nonoverlapping(bgra.as_ptr(), bits as *mut u8, bgra.len());
            }
            let mask_bmp = CreateBitmap(size, size, 1, 1, None);
            let _ = ReleaseDC(None, hdc);

            let ii = ICONINFO {
                fIcon: true.into(),
                xHotspot: 0,
                yHotspot: 0,
                hbmMask: mask_bmp,
                hbmColor: color_bmp,
            };
            let icon = CreateIconIndirect(&ii).ok();
            let _ = DeleteObject(color_bmp.into());
            let _ = DeleteObject(mask_bmp.into());
            icon
        }
    }

    pub fn pick_any_file_dialog() -> Option<String> {
        let mut buf = vec![0u16; 1024];
        let filter: Vec<u16> =
            "所有文件 (*.*)\0*.*\0文档与代码 (*.md;*.txt;*.py;*.json;*.yaml;*.pdf;*.csv;*.log)\0*.md;*.txt;*.py;*.json;*.yaml;*.yml;*.pdf;*.csv;*.log\0图片文件 (*.png;*.jpg;*.jpeg;*.webp)\0*.png;*.jpg;*.jpeg;*.webp\0\0"
                .encode_utf16()
                .collect();
        let title = to_wide("选择要上传给 Yuki 的文件或图片");
        let mut ofn = OPENFILENAMEW {
            lStructSize: std::mem::size_of::<OPENFILENAMEW>() as u32,
            lpstrFilter: PCWSTR(filter.as_ptr()),
            lpstrFile: PWSTR(buf.as_mut_ptr()),
            nMaxFile: buf.len() as u32,
            lpstrTitle: PCWSTR(title.as_ptr()),
            Flags: OFN_EXPLORER | OFN_FILEMUSTEXIST | OFN_NOCHANGEDIR,
            ..Default::default()
        };
        let ok = unsafe { GetOpenFileNameW(&mut ofn).as_bool() };
        if !ok {
            return None;
        }
        let end = buf.iter().position(|&c| c == 0).unwrap_or(buf.len());
        let s = String::from_utf16_lossy(&buf[..end]);
        if s.is_empty() { None } else { Some(s) }
    }

    /// Reads file paths copied in Windows File Explorer (CF_HDROP = 15) on Ctrl+V.
    pub fn read_clipboard_files() -> Vec<String> {
        const CF_HDROP_FMT: u32 = 15;
        let mut out = Vec::new();
        unsafe {
            if IsClipboardFormatAvailable(CF_HDROP_FMT).is_err() {
                return out;
            }
            let mut opened = false;
            for _ in 0..4 {
                if OpenClipboard(None).is_ok() {
                    opened = true;
                    break;
                }
                std::thread::sleep(std::time::Duration::from_millis(8));
            }
            if !opened {
                return out;
            }
            if let Ok(handle) = GetClipboardData(CF_HDROP_FMT) {
                let hdrop = HDROP(handle.0 as *mut std::ffi::c_void);
                let count = DragQueryFileW(hdrop, 0xFFFF_FFFF, None);
                for idx in 0..count.min(10) {
                    let len = DragQueryFileW(hdrop, idx, None);
                    if len == 0 {
                        continue;
                    }
                    let mut buf = vec![0u16; (len + 1) as usize];
                    let got = DragQueryFileW(hdrop, idx, Some(&mut buf));
                    if got > 0 {
                        let p = String::from_utf16_lossy(&buf[..got as usize]);
                        if Path::new(&p).is_file() {
                            out.push(p);
                        }
                    }
                }
            }
            let _ = CloseClipboard();
        }
        out
    }

    pub fn bind_main_window_icon() {
        let pid = std::process::id();
        struct FindCtx {
            pid: u32,
            found: isize,
        }
        unsafe extern "system" fn enum_cb(hwnd: HWND, lparam: LPARAM) -> windows::core::BOOL {
            let ctx = unsafe { &mut *(lparam.0 as *mut FindCtx) };
            let mut wpid = 0u32;
            unsafe {
                GetWindowThreadProcessId(hwnd, Some(&mut wpid));
                if wpid == ctx.pid && IsWindowVisible(hwnd).as_bool() {
                    ctx.found = hwnd.0 as isize;
                    return windows::core::BOOL(0);
                }
            }
            windows::core::BOOL(1)
        }
        let mut ctx = FindCtx { pid, found: 0 };
        unsafe {
            let _ = EnumWindows(Some(enum_cb), LPARAM((&mut ctx as *mut FindCtx) as isize));
            if ctx.found != 0 {
                MAIN_HWND.store(ctx.found, Ordering::SeqCst);
                let hwnd = HWND(ctx.found as *mut _);
                if let Some(big) = create_yuki_hicon(48) {
                    SendMessageW(hwnd, WM_SETICON, Some(WPARAM(ICON_BIG as usize)), Some(LPARAM(big.0 as isize)));
                }
                if let Some(sm) = create_yuki_hicon(20) {
                    SendMessageW(hwnd, WM_SETICON, Some(WPARAM(ICON_SMALL as usize)), Some(LPARAM(sm.0 as isize)));
                }
            }
        }
    }

    pub fn toggle_or_show_main_window(force_show: bool) {
        if MAIN_HWND.load(Ordering::SeqCst) == 0 {
            bind_main_window_icon();
        }
        let raw = MAIN_HWND.load(Ordering::SeqCst);
        if raw == 0 {
            return;
        }
        let hwnd = HWND(raw as *mut _);
        unsafe {
            let is_vis = IsWindowVisible(hwnd).as_bool();
            let is_min = IsIconic(hwnd).as_bool();
            let fg = GetForegroundWindow();
            if !force_show && is_vis && !is_min && fg == hwnd {
                let _ = ShowWindow(hwnd, SW_HIDE);
                return;
            }
            let _ = ShowWindow(hwnd, if is_min { SW_RESTORE } else { SW_SHOW });
            let fg_tid = GetWindowThreadProcessId(fg, None);
            let cur_tid = GetCurrentThreadId();
            if fg_tid != 0 && fg_tid != cur_tid {
                let _ = AttachThreadInput(cur_tid, fg_tid, true);
                let _ = SetForegroundWindow(hwnd);
                let _ = AttachThreadInput(cur_tid, fg_tid, false);
            } else {
                let _ = SetForegroundWindow(hwnd);
            }
        }
    }

    pub fn hide_to_tray() {
        if MAIN_HWND.load(Ordering::SeqCst) == 0 {
            bind_main_window_icon();
        }
        let raw = MAIN_HWND.load(Ordering::SeqCst);
        if raw != 0 {
            unsafe {
                let _ = ShowWindow(HWND(raw as *mut _), SW_HIDE);
            }
        }
    }

    pub fn show_tray_notification(title: &str, body: &str) {
        let raw = TRAY_HWND.load(Ordering::SeqCst);
        if raw == 0 {
            return;
        }
        let mut nid = NOTIFYICONDATAW {
            cbSize: std::mem::size_of::<NOTIFYICONDATAW>() as u32,
            hWnd: HWND(raw as *mut _),
            uID: 1,
            uFlags: NIF_INFO,
            dwInfoFlags: NIIF_INFO,
            ..Default::default()
        };
        write_fixed_wide(&mut nid.szInfoTitle, title);
        write_fixed_wide(&mut nid.szInfo, body);
        unsafe {
            let _ = Shell_NotifyIconW(NIM_MODIFY, &nid);
        }
    }

    pub fn pick_image_file_dialog() -> Option<String> {
        let mut buf = vec![0u16; 4096];
        let filter: Vec<u16> = "图片文件 (*.png;*.jpg;*.jpeg;*.webp)\0*.png;*.jpg;*.jpeg;*.webp\0所有文件 (*.*)\0*.*\0\0"
            .encode_utf16()
            .collect();
        let title = to_wide("选择要发给 Yuki 的图片");
        let mut ofn = OPENFILENAMEW {
            lStructSize: std::mem::size_of::<OPENFILENAMEW>() as u32,
            lpstrFilter: PCWSTR(filter.as_ptr()),
            lpstrFile: PWSTR(buf.as_mut_ptr()),
            nMaxFile: buf.len() as u32,
            lpstrTitle: PCWSTR(title.as_ptr()),
            Flags: OFN_EXPLORER | OFN_FILEMUSTEXIST | OFN_NOCHANGEDIR,
            ..Default::default()
        };
        let ok = unsafe { GetOpenFileNameW(&mut ofn).as_bool() };
        if !ok {
            return None;
        }
        let end = buf.iter().position(|&c| c == 0).unwrap_or(buf.len());
        let path = String::from_utf16_lossy(&buf[..end]);
        if path.is_empty() { None } else { Some(path) }
    }

    unsafe extern "system" fn tray_wnd_proc(
        hwnd: HWND,
        msg: u32,
        wparam: WPARAM,
        lparam: LPARAM,
    ) -> LRESULT {
        match msg {
            WM_HOTKEY if wparam.0 as i32 == HOTKEY_SUMMON_ID => {
                toggle_or_show_main_window(false);
                if let Some(tx) = EVENT_TX.get() {
                    let _ = tx.try_send(PlatformEvent::ToggleSummon);
                }
                LRESULT(0)
            }
            WM_TRAY_ICON => {
                let ev = lparam.0 as u32;
                if ev == WM_LBUTTONUP || ev == WM_LBUTTONDBLCLK {
                    toggle_or_show_main_window(true);
                    if let Some(tx) = EVENT_TX.get() {
                        let _ = tx.try_send(PlatformEvent::ShowWindow);
                    }
                } else if ev == WM_RBUTTONUP {
                    unsafe {
                        if let Ok(menu) = CreatePopupMenu() {
                            let s_open = to_wide("打开 Yuki (Alt+Space)");
                            let s_pro = to_wide("让 Yuki 主动找我聊一句");
                            let s_quit = to_wide("退出 Yuki");
                            let _ = AppendMenuW(menu, MF_STRING, MENU_SHOW, PCWSTR(s_open.as_ptr()));
                            let _ = AppendMenuW(menu, MF_STRING, MENU_PROACTIVE, PCWSTR(s_pro.as_ptr()));
                            let _ = AppendMenuW(menu, MF_SEPARATOR, 0, PCWSTR::null());
                            let _ = AppendMenuW(menu, MF_STRING, MENU_QUIT, PCWSTR(s_quit.as_ptr()));
                            let mut pt = POINT::default();
                            let _ = GetCursorPos(&mut pt);
                            let _ = SetForegroundWindow(hwnd);
                            let _ = TrackPopupMenu(
                                menu,
                                TPM_BOTTOMALIGN | TPM_LEFTALIGN,
                                pt.x,
                                pt.y,
                                Some(0),
                                hwnd,
                                None,
                            );
                            let _ = DestroyMenu(menu);
                        }
                    }
                }
                LRESULT(0)
            }
            WM_COMMAND => {
                let id = wparam.0 & 0xffff;
                match id {
                    MENU_SHOW => {
                        toggle_or_show_main_window(true);
                        if let Some(tx) = EVENT_TX.get() {
                            let _ = tx.try_send(PlatformEvent::ShowWindow);
                        }
                    }
                    MENU_PROACTIVE => {
                        if let Some(tx) = EVENT_TX.get() {
                            let _ = tx.try_send(PlatformEvent::TriggerProactive);
                        }
                    }
                    MENU_QUIT => {
                        if let Some(tx) = EVENT_TX.get() {
                            let _ = tx.try_send(PlatformEvent::QuitApp);
                        }
                    }
                    _ => {}
                }
                LRESULT(0)
            }
            WM_DESTROY => LRESULT(0),
            _ => unsafe { DefWindowProcW(hwnd, msg, wparam, lparam) },
        }
    }

    pub fn start_tray_and_hotkey(tx: async_channel::Sender<PlatformEvent>) {
        let _ = EVENT_TX.set(tx);
        std::thread::spawn(move || unsafe {
            let Ok(hmod) = GetModuleHandleW(None) else {
                return;
            };
            let class_name = w!("YukiDesktopTrayClass");
            let wc = WNDCLASSW {
                lpfnWndProc: Some(tray_wnd_proc),
                hInstance: hmod.into(),
                lpszClassName: class_name,
                ..Default::default()
            };
            RegisterClassW(&wc);

            let Ok(hwnd) = CreateWindowExW(
                Default::default(),
                class_name,
                w!("YukiTrayHost"),
                Default::default(),
                0,
                0,
                0,
                0,
                None,
                None,
                Some(hmod.into()),
                None,
            ) else {
                return;
            };
            TRAY_HWND.store(hwnd.0 as isize, Ordering::SeqCst);

            // Global Hotkey: Alt + Space
            let _ = RegisterHotKey(
                Some(hwnd),
                HOTKEY_SUMMON_ID,
                MOD_ALT | MOD_NOREPEAT,
                VK_SPACE.0 as u32,
            );

            // System Tray Icon
            let hicon = create_yuki_hicon(32).unwrap_or_default();
            let mut nid = NOTIFYICONDATAW {
                cbSize: std::mem::size_of::<NOTIFYICONDATAW>() as u32,
                hWnd: hwnd,
                uID: 1,
                uFlags: NIF_ICON | NIF_MESSAGE | NIF_TIP,
                uCallbackMessage: WM_TRAY_ICON,
                hIcon: hicon,
                ..Default::default()
            };
            write_fixed_wide(&mut nid.szTip, "Yuki 私人智能体 (Alt+Space 呼出)");
            let _ = Shell_NotifyIconW(NIM_ADD, &nid);

            let mut msg = MSG::default();
            while GetMessageW(&mut msg, None, 0, 0).as_bool() {
                let _ = TranslateMessage(&msg);
                DispatchMessageW(&msg);
            }

            let _ = UnregisterHotKey(Some(hwnd), HOTKEY_SUMMON_ID);
            let _ = Shell_NotifyIconW(NIM_DELETE, &nid);
            if !hicon.is_invalid() {
                let _ = DestroyIcon(hicon);
            }
        });
    }

    pub fn cleanup_tray() {
        use windows::Win32::UI::WindowsAndMessaging::{PostMessageW, WM_QUIT};
        let raw = TRAY_HWND.swap(0, Ordering::SeqCst);
        if raw != 0 {
            unsafe {
                let hwnd = HWND(raw as *mut _);
                let _ = UnregisterHotKey(Some(hwnd), HOTKEY_SUMMON_ID);
                let nid = NOTIFYICONDATAW {
                    cbSize: std::mem::size_of::<NOTIFYICONDATAW>() as u32,
                    hWnd: hwnd,
                    uID: 1,
                    ..Default::default()
                };
                let _ = Shell_NotifyIconW(NIM_DELETE, &nid);
                let _ = PostMessageW(Some(hwnd), WM_QUIT, WPARAM(0), LPARAM(0));
            }
        }
    }

    pub fn open_url_native(target: &str) {
        use windows::Win32::UI::Shell::ShellExecuteW;
        use windows::Win32::UI::WindowsAndMessaging::SW_SHOWNORMAL;
        let trimmed = target.trim();
        if trimmed.is_empty() {
            return;
        }
        let op = to_wide("open");
        let file = to_wide(trimmed);
        unsafe {
            let _ = ShellExecuteW(
                None,
                PCWSTR(op.as_ptr()),
                PCWSTR(file.as_ptr()),
                PCWSTR::null(),
                PCWSTR::null(),
                SW_SHOWNORMAL,
            );
        }
    }
}

#[cfg(windows)]
pub use win_impl::{
    bind_main_window_icon, cleanup_tray, hide_to_tray, open_url_native, pick_any_file_dialog,
    read_clipboard_files, show_tray_notification, start_tray_and_hotkey,
};

use std::sync::atomic::{AtomicU32, Ordering as AtomicOrdering};

static TARGET_FPS: AtomicU32 = AtomicU32::new(120);

pub fn set_target_fps(fps: u32) {
    let clamped = match fps {
        240 => 240,
        120 => 120,
        _ => 60,
    };
    TARGET_FPS.store(clamped, AtomicOrdering::Relaxed);
}

pub fn get_target_fps() -> u32 {
    TARGET_FPS.load(AtomicOrdering::Relaxed)
}

pub fn frame_interval_ms() -> u64 {
    match get_target_fps() {
        240 => 4,
        120 => 8,
        _ => 16,
    }
}

#[cfg(windows)]
pub fn enable_high_res_timer() {
    use windows::Win32::Media::timeBeginPeriod;
    unsafe {
        let _ = timeBeginPeriod(1);
    }
}

#[cfg(not(windows))]
pub fn enable_high_res_timer() {}

#[cfg(windows)]
pub fn detect_display_refresh_hz() -> u32 {
    use windows::Win32::Graphics::Gdi::{
        DEVMODEW, ENUM_CURRENT_SETTINGS, EnumDisplaySettingsW,
    };
    let mut dm = DEVMODEW {
        dmSize: std::mem::size_of::<DEVMODEW>() as u16,
        ..Default::default()
    };
    let ok = unsafe { EnumDisplaySettingsW(None, ENUM_CURRENT_SETTINGS, &mut dm).as_bool() };
    if ok && dm.dmDisplayFrequency >= 30 && dm.dmDisplayFrequency <= 500 {
        dm.dmDisplayFrequency
    } else {
        60
    }
}

#[cfg(not(windows))]
pub fn detect_display_refresh_hz() -> u32 {
    60
}

#[cfg(not(windows))]
pub fn bind_main_window_icon() {}
#[cfg(not(windows))]
pub fn cleanup_tray() {}
#[cfg(not(windows))]
pub fn open_url_native(target: &str) {
    let trimmed = target.trim();
    if !trimmed.is_empty() {
        let _ = std::process::Command::new("xdg-open").arg(trimmed).spawn();
    }
}
#[cfg(not(windows))]
pub fn hide_to_tray() {}
#[cfg(not(windows))]
pub fn pick_image_file_dialog() -> Option<String> {
    None
}
#[cfg(not(windows))]
pub fn pick_any_file_dialog() -> Option<String> {
    None
}
#[cfg(not(windows))]
pub fn read_clipboard_files() -> Vec<String> {
    Vec::new()
}
#[cfg(not(windows))]
pub fn show_tray_notification(_title: &str, _body: &str) {}
#[cfg(not(windows))]
pub fn start_tray_and_hotkey(_tx: async_channel::Sender<PlatformEvent>) {}
