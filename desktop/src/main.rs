#![cfg_attr(target_os = "windows", windows_subsystem = "windows")]

mod api;
mod app;
mod icons;
mod markdown;
mod motion;
mod pc_bridge;
mod platform;
mod theme;
mod updater;
mod views;

use std::sync::Arc;

use gpui_kit::component::TitleBar;
use gpui_kit::*;

use crate::api::DesktopConfig;
use crate::app::YukiDesktopApp;
use crate::theme::{detect_windows_dark_mode, sync_gpui_theme};

fn main() {
    platform::enable_high_res_timer();
    let display_hz = platform::detect_display_refresh_hz();
    let cfg = DesktopConfig::load();
    platform::set_target_fps(cfg.effective_target_fps(display_hz));
    let dark = cfg.dark_mode.unwrap_or_else(detect_windows_dark_mode);

    let rt = Arc::new(
        tokio::runtime::Builder::new_multi_thread()
            .enable_all()
            .build()
            .expect("Failed to start Tokio runtime"),
    );

    gpui_kit::application()
        .with_assets(gpui_kit::assets::Assets)
        .run(move |cx| {
            gpui_kit::init(cx);
            sync_gpui_theme(dark, None, cx);

            let default_size = if let Some(disp) = cx.primary_display() {
                let db = disp.bounds().size;
                let max_w = (f32::from(db.width) - 72.0).max(1000.0);
                let max_h = (f32::from(db.height) - 88.0).max(660.0);
                let w = (f32::from(db.width) * 0.80)
                    .clamp(1180.0, 1520.0)
                    .min(max_w);
                let h = (f32::from(db.height) * 0.82)
                    .clamp(740.0, 940.0)
                    .min(max_h);
                size(px(w.round()), px(h.round()))
            } else {
                size(px(1320.), px(840.))
            };

            let opts = WindowOptions {
                window_bounds: Some(WindowBounds::Windowed(Bounds::centered(
                    None,
                    default_size,
                    cx,
                ))),
                window_min_size: Some(size(px(900.), px(600.))),
                window_background: WindowBackgroundAppearance::Opaque,
                ..TitleBar::window_options()
            };

            let cfg_c = cfg.clone();
            let rt_c = rt.clone();
            let (plat_tx, plat_rx) = async_channel::unbounded::<platform::PlatformEvent>();
            platform::start_tray_and_hotkey(plat_tx);

            gpui_kit::open_window(opts, cx, move |window, cx| {
                window.set_window_title("Yuki");
                platform::bind_main_window_icon();
                sync_gpui_theme(dark, Some(window), cx);
                cx.new(|cx| YukiDesktopApp::new(cfg_c, dark, rt_c, plat_rx, window, cx))
            })
            .detach_and_log_err(cx);
        });
}
