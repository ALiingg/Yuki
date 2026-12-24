use std::cell::Cell;
use std::f32::consts::PI;
use std::rc::Rc;
use std::time::Duration;

use gpui_kit::*;

/// (icon_key, dark_hex, light_hex, label)
pub const BOT_ICON_SPECS: [(&str, u32, u32, &str); 7] = [
    ("ops", 0x38bdf8, 0x0284c7, "运维"),
    ("node", 0x10b981, 0x059669, "节点"),
    ("radar", 0x8b5cf6, 0x7c3aed, "情报"),
    ("code", 0x22d3ee, 0x0891b2, "开发"),
    ("spark", 0xf59e0b, 0xd97706, "创意"),
    ("vault", 0xfb7185, 0xe11d48, "安全"),
    ("orbit", 0x94a3b8, 0x475569, "通用"),
];

pub fn resolve_icon_key(avatar: &str, role_desc: &str, title: &str) -> &'static str {
    let av = avatar.trim().to_ascii_lowercase();
    for &(k, _, _, _) in &BOT_ICON_SPECS {
        if av == k {
            return k;
        }
    }
    let hay = format!("{} {} {}", role_desc, title, avatar).to_ascii_lowercase();
    if hay.contains("senmaas")
        || hay.contains("ops")
        || hay.contains("运维")
        || hay.contains("生产")
        || hay.contains("归档")
        || hay.contains("k8s")
        || hay.contains("mysql")
    {
        return "ops";
    }
    if hay.contains("10400")
        || hay.contains("node")
        || hay.contains("docker")
        || hay.contains("服务器")
        || hay.contains("节点")
        || hay.contains("管家")
    {
        return "node";
    }
    if hay.contains("radar")
        || hay.contains("调研")
        || hay.contains("情报")
        || hay.contains("搜索")
        || hay.contains("research")
        || hay.contains("news")
    {
        return "radar";
    }
    if hay.contains("code")
        || hay.contains("开发")
        || hay.contains("架构")
        || hay.contains("源码")
        || hay.contains("dev")
        || hay.contains("工程")
    {
        return "code";
    }
    if hay.contains("spark")
        || hay.contains("创意")
        || hay.contains("设计")
        || hay.contains("画")
        || hay.contains("视觉")
        || hay.contains("design")
    {
        return "spark";
    }
    if hay.contains("vault")
        || hay.contains("安全")
        || hay.contains("审计")
        || hay.contains("凭证")
        || hay.contains("密钥")
        || hay.contains("security")
    {
        return "vault";
    }
    "orbit"
}

pub fn icon_color(key: &str, is_dark: bool) -> Rgba {
    for &(k, d, l, _) in &BOT_ICON_SPECS {
        if k == key {
            return rgb(if is_dark { d } else { l });
        }
    }
    rgb(if is_dark { 0x94a3b8 } else { 0x475569 })
}

fn pt_xy(b: Bounds<Pixels>, x: f32, y: f32) -> Point<Pixels> {
    let ox = f32::from(b.origin.x);
    let oy = f32::from(b.origin.y);
    let w = f32::from(b.size.width);
    let h = f32::from(b.size.height);
    point(px(ox + w * (x / 36.0)), px(oy + h * (y / 36.0)))
}

fn draw_poly(
    b: Bounds<Pixels>,
    win: &mut Window,
    pts: &[(f32, f32)],
    close: bool,
    stroke_px: f32,
    color: Hsla,
) {
    if pts.len() < 2 {
        return;
    }
    let mut pb = PathBuilder::stroke(px(stroke_px));
    pb.move_to(pt_xy(b, pts[0].0, pts[0].1));
    for &(x, y) in &pts[1..] {
        pb.line_to(pt_xy(b, x, y));
    }
    if close {
        pb.line_to(pt_xy(b, pts[0].0, pts[0].1));
    }
    if let Ok(path) = pb.build() {
        win.paint_path(path, color);
    }
}

fn draw_fill_poly(b: Bounds<Pixels>, win: &mut Window, pts: &[(f32, f32)], color: Hsla) {
    if pts.len() < 3 {
        return;
    }
    let mut pb = PathBuilder::fill();
    pb.move_to(pt_xy(b, pts[0].0, pts[0].1));
    for &(x, y) in &pts[1..] {
        pb.line_to(pt_xy(b, x, y));
    }
    pb.line_to(pt_xy(b, pts[0].0, pts[0].1));
    if let Ok(path) = pb.build() {
        win.paint_path(path, color);
    }
}

fn draw_circle_stroke(
    b: Bounds<Pixels>,
    win: &mut Window,
    cx: f32,
    cy: f32,
    r: f32,
    stroke_px: f32,
    color: Hsla,
) {
    let segs = 24;
    let mut pb = PathBuilder::stroke(px(stroke_px));
    for i in 0..=segs {
        let a = (i as f32 / segs as f32) * 2.0 * PI;
        let p = pt_xy(b, cx + r * a.cos(), cy + r * a.sin());
        if i == 0 {
            pb.move_to(p);
        } else {
            pb.line_to(p);
        }
    }
    if let Ok(path) = pb.build() {
        win.paint_path(path, color);
    }
}

fn draw_circle_fill(b: Bounds<Pixels>, win: &mut Window, cx: f32, cy: f32, r: f32, color: Hsla) {
    let segs = 16;
    let mut pb = PathBuilder::fill();
    for i in 0..=segs {
        let a = (i as f32 / segs as f32) * 2.0 * PI;
        let p = pt_xy(b, cx + r * a.cos(), cy + r * a.sin());
        if i == 0 {
            pb.move_to(p);
        } else {
            pb.line_to(p);
        }
    }
    if let Ok(path) = pb.build() {
        win.paint_path(path, color);
    }
}

fn draw_ellipse_stroke(
    b: Bounds<Pixels>,
    win: &mut Window,
    rx: f32,
    ry: f32,
    rot_deg: f32,
    stroke_px: f32,
    color: Hsla,
) {
    let rot = rot_deg.to_radians();
    let (sr, cr) = rot.sin_cos();
    let segs = 28;
    let mut pb = PathBuilder::stroke(px(stroke_px));
    for i in 0..=segs {
        let a = (i as f32 / segs as f32) * 2.0 * PI;
        let lx = rx * a.cos();
        let ly = ry * a.sin();
        let gx = 18.0 + lx * cr - ly * sr;
        let gy = 18.0 + lx * sr + ly * cr;
        let p = pt_xy(b, gx, gy);
        if i == 0 {
            pb.move_to(p);
        } else {
            pb.line_to(p);
        }
    }
    if let Ok(path) = pb.build() {
        win.paint_path(path, color);
    }
}

fn paint_bot_icon(key: &'static str, b: Bounds<Pixels>, win: &mut Window, color: Rgba, is_dark: bool) {
    let s = f32::from(b.size.width).min(f32::from(b.size.height));
    let sw = (s * 0.085).clamp(1.25, 2.4);
    let primary = Hsla::from(color);
    let soft_fill = primary.opacity(if is_dark { 0.18 } else { 0.12 });
    let bright = if is_dark {
        Hsla {
            l: (primary.l + 0.22).min(0.95),
            ..primary
        }
    } else {
        Hsla {
            l: (primary.l - 0.08).max(0.18),
            ..primary
        }
    };

    match key {
        "ops" => {
            // Hexagonal terminal shield >_
            let hex = [
                (18.0, 3.5),
                (30.5, 10.7),
                (30.5, 25.3),
                (18.0, 32.5),
                (5.5, 25.3),
                (5.5, 10.7),
            ];
            draw_fill_poly(b, win, &hex, soft_fill);
            draw_poly(b, win, &hex, true, sw, primary);
            draw_poly(b, win, &[(12.2, 13.8), (16.8, 18.0), (12.2, 22.2)], false, sw * 1.1, bright);
            draw_poly(b, win, &[(18.8, 22.2), (24.2, 22.2)], false, sw * 1.1, primary);
        }
        "node" => {
            // Dual server rack
            let top = [(6.5, 7.5), (29.5, 7.5), (29.5, 15.8), (6.5, 15.8)];
            let bot = [(6.5, 20.2), (29.5, 20.2), (29.5, 28.5), (6.5, 28.5)];
            draw_fill_poly(b, win, &top, soft_fill);
            draw_fill_poly(b, win, &bot, soft_fill);
            draw_poly(b, win, &top, true, sw, primary);
            draw_poly(b, win, &bot, true, sw, primary);
            draw_circle_fill(b, win, 11.2, 11.65, 1.8, bright);
            draw_circle_fill(b, win, 11.2, 24.35, 1.8, primary);
            draw_poly(b, win, &[(16.2, 11.65), (25.0, 11.65)], false, sw, bright);
            draw_poly(b, win, &[(16.2, 24.35), (25.0, 24.35)], false, sw, primary);
        }
        "radar" => {
            // Orbital radar
            draw_circle_stroke(b, win, 18.0, 18.0, 12.2, sw * 0.9, primary.opacity(0.65));
            draw_circle_fill(b, win, 18.0, 18.0, 6.8, soft_fill);
            draw_circle_stroke(b, win, 18.0, 18.0, 6.8, sw * 0.9, primary);
            draw_poly(b, win, &[(18.0, 18.0), (26.2, 9.8)], false, sw * 1.1, bright);
            draw_circle_fill(b, win, 26.2, 9.8, 2.5, primary);
            draw_circle_fill(b, win, 18.0, 18.0, 2.2, bright);
        }
        "code" => {
            // Sharp </> brackets
            draw_poly(b, win, &[(13.0, 11.5), (6.5, 18.0), (13.0, 24.5)], false, sw * 1.15, primary);
            draw_poly(b, win, &[(23.0, 11.5), (29.5, 18.0), (23.0, 24.5)], false, sw * 1.15, primary);
            draw_poly(b, win, &[(20.5, 8.8), (15.5, 27.2)], false, sw * 1.1, bright);
        }
        "spark" => {
            // 4-point crystalline star
            let star = [
                (18.0, 4.5),
                (21.5, 14.5),
                (31.5, 18.0),
                (21.5, 21.5),
                (18.0, 31.5),
                (14.5, 21.5),
                (4.5, 18.0),
                (14.5, 14.5),
            ];
            draw_fill_poly(b, win, &star, soft_fill);
            draw_poly(b, win, &star, true, sw, primary);
            draw_circle_fill(b, win, 18.0, 18.0, 2.5, bright);
        }
        "vault" => {
            // Security lock shield
            let shield = [
                (18.0, 4.5),
                (29.0, 9.2),
                (29.0, 18.0),
                (24.8, 26.8),
                (18.0, 31.8),
                (11.2, 26.8),
                (7.0, 18.0),
                (7.0, 9.2),
            ];
            draw_fill_poly(b, win, &shield, soft_fill);
            draw_poly(b, win, &shield, true, sw, primary);
            draw_circle_stroke(b, win, 18.0, 16.4, 3.0, sw, bright);
            draw_poly(b, win, &[(18.0, 19.4), (18.0, 23.6)], false, sw, bright);
        }
        _ => {
            // Orbit core
            draw_ellipse_stroke(b, win, 12.8, 6.0, -30.0, sw * 0.95, primary);
            draw_ellipse_stroke(b, win, 12.8, 6.0, 30.0, sw * 0.95, bright);
            draw_circle_fill(b, win, 18.0, 18.0, 3.2, bright);
        }
    }
}

pub fn bot_vector_icon(key: &'static str, size_px: f32, is_dark: bool) -> AnyElement {
    let col = icon_color(key, is_dark);
    canvas(
        |_, _, _| (),
        move |bounds, _, window, _| {
            paint_bot_icon(key, bounds, window, col, is_dark);
        },
    )
    .size(px(size_px))
    .flex_shrink_0()
    .into_any_element()
}

pub fn bot_vector_badge(key: &'static str, badge_px: f32, is_dark: bool) -> AnyElement {
    let col = icon_color(key, is_dark);
    let hsla = Hsla::from(col);
    let bg = hsla.opacity(if is_dark { 0.16 } else { 0.12 });
    let border = hsla.opacity(if is_dark { 0.45 } else { 0.36 });
    let icon_sz = (badge_px * 0.64).max(14.0);
    div()
        .size(px(badge_px))
        .rounded(px(99.))
        .bg(bg)
        .border_1()
        .border_color(border)
        .flex_shrink_0()
        .flex()
        .items_center()
        .justify_center()
        .child(bot_vector_icon(key, icon_sz, is_dark))
        .into_any_element()
}

/// Worker bot's own vector icon badge with an optional smooth orbital ring when actively thinking/working.
/// Keeps each bot's unique icon intact (never swaps to Yuki's snowflake).
pub fn bot_vector_badge_animated(
    id: impl Into<ElementId>,
    key: &'static str,
    badge_px: f32,
    is_dark: bool,
    running: bool,
) -> AnyElement {
    if !running {
        return bot_vector_badge(key, badge_px, is_dark);
    }

    let col = icon_color(key, is_dark);
    let hsla = Hsla::from(col);
    let bg = hsla.opacity(if is_dark { 0.20 } else { 0.13 });
    let icon_sz = (badge_px * 0.60).max(13.0);

    let phase = Rc::new(Cell::new(0.0f32));
    let phase_paint = phase.clone();

    div()
        .relative()
        .size(px(badge_px))
        .rounded(px(99.))
        .bg(bg)
        .flex_shrink_0()
        .flex()
        .items_center()
        .justify_center()
        .child(bot_vector_icon(key, icon_sz, is_dark))
        .child(
            canvas(
                |_, _, _| (),
                move |bounds, _, window, _| {
                    let t = phase_paint.get();
                    let cx = f32::from(bounds.origin.x) + f32::from(bounds.size.width) * 0.5;
                    let cy = f32::from(bounds.origin.y) + f32::from(bounds.size.height) * 0.5;
                    let r = f32::from(bounds.size.width).min(f32::from(bounds.size.height)) * 0.5
                        - 1.1;
                    let sw = (r * 0.14).clamp(1.4, 2.3);
                    let segs = 36usize;
                    let step = (2.0 * PI) / segs as f32;
                    let orbit = -PI / 2.0 + t * 2.0 * PI;

                    // Continuous unbroken 360° circular ring track
                    let mut track = PathBuilder::stroke(px(sw));
                    for i in 0..=segs {
                        let a = (i as f32) * step;
                        let pt = point(px(cx + r * a.cos()), px(cy + r * a.sin()));
                        if i == 0 {
                            track.move_to(pt);
                        } else {
                            track.line_to(pt);
                        }
                    }
                    if let Ok(path) = track.build() {
                        window.paint_path(path, hsla.opacity(0.28));
                    }

                    // Smooth continuous luminous wave gliding seamlessly 360°
                    let segs_hi: usize = 18;
                    let step_hi = (2.0 * PI) / segs_hi as f32;
                    for i in 0..segs_hi {
                        let a0 = (i as f32) * step_hi;
                        let a1 = a0 + step_hi * 1.18;
                        let amid = a0 + step_hi * 0.5;
                        let wave = ((1.0 + (amid - orbit).cos()) * 0.5).powf(2.4);
                        if wave < 0.08 {
                            continue;
                        }
                        let mut seg = PathBuilder::stroke(px(sw));
                        seg.move_to(point(px(cx + r * a0.cos()), px(cy + r * a0.sin())));
                        seg.line_to(point(px(cx + r * a1.cos()), px(cy + r * a1.sin())));
                        if let Ok(path) = seg.build() {
                            window.paint_path(path, hsla.opacity(0.75 * wave));
                        }
                    }
                },
            )
            .absolute()
            .inset_0(),
        )
        .with_animation(
            id,
            Animation::new(Duration::from_millis(1600)).repeat(),
            move |el, delta| {
                phase.set(delta);
                el
            },
        )
        .into_any_element()
}
