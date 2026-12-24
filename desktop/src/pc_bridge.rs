//! Reverse PC Companion Bridge for Yuki Desktop (Zero-SSH).
//!
//! Connects to `10400` via persistent SSE (`GET /api/pc/stream`), executes
//! PowerShell / filesystem / live Win32 screen-capture / open actions silently
//! (`CREATE_NO_WINDOW`) on the user's Windows PC, and posts results back to
//! `POST /api/pc/result/{job_id}`.

use std::io::Cursor;
use std::path::Path;
use std::sync::Arc;
use std::sync::atomic::{AtomicBool, Ordering};
use std::time::Duration;

use base64::Engine;
use futures_util::StreamExt;
use reqwest::Client;
use serde::Deserialize;
use serde_json::{Value, json};

use crate::api::DesktopConfig;

#[derive(Debug, Deserialize)]
struct PcJob {
    job_id: String,
    action: String,
    #[serde(default)]
    args: Value,
}

pub fn local_hostname() -> String {
    std::env::var("COMPUTERNAME")
        .or_else(|_| std::env::var("HOSTNAME"))
        .unwrap_or_else(|_| "Windows-PC".to_string())
}

pub fn local_username() -> String {
    std::env::var("USERNAME")
        .or_else(|_| std::env::var("USER"))
        .unwrap_or_default()
}

pub fn spawn_pc_bridge(
    rt: Arc<tokio::runtime::Runtime>,
    cfg: Arc<std::sync::RwLock<DesktopConfig>>,
    enabled: Arc<AtomicBool>,
    connected: Arc<AtomicBool>,
) {
    rt.spawn(async move {
        let http = Client::builder()
            .connect_timeout(Duration::from_secs(10))
            .read_timeout(Duration::from_secs(40))
            .tcp_keepalive(Some(Duration::from_secs(20)))
            .build()
            .unwrap_or_else(|_| Client::new());

        let host = local_hostname();
        let user = local_username();
        let mut backoff_secs: u64 = 2;

        loop {
            if !enabled.load(Ordering::Relaxed) {
                connected.store(false, Ordering::Relaxed);
                tokio::time::sleep(Duration::from_millis(600)).await;
                continue;
            }

            let snap = cfg.read().map(|g| g.clone()).unwrap_or_default();
            let base = snap.server_url.trim_end_matches('/').to_string();
            let token = snap.auth_token.trim().to_string();

            let url = format!("{base}/api/pc/stream");
            let mut req = http
                .get(&url)
                .query(&[
                    ("hostname", host.as_str()),
                    ("username", user.as_str()),
                    ("os_name", "windows"),
                ])
                .header("Accept", "text/event-stream");
            if !token.is_empty() {
                req = req.header("Authorization", format!("Bearer {token}"));
            }

            match req.send().await {
                Ok(resp) if resp.status().is_success() => {
                    connected.store(true, Ordering::Relaxed);
                    backoff_secs = 2;
                    let mut stream = resp.bytes_stream();
                    let mut raw_buf: Vec<u8> = Vec::with_capacity(4096);
                    let mut cur_event = String::new();

                    while let Some(chunk_res) = stream.next().await {
                        if !enabled.load(Ordering::Relaxed) {
                            break;
                        }
                        let Ok(bytes) = chunk_res else {
                            break;
                        };
                        raw_buf.extend_from_slice(&bytes);
                        while let Some(pos) = raw_buf.iter().position(|&b| b == b'\n') {
                            let mut line_bytes: Vec<u8> = raw_buf.drain(..=pos).collect();
                            while matches!(line_bytes.last(), Some(b'\n' | b'\r')) {
                                line_bytes.pop();
                            }
                            let line = String::from_utf8_lossy(&line_bytes);
                            if line.is_empty() {
                                cur_event.clear();
                                continue;
                            }
                            if let Some(ev) = line.strip_prefix("event:") {
                                cur_event = ev.trim().to_string();
                            } else if let Some(data) = line.strip_prefix("data:") {
                                if cur_event == "job" {
                                    if let Ok(job) = serde_json::from_str::<PcJob>(data.trim()) {
                                        let http_c = http.clone();
                                        let base_c = base.clone();
                                        let token_c = token.clone();
                                        tokio::spawn(async move {
                                            let jid = job.job_id.clone();
                                            let res_val = tokio::task::spawn_blocking(move || {
                                                execute_pc_job(&job.action, &job.args)
                                            })
                                            .await
                                            .unwrap_or_else(|e| {
                                                json!({"ok": false, "error": format!("worker panic: {e}")})
                                            });

                                            let post_url = format!("{base_c}/api/pc/result/{jid}");
                                            let mut p = http_c.post(&post_url).json(&res_val);
                                            if !token_c.is_empty() {
                                                p = p.header(
                                                    "Authorization",
                                                    format!("Bearer {token_c}"),
                                                );
                                            }
                                            let _ = p.send().await;
                                        });
                                    }
                                }
                            }
                        }
                    }
                    connected.store(false, Ordering::Relaxed);
                }
                _ => {
                    connected.store(false, Ordering::Relaxed);
                }
            }

            tokio::time::sleep(Duration::from_secs(backoff_secs)).await;
            backoff_secs = (backoff_secs * 2).min(15);
        }
    });
}

fn execute_pc_job(action: &str, args: &Value) -> Value {
    match action {
        "exec" => run_powershell(args),
        "read_file" => read_local_file(args),
        "write_file" => write_local_file(args),
        "list_dir" => list_local_dir(args),
        "screenshot" => capture_primary_screen(),
        "open" => open_local_target(args),
        other => json!({"ok": false, "error": format!("Unknown PC action: {other}")}),
    }
}

fn truncate_chars(s: &str, max_chars: usize) -> (String, bool) {
    let mut chars = s.chars();
    let taken: String = chars.by_ref().take(max_chars).collect();
    let truncated = chars.next().is_some();
    (taken, truncated)
}

#[cfg(windows)]
fn run_powershell(args: &Value) -> Value {
    use std::os::windows::process::CommandExt;
    use std::process::{Command, Stdio};

    const CREATE_NO_WINDOW: u32 = 0x0800_0000;
    let command = args.get("command").and_then(|v| v.as_str()).unwrap_or("").trim();
    if command.is_empty() {
        return json!({"ok": false, "error": "command 不能为空"});
    }
    let cwd = args.get("cwd").and_then(|v| v.as_str()).unwrap_or("").trim();
    let timeout_s = args
        .get("timeout")
        .and_then(|v| v.as_u64())
        .unwrap_or(60)
        .clamp(3, 180);

    let wrapped = format!(
        "[Console]::OutputEncoding = [System.Text.Encoding]::UTF8; $OutputEncoding = [System.Text.Encoding]::UTF8; {command}"
    );

    let mut cmd = Command::new("powershell.exe");
    cmd.args([
        "-NoProfile",
        "-NonInteractive",
        "-ExecutionPolicy",
        "Bypass",
        "-Command",
        &wrapped,
    ])
    .stdout(Stdio::piped())
    .stderr(Stdio::piped())
    .creation_flags(CREATE_NO_WINDOW);

    if !cwd.is_empty() && Path::new(cwd).is_dir() {
        cmd.current_dir(cwd);
    }

    let mut child = match cmd.spawn() {
        Ok(c) => c,
        Err(e) => return json!({"ok": false, "error": format!("无法启动 PowerShell: {e}")}),
    };

    // Drain stdout & stderr concurrently on reader threads so >4KB Windows pipes NEVER deadlock!
    let stdout_pipe = child.stdout.take();
    let stderr_pipe = child.stderr.take();
    let out_handle = std::thread::spawn(move || {
        use std::io::Read;
        let mut buf = Vec::new();
        if let Some(p) = stdout_pipe {
            let _ = p.take(512 * 1024).read_to_end(&mut buf);
        }
        buf
    });
    let err_handle = std::thread::spawn(move || {
        use std::io::Read;
        let mut buf = Vec::new();
        if let Some(p) = stderr_pipe {
            let _ = p.take(128 * 1024).read_to_end(&mut buf);
        }
        buf
    });

    let start = std::time::Instant::now();
    let deadline = Duration::from_secs(timeout_s);
    let status = loop {
        match child.try_wait() {
            Ok(Some(st)) => break st,
            Ok(None) => {
                if start.elapsed() >= deadline {
                    let _ = child.kill();
                    let _ = child.wait();
                    return json!({"ok": false, "error": format!("命令超时（>{timeout_s}s）")});
                }
                std::thread::sleep(Duration::from_millis(35));
            }
            Err(e) => {
                let _ = child.kill();
                return json!({"ok": false, "error": format!("等待进程失败: {e}")});
            }
        }
    };

    let out_bytes = out_handle.join().unwrap_or_default();
    let err_bytes = err_handle.join().unwrap_or_default();
    let code = status.code().unwrap_or(-1);
    let stdout_raw = String::from_utf8_lossy(&out_bytes);
    let stderr_raw = String::from_utf8_lossy(&err_bytes);
    let (stdout, out_trunc) = truncate_chars(&stdout_raw, 24_000);
    let (stderr, _) = truncate_chars(&stderr_raw, 8_000);
    json!({
        "ok": code == 0,
        "returncode": code,
        "stdout": stdout,
        "stderr": stderr,
        "truncated": out_trunc,
        "hostname": local_hostname(),
    })
}

#[cfg(not(windows))]
fn run_powershell(_args: &Value) -> Value {
    json!({"ok": false, "error": "仅支持 Windows 桌面端"})
}

fn read_local_file(args: &Value) -> Value {
    let path = args.get("path").and_then(|v| v.as_str()).unwrap_or("").trim();
    if path.is_empty() {
        return json!({"ok": false, "error": "path 不能为空"});
    }
    let max_chars = args
        .get("max_chars")
        .and_then(|v| v.as_u64())
        .unwrap_or(24_000)
        .clamp(256, 120_000) as usize;
    use std::io::Read;
    match std::fs::File::open(path) {
        Ok(f) => {
            let size = f.metadata().map(|m| m.len()).unwrap_or(0);
            let byte_cap = (max_chars.saturating_mul(4) + 1024) as u64;
            let mut bytes = Vec::new();
            if let Err(e) = f.take(byte_cap).read_to_end(&mut bytes) {
                return json!({"ok": false, "path": path, "error": format!("读取文件失败: {e}")});
            }
            let decoded = String::from_utf8_lossy(&bytes);
            let (content, mut truncated) = truncate_chars(&decoded, max_chars);
            if size > byte_cap {
                truncated = true;
            }
            json!({
                "ok": true,
                "path": path,
                "size": size,
                "truncated": truncated,
                "content": content,
            })
        }
        Err(e) => json!({"ok": false, "path": path, "error": format!("读取文件失败: {e}")}),
    }
}

fn write_local_file(args: &Value) -> Value {
    use std::io::Write;
    let path = args.get("path").and_then(|v| v.as_str()).unwrap_or("").trim();
    let content = args.get("content").and_then(|v| v.as_str()).unwrap_or("");
    let append = args.get("append").and_then(|v| v.as_bool()).unwrap_or(false);
    if path.is_empty() {
        return json!({"ok": false, "error": "path 不能为空"});
    }
    let p = Path::new(path);
    if let Some(parent) = p.parent() {
        if !parent.as_os_str().is_empty() {
            let _ = std::fs::create_dir_all(parent);
        }
    }
    let res = if append {
        std::fs::OpenOptions::new()
            .create(true)
            .append(true)
            .open(p)
            .and_then(|mut f| f.write_all(content.as_bytes()))
    } else {
        std::fs::write(p, content.as_bytes())
    };
    match res {
        Ok(()) => json!({
            "ok": true,
            "path": path,
            "bytes_written": content.len(),
            "append": append,
        }),
        Err(e) => json!({"ok": false, "path": path, "error": format!("写入文件失败: {e}")}),
    }
}

fn list_local_dir(args: &Value) -> Value {
    let path = args.get("path").and_then(|v| v.as_str()).unwrap_or("").trim();
    if path.is_empty() {
        return json!({"ok": false, "error": "path 不能为空"});
    }
    let rd = match std::fs::read_dir(path) {
        Ok(r) => r,
        Err(e) => return json!({"ok": false, "path": path, "error": format!("读取目录失败: {e}")}),
    };
    let mut entries: Vec<(bool, String, u64)> = Vec::new();
    for entry in rd.flatten() {
        let name = entry.file_name().to_string_lossy().to_string();
        let meta = entry.metadata().ok();
        let is_dir = meta.as_ref().map(|m| m.is_dir()).unwrap_or(false);
        let size = meta.as_ref().map(|m| m.len()).unwrap_or(0);
        entries.push((is_dir, name, size));
    }
    entries.sort_by(|a, b| b.0.cmp(&a.0).then_with(|| a.1.to_lowercase().cmp(&b.1.to_lowercase())));
    let total = entries.len();
    let items: Vec<Value> = entries
        .into_iter()
        .take(200)
        .map(|(is_dir, name, size)| json!({"name": name, "is_dir": is_dir, "size": size}))
        .collect();
    json!({
        "ok": true,
        "path": path,
        "total": total,
        "entries": items,
    })
}

#[cfg(windows)]
fn open_local_target(args: &Value) -> Value {
    let target = args.get("target").and_then(|v| v.as_str()).unwrap_or("").trim();
    if target.is_empty() {
        return json!({"ok": false, "error": "target 不能为空"});
    }
    crate::platform::open_url_native(target);
    json!({"ok": true, "opened": target})
}

#[cfg(not(windows))]
fn open_local_target(_args: &Value) -> Value {
    json!({"ok": false, "error": "仅支持 Windows 桌面端"})
}

#[cfg(windows)]
fn capture_primary_screen() -> Value {
    use windows::Win32::Graphics::Gdi::{
        BI_RGB, BITMAPINFO, BITMAPINFOHEADER, BitBlt, CreateCompatibleBitmap, CreateCompatibleDC,
        DIB_RGB_COLORS, DeleteDC, DeleteObject, GetDC, GetDIBits, ReleaseDC, SRCCOPY, SelectObject,
    };
    use windows::Win32::UI::WindowsAndMessaging::{GetSystemMetrics, SM_CXSCREEN, SM_CYSCREEN};

    unsafe {
        let w = GetSystemMetrics(SM_CXSCREEN);
        let h = GetSystemMetrics(SM_CYSCREEN);
        if w <= 0 || h <= 0 {
            return json!({"ok": false, "error": "无法获取主屏幕尺寸"});
        }
        let hdc_screen = GetDC(None);
        if hdc_screen.is_invalid() {
            return json!({"ok": false, "error": "GetDC 失败"});
        }
        let hdc_mem = CreateCompatibleDC(Some(hdc_screen));
        let hbmp = CreateCompatibleBitmap(hdc_screen, w, h);
        let old = SelectObject(hdc_mem, hbmp.into());
        let blit_ok = BitBlt(hdc_mem, 0, 0, w, h, Some(hdc_screen), 0, 0, SRCCOPY).is_ok();

        let mut bmi = BITMAPINFO {
            bmiHeader: BITMAPINFOHEADER {
                biSize: std::mem::size_of::<BITMAPINFOHEADER>() as u32,
                biWidth: w,
                biHeight: -h, // top-down
                biPlanes: 1,
                biBitCount: 32,
                biCompression: BI_RGB.0,
                ..Default::default()
            },
            ..Default::default()
        };
        let mut bgra = vec![0u8; (w as usize) * (h as usize) * 4];
        let lines = if blit_ok {
            GetDIBits(
                hdc_mem,
                hbmp,
                0,
                h as u32,
                Some(bgra.as_mut_ptr() as *mut _),
                &mut bmi,
                DIB_RGB_COLORS,
            )
        } else {
            0
        };

        let _ = SelectObject(hdc_mem, old);
        let _ = DeleteObject(hbmp.into());
        let _ = DeleteDC(hdc_mem);
        let _ = ReleaseDC(None, hdc_screen);

        if lines == 0 {
            return json!({"ok": false, "error": "屏幕截取失败"});
        }

        let mut rgb = Vec::with_capacity((w as usize) * (h as usize) * 3);
        for px in bgra.chunks_exact(4) {
            rgb.push(px[2]);
            rgb.push(px[1]);
            rgb.push(px[0]);
        }
        let Some(img_buf) = image::RgbImage::from_raw(w as u32, h as u32, rgb) else {
            return json!({"ok": false, "error": "图像构建失败"});
        };
        let dyn_img = if w > 1920 {
            let nh = ((h as f32) * (1920.0 / (w as f32))).round() as u32;
            image::DynamicImage::ImageRgb8(img_buf).resize(
                1920,
                nh,
                image::imageops::FilterType::Triangle,
            )
        } else {
            image::DynamicImage::ImageRgb8(img_buf)
        };
        let mut out_bytes = Vec::new();
        let mut cur = Cursor::new(&mut out_bytes);
        if let Err(e) = dyn_img.write_to(&mut cur, image::ImageFormat::Jpeg) {
            return json!({"ok": false, "error": format!("编码截图失败: {e}")});
        }
        let b64 = base64::engine::general_purpose::STANDARD.encode(&out_bytes);
        json!({
            "ok": true,
            "width": dyn_img.width(),
            "height": dyn_img.height(),
            "image_format": "jpeg",
            "image_base64": b64,
            "hostname": local_hostname(),
        })
    }
}

#[cfg(not(windows))]
fn capture_primary_screen() -> Value {
    json!({"ok": false, "error": "仅支持 Windows 桌面端"})
}
