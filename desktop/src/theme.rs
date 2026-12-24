use gpui_kit::component::theme::{Theme, ThemeMode};
use gpui_kit::*;

/// Exact Argus Windows 11 Fluent palette adapted for Yuki Desktop.
#[derive(Clone, Copy)]
pub struct ArgusPalette {
    pub is_dark: bool,
    pub window_bg: Rgba,
    pub chrome_bg: Rgba,
    pub layer: Hsla,
    pub layer_strong: Hsla,
    pub card_bg: Rgba,
    pub surface_subtle: Rgba,
    pub hover: Hsla,
    pub hover_strong: Hsla,
    pub border: Hsla,
    pub border_strong: Hsla,
    pub ink: Rgba,
    pub ink_2: Rgba,
    pub ink_3: Rgba,
    pub accent: Rgba,
    pub on_accent: Rgba,
    pub accent_soft: Hsla,
    pub danger: Rgba,
    pub danger_soft: Hsla,
    pub success: Rgba,
    pub success_soft: Hsla,
    pub warn: Rgba,
    pub warn_soft: Hsla,
    pub code_bg: Rgba,
    pub user_bubble: Rgba,
}

impl ArgusPalette {
    pub fn of(dark: bool) -> Self {
        if dark {
            let accent = rgb(0x4cc2ff);
            let danger = rgb(0xff6a5c);
            let success = rgb(0x4fd18b);
            let warn = rgb(0xf4b446);
            Self {
                is_dark: true,
                window_bg: rgb(0x202020),
                chrome_bg: rgb(0x1c1d20),
                layer: hsla(0.0, 0.0, 1.0, 0.035),
                layer_strong: hsla(0.0, 0.0, 1.0, 0.06),
                card_bg: rgb(0x28292e),
                surface_subtle: rgb(0x24252a),
                hover: hsla(0.0, 0.0, 1.0, 0.045),
                hover_strong: hsla(0.0, 0.0, 1.0, 0.08),
                border: hsla(0.0, 0.0, 1.0, 0.075),
                border_strong: hsla(0.0, 0.0, 1.0, 0.13),
                ink: rgb(0xf1f2f6),
                ink_2: rgb(0xa9adbb),
                ink_3: rgb(0x6f7384),
                accent,
                on_accent: rgb(0x00213b),
                accent_soft: Hsla {
                    a: 0.16,
                    ..Hsla::from(accent)
                },
                danger,
                danger_soft: Hsla {
                    a: 0.16,
                    ..Hsla::from(danger)
                },
                success,
                success_soft: Hsla {
                    a: 0.15,
                    ..Hsla::from(success)
                },
                warn,
                warn_soft: Hsla {
                    a: 0.16,
                    ..Hsla::from(warn)
                },
                code_bg: rgb(0x14161b),
                user_bubble: rgb(0x253244),
            }
        } else {
            let accent = rgb(0x0067c0);
            let danger = rgb(0xc42b1c);
            let success = rgb(0x1f9d55);
            let warn = rgb(0xc27a00);
            Self {
                is_dark: false,
                window_bg: rgb(0xf3f3f3),
                chrome_bg: rgb(0xededef),
                layer: hsla(0.0, 0.0, 1.0, 0.55),
                layer_strong: hsla(0.0, 0.0, 1.0, 0.84),
                card_bg: rgb(0xfbfbfc),
                surface_subtle: rgb(0xf5f5f7),
                hover: hsla(0.0, 0.0, 0.0, 0.04),
                hover_strong: hsla(0.0, 0.0, 0.0, 0.07),
                border: hsla(0.0, 0.0, 0.0, 0.08),
                border_strong: hsla(0.0, 0.0, 0.0, 0.14),
                ink: rgb(0x1b1c22),
                ink_2: rgb(0x5b5f6d),
                ink_3: rgb(0x8e92a0),
                accent,
                on_accent: rgb(0xffffff),
                accent_soft: Hsla {
                    a: 0.11,
                    ..Hsla::from(accent)
                },
                danger,
                danger_soft: Hsla {
                    a: 0.11,
                    ..Hsla::from(danger)
                },
                success,
                success_soft: Hsla {
                    a: 0.11,
                    ..Hsla::from(success)
                },
                warn,
                warn_soft: Hsla {
                    a: 0.12,
                    ..Hsla::from(warn)
                },
                code_bg: rgb(0x1c1e26),
                user_bubble: rgb(0xe4effc),
            }
        }
    }
}

pub fn sync_gpui_theme(dark: bool, window: Option<&mut Window>, cx: &mut App) {
    let mode = if dark {
        ThemeMode::Dark
    } else {
        ThemeMode::Light
    };
    Theme::change(mode, window, cx);
    let p = ArgusPalette::of(dark);
    let theme = Theme::global_mut(cx);
    let mut tokens = theme.semantic_tokens();

    let control_face = if dark {
        Hsla::from(rgb(0x2d2e35))
    } else {
        Hsla::from(rgb(0xffffff))
    };

    tokens.colors.background = Hsla::from(p.window_bg);
    tokens.colors.foreground = Hsla::from(p.ink);
    tokens.colors.surface = Hsla::from(p.card_bg);
    tokens.colors.surface_foreground = Hsla::from(p.ink);
    tokens.colors.primary = Hsla::from(p.accent);
    tokens.colors.primary_foreground = Hsla::from(p.on_accent);
    tokens.colors.secondary = control_face;
    tokens.colors.secondary_foreground = Hsla::from(p.ink);
    tokens.colors.muted = p.layer;
    tokens.colors.muted_foreground = Hsla::from(p.ink_2);
    tokens.colors.accent = p.hover;
    tokens.colors.accent_foreground = Hsla::from(p.ink);
    tokens.colors.destructive = Hsla::from(p.danger);
    tokens.colors.destructive_foreground = Hsla::from(rgb(0xffffff));
    tokens.colors.border = p.border_strong;
    tokens.colors.input = control_face;
    tokens.colors.ring = Hsla::from(p.accent);

    theme.apply_semantic_tokens(&tokens);

    let primary_bg = Hsla::from(p.accent);
    let primary_hover = if dark {
        Hsla::from(rgb(0x63ccff))
    } else {
        Hsla::from(rgb(0x1678cc))
    };
    let primary_active = if dark {
        Hsla::from(rgb(0x3ab4f2))
    } else {
        Hsla::from(rgb(0x005aa8))
    };
    let primary_fg = Hsla::from(p.on_accent);

    let sec_hover = if dark {
        Hsla::from(rgb(0x363841))
    } else {
        Hsla::from(rgb(0xf4f5f8))
    };
    let sec_active = if dark {
        Hsla::from(rgb(0x25262d))
    } else {
        Hsla::from(rgb(0xeaecef))
    };

    let danger_bg = if dark {
        Hsla::from(rgb(0xe05246))
    } else {
        Hsla::from(rgb(0xc42b1c))
    };
    let danger_hover = if dark {
        Hsla::from(rgb(0xee6458))
    } else {
        Hsla::from(rgb(0xd43829))
    };
    let danger_active = if dark {
        Hsla::from(rgb(0xc74337))
    } else {
        Hsla::from(rgb(0xa82316))
    };
    let danger_fg = Hsla::from(rgb(0xffffff));

    theme.colors.primary = primary_bg;
    theme.colors.primary_hover = primary_hover;
    theme.colors.primary_active = primary_active;
    theme.colors.primary_foreground = primary_fg;

    theme.colors.button_primary = primary_bg;
    theme.colors.button_primary_hover = primary_hover;
    theme.colors.button_primary_active = primary_active;
    theme.colors.button_primary_foreground = primary_fg;

    theme.colors.button = control_face;
    theme.colors.button_hover = sec_hover;
    theme.colors.button_active = sec_active;
    theme.colors.button_foreground = Hsla::from(p.ink);
    theme.colors.input = p.border_strong;

    theme.colors.secondary = control_face;
    theme.colors.secondary_hover = sec_hover;
    theme.colors.secondary_active = sec_active;
    theme.colors.secondary_foreground = Hsla::from(p.ink);

    theme.colors.button_secondary = control_face;
    theme.colors.button_secondary_hover = sec_hover;
    theme.colors.button_secondary_active = sec_active;
    theme.colors.button_secondary_foreground = Hsla::from(p.ink);

    theme.colors.danger = danger_bg;
    theme.colors.danger_hover = danger_hover;
    theme.colors.danger_active = danger_active;
    theme.colors.danger_foreground = danger_fg;

    theme.colors.button_danger = danger_bg;
    theme.colors.button_danger_hover = danger_hover;
    theme.colors.button_danger_active = danger_active;
    theme.colors.button_danger_foreground = danger_fg;

    theme.colors.selection = Hsla::from(p.accent).opacity(if dark { 0.34 } else { 0.24 });
    theme.colors.link = Hsla::from(p.accent);
    theme.colors.link_hover = primary_hover;
    theme.colors.table_head = p.layer_strong;
    theme.colors.table_head_foreground = Hsla::from(p.ink);
    theme.colors.table_hover = p.hover;

    theme.radius = px(6.);
    theme.radius_lg = px(8.);
    theme.tokens = theme.colors.into();
    Theme::sync_base(cx);
}

#[cfg(windows)]
pub fn detect_windows_dark_mode() -> bool {
    use windows::Win32::System::Registry::{
        HKEY_CURRENT_USER, RRF_RT_REG_DWORD, RegGetValueW,
    };
    use windows::core::w;

    let mut value: u32 = 1;
    let mut size: u32 = std::mem::size_of::<u32>() as u32;
    let res = unsafe {
        RegGetValueW(
            HKEY_CURRENT_USER,
            w!("Software\\Microsoft\\Windows\\CurrentVersion\\Themes\\Personalize"),
            w!("AppsUseLightTheme"),
            RRF_RT_REG_DWORD,
            None,
            Some((&mut value as *mut u32).cast()),
            Some(&mut size),
        )
    };
    if res.is_ok() { value == 0 } else { true }
}

#[cfg(not(windows))]
pub fn detect_windows_dark_mode() -> bool {
    true
}
