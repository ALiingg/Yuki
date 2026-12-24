//! Argus Fluent motion engine + Grok-style Animated Snowflake Thinking Emblem.

use std::cell::{Cell, RefCell};
use std::collections::HashMap;
use std::f32::consts::PI;
use std::rc::Rc;
use std::time::{Duration, Instant};

use gpui_kit::base::motion::{Transition, TransitionId, transition};
use gpui_kit::component::{Icon, IconName};
use gpui_kit::*;

pub fn bezier(x1: f32, y1: f32, x2: f32, y2: f32, t: f32) -> f32 {
    if t <= 0.0 {
        return 0.0;
    }
    if t >= 1.0 {
        return 1.0;
    }
    let curve = |p1: f32, p2: f32, u: f32| {
        let inv = 1.0 - u;
        3.0 * inv * inv * u * p1 + 3.0 * inv * u * u * p2 + u * u * u
    };
    let mut low = 0.0f32;
    let mut high = 1.0f32;
    for _ in 0..14 {
        let mid = (low + high) * 0.5;
        if curve(x1, x2, mid) < t {
            low = mid;
        } else {
            high = mid;
        }
    }
    curve(y1, y2, (low + high) * 0.5)
}

pub fn ease_out(t: f32) -> f32 {
    bezier(0.1, 0.9, 0.2, 1.0, t)
}

pub fn ease_enter(t: f32) -> f32 {
    bezier(0.33, 1.0, 0.68, 1.0, t)
}

pub fn ease_move(t: f32) -> f32 {
    bezier(0.33, 0.0, 0.1, 1.0, t)
}

pub fn ease_overshoot(t: f32) -> f32 {
    bezier(0.34, 1.56, 0.64, 1.0, t)
}

pub fn there_and_back(t: f32) -> f32 {
    (PI * ease_enter(t)).sin()
}

pub fn fluent(ms: u64, curve: fn(f32) -> f32) -> Transition {
    Transition::new(Duration::from_millis(ms)).ease(curve)
}

pub fn animate_f32(
    id: impl Into<TransitionId>,
    target: f32,
    ms: u64,
    curve: fn(f32) -> f32,
    reduced: bool,
    window: &mut Window,
    cx: &mut App,
) -> f32 {
    let policy = if reduced {
        Transition::new(Duration::ZERO)
    } else {
        fluent(ms, curve)
    };
    transition(id, target, policy, window, cx)
}

// ── Argus Icon Micro-Interactions ────────────────────────────────────────────

#[derive(Clone, Copy, Debug, PartialEq)]
pub enum IconMotionKind {
    Spin(f32),
    Swing(f32),
    Nudge(f32, f32),
    Pop,
    Enter,
}

#[derive(Clone, Copy, Debug, PartialEq)]
pub struct IconPose {
    pub scale: (f32, f32),
    pub turn: f32,
    pub shift: (f32, f32),
    pub alpha: f32,
}

impl IconPose {
    const REST: Self = Self {
        scale: (1.0, 1.0),
        turn: 0.0,
        shift: (0.0, 0.0),
        alpha: 1.0,
    };
}

impl IconMotionKind {
    pub fn duration(self) -> Duration {
        Duration::from_millis(match self {
            Self::Spin(deg) if deg.abs() >= 180.0 => 600,
            Self::Spin(_) => 420,
            Self::Swing(_) => 440,
            Self::Nudge(..) => 400,
            Self::Pop => 320,
            Self::Enter => 260,
        })
    }

    pub fn played(self, since: Option<Instant>, now: Instant) -> Option<f32> {
        let t = now.saturating_duration_since(since?).as_secs_f32()
            / self.duration().as_secs_f32();
        (t < 1.0).then_some(t)
    }

    pub fn pose(self, t: f32) -> IconPose {
        if t >= 1.0 {
            return IconPose::REST;
        }
        let t = t.max(0.0);
        match self {
            Self::Spin(deg) => IconPose {
                turn: deg.to_radians() * (1.0 - ease_move(t)),
                ..IconPose::REST
            },
            Self::Swing(deg) => IconPose {
                turn: deg.to_radians() * there_and_back(t),
                ..IconPose::REST
            },
            Self::Nudge(x, y) => {
                let far = there_and_back(t);
                IconPose {
                    shift: (x * far, y * far),
                    ..IconPose::REST
                }
            }
            Self::Pop => {
                let s = 1.0 + 0.14 * there_and_back(t);
                IconPose {
                    scale: (s, s),
                    ..IconPose::REST
                }
            }
            Self::Enter => {
                let s = 0.62 + 0.38 * ease_overshoot(t);
                IconPose {
                    scale: (s, s),
                    alpha: ease_out((t / 0.5).min(1.0)),
                    ..IconPose::REST
                }
            }
        }
    }
}

struct IconPlay {
    plays: u64,
    since: Option<Instant>,
    tag: &'static str,
    entered: bool,
}

#[derive(Clone, Default)]
pub struct IconMotions {
    plays: Rc<RefCell<HashMap<SharedString, IconPlay>>>,
    reduced: Rc<Cell<bool>>,
}

impl IconMotions {
    pub fn set_reduced(&self, reduced: bool) {
        self.reduced.set(reduced);
    }

    pub fn trigger(&self, key: &SharedString) {
        if self.reduced.get() {
            return;
        }
        if let Some(play) = self.plays.borrow_mut().get_mut(key) {
            play.plays += 1;
            play.since = Some(Instant::now());
            play.entered = false;
        }
    }

    pub fn render_icon(
        &self,
        key: impl Into<SharedString>,
        tag: &'static str,
        icon: IconName,
        motion_kind: IconMotionKind,
        color: Rgba,
        icon_size: Pixels,
    ) -> AnyElement {
        let key = key.into();
        let reduced = self.reduced.get();
        let (plays, entered, since) = {
            let mut map = self.plays.borrow_mut();
            if map.len() > 256 && !map.contains_key(&key) {
                map.clear();
            }
            let play = map.entry(key.clone()).or_insert(IconPlay {
                plays: 0,
                since: None,
                tag,
                entered: false,
            });
            if play.tag != tag {
                play.tag = tag;
                if !reduced {
                    play.plays += 1;
                    play.since = Some(Instant::now());
                    play.entered = true;
                }
            }
            (play.plays, play.entered, play.since)
        };

        let active_motion = if entered {
            IconMotionKind::Enter
        } else {
            motion_kind
        };
        let glyph = Icon::new(icon).size(icon_size).text_color(color);

        let now = Instant::now();
        let Some(since) = since
            .filter(|&at| !reduced && active_motion.played(Some(at), now).is_some())
        else {
            return glyph.into_any_element();
        };

        glyph
            .with_animation(
                ElementId::NamedInteger(format!("icon-m-{key}").into(), plays),
                Animation::new(active_motion.duration()),
                move |glyph, _| {
                    let t = active_motion
                        .played(Some(since), Instant::now())
                        .unwrap_or(1.0);
                    let pose = active_motion.pose(t);
                    if pose == IconPose::REST {
                        return glyph;
                    }
                    let glyph = glyph.transform(
                        Transformation::scale(size(pose.scale.0, pose.scale.1))
                            .with_rotation(radians(pose.turn))
                            .with_translation(point(px(pose.shift.0), px(pose.shift.1))),
                    );
                    if pose.alpha < 1.0 {
                        glyph.text_color(Hsla::from(color).opacity(pose.alpha))
                    } else {
                        glyph
                    }
                },
            )
            .into_any_element()
    }

    pub fn hover_probe(&self, key: impl Into<SharedString>) -> Stateful<Div> {
        let key = key.into();
        let motions = self.clone();
        div()
            .id(SharedString::from(format!("probe-{key}")))
            .absolute()
            .inset_0()
            .on_hover(move |hovered, _, _| {
                if *hovered {
                    motions.trigger(&key);
                }
            })
    }
}

// ── Grok-Style Animated Snowflake Thinking Emblem (GPU Canvas) ──────────────

fn paint_snowflake(
    bounds: Bounds<Pixels>,
    window: &mut Window,
    angle_rad: f32,
    orbit_angle: f32,
    pulse: f32,
    arm_color: Hsla,
    accent: Hsla,
    core_bg: Hsla,
    show_orbit: bool,
) {
    let cx = f32::from(bounds.origin.x) + f32::from(bounds.size.width) * 0.5;
    let cy = f32::from(bounds.origin.y) + f32::from(bounds.size.height) * 0.5;
    let r_full = f32::from(bounds.size.width).min(f32::from(bounds.size.height)) * 0.5;
    let r = r_full * (0.72 + 0.04 * pulse);
    let stroke_w = (r_full * 0.145).clamp(1.4, 3.6);

    // Continuous unbroken 360° outer ring with silky gliding luminous highlight
    if show_orbit {
        let ring_r = r_full * 0.92;
        let ring_sw = (r_full * 0.11).clamp(1.2, 2.2);
        let segs = 36usize;
        // Soft unbroken base track
        let mut track = PathBuilder::stroke(px(ring_sw));
        for i in 0..=segs {
            let a = (i as f32 / segs as f32) * 2.0 * PI;
            let pt = point(px(cx + ring_r * a.cos()), px(cy + ring_r * a.sin()));
            if i == 0 {
                track.move_to(pt);
            } else {
                track.line_to(pt);
            }
        }
        if let Ok(path) = track.build() {
            window.paint_path(path, Hsla { a: 0.24, ..accent });
        }

        // Smooth continuous cosine-gradient highlight gliding seamlessly around the full circle
        let segs_hi: usize = 18;
        let step = (2.0 * PI) / segs_hi as f32;
        for i in 0..segs_hi {
            let a0 = (i as f32) * step;
            let a1 = a0 + step * 1.18; // slight overlap avoids hairline gaps
            let amid = a0 + step * 0.5;
            let wave = ((1.0 + (amid - orbit_angle).cos()) * 0.5).powf(2.4);
            if wave < 0.08 {
                continue;
            }
            let mut seg = PathBuilder::stroke(px(ring_sw));
            seg.move_to(point(px(cx + ring_r * a0.cos()), px(cy + ring_r * a0.sin())));
            seg.line_to(point(px(cx + ring_r * a1.cos()), px(cy + ring_r * a1.sin())));
            if let Ok(path) = seg.build() {
                window.paint_path(path, Hsla { a: 0.78 * wave, ..accent });
            }
        }
    }

    // 6-point symmetrical snowflake crystal (3 axes + 6 chevrons)
    let mut pb = PathBuilder::stroke(px(stroke_w));
    for k in 0..6 {
        let a = angle_rad + (k as f32) * (PI / 3.0);
        let cos_a = a.cos();
        let sin_a = a.sin();

        // Main arm from core edge to tip
        let inner = r * 0.24;
        pb.move_to(point(px(cx + inner * cos_a), px(cy + inner * sin_a)));
        pb.line_to(point(px(cx + r * cos_a), px(cy + r * sin_a)));

        // Crystal chevron wings at 62% radius
        let branch_base = r * 0.58;
        let wing_len = r * 0.28;
        let bx = cx + branch_base * cos_a;
        let by = cy + branch_base * sin_a;
        for sign in [-1.0f32, 1.0f32] {
            let wa = a + sign * (PI / 4.2);
            pb.move_to(point(px(bx), px(by)));
            pb.line_to(point(
                px(bx + wing_len * wa.cos()),
                px(by + wing_len * wa.sin()),
            ));
        }
    }
    if let Ok(path) = pb.build() {
        window.paint_path(path, arm_color);
    }

    // Center ring + glowing ice-crystal core dot
    let draw_circle = |radius: f32, fill: Hsla, win: &mut Window| {
        let mut c = PathBuilder::fill();
        let steps = 18;
        for i in 0..=steps {
            let a = (i as f32 / steps as f32) * 2.0 * PI;
            let pt = point(px(cx + radius * a.cos()), px(cy + radius * a.sin()));
            if i == 0 {
                c.move_to(pt);
            } else {
                c.line_to(pt);
            }
        }
        if let Ok(path) = c.build() {
            win.paint_path(path, fill);
        }
    };

    draw_circle(r * 0.25, arm_color, window);
    draw_circle(r * 0.17, core_bg, window);
    draw_circle(r * (0.105 + 0.03 * pulse), accent, window);
}

/// Grok-style Animated Snowflake Thinking Emblem:
/// When `thinking == true`, smoothly performs a hypnotic ease-in-out 60° crystal step-rotation
/// synced with a breathing ice-blue aura & orbital sweep — matching Grok bot's thinking cadence.
pub fn snowflake_emblem(
    id: impl Into<ElementId>,
    size_px: f32,
    arm_color: Rgba,
    accent: Rgba,
    core_bg: Rgba,
    thinking: bool,
) -> AnyElement {
    let arm_h = Hsla::from(arm_color);
    let acc_h = Hsla::from(accent);
    let bg_h = Hsla::from(core_bg);

    if !thinking {
        return canvas(
            |_, _, _| (),
            move |bounds, _, window, _| {
                paint_snowflake(bounds, window, -PI / 2.0, 0.0, 0.0, arm_h, acc_h, bg_h, false);
            },
        )
        .size(px(size_px))
        .flex_shrink_0()
        .into_any_element();
    }

    let phase = Rc::new(Cell::new(0.0f32));
    let phase_paint = phase.clone();

    div()
        .size(px(size_px))
        .flex_shrink_0()
        .child(
            canvas(
                |_, _, _| (),
                move |bounds, _, window, _| {
                    let t = phase_paint.get();
                    // Seamless continuous linear rotation: 60° crystal symmetry + full 360° luminous outer ring
                    let angle = -PI / 2.0 + (PI / 3.0) * t;
                    let orbit = -PI / 2.0 + 2.0 * PI * t;
                    let pulse = 0.5 - 0.5 * (2.0 * PI * t).cos();
                    paint_snowflake(bounds, window, angle, orbit, pulse, arm_h, acc_h, bg_h, true);
                },
            )
            .size_full(),
        )
        .with_animation(
            id,
            Animation::new(Duration::from_millis(1800)).repeat(),
            move |el, delta| {
                phase.set(delta);
                el
            },
        )
        .into_any_element()
}

/// Argus-style indeterminate Fluent progress sweep bar (2.5px tall).
pub fn progress_sweep_bar(id: impl Into<ElementId>, accent: Rgba) -> impl IntoElement {
    div()
        .w_full()
        .h(px(2.5))
        .overflow_hidden()
        .relative()
        .bg(Hsla {
            a: 0.14,
            ..Hsla::from(accent)
        })
        .child(
            div()
                .absolute()
                .top_0()
                .bottom_0()
                .w(relative(0.38))
                .rounded_full()
                .bg(accent)
                .with_animation(
                    id,
                    Animation::new(Duration::from_millis(1350))
                        .repeat()
                        .with_easing(ease_move),
                    |bar, delta| bar.left(relative(-0.4 + 1.42 * delta)),
                ),
        )
}

/// Soft breathing indicator dot.
pub fn breathing_dot(id: impl Into<ElementId>, color: Rgba, active: bool) -> impl IntoElement {
    if !active {
        return div()
            .size(px(7.))
            .rounded_full()
            .bg(color)
            .into_any_element();
    }
    div()
        .relative()
        .size(px(10.))
        .flex()
        .items_center()
        .justify_center()
        .child(
            div()
                .absolute()
                .size(px(10.))
                .rounded_full()
                .bg(color)
                .with_animation(
                    id,
                    Animation::new(Duration::from_millis(1700)).repeat(),
                    |halo, delta| {
                        let pulse = (PI * delta).sin();
                        halo.opacity(0.45 * (1.0 - delta))
                            .size(px(6. + 8. * pulse))
                    },
                ),
        )
        .child(div().size(px(6.)).rounded_full().bg(color))
        .into_any_element()
}
