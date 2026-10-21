"""Colores del tema activo de Katphi y hojas de estilo comunes del plugin."""
from __future__ import annotations

import html
import time

CATEGORY_LABELS = {
    "gaming": "Videojuegos", "music": "Música", "talk": "Charla", "creative": "Creatividad",
    "irl": "IRL", "education": "Educación", "tech": "Tecnología", "sports": "Deportes",
    "news": "Noticias", "other": "Otros",
}

_FALLBACK = {
    "surface_0": "#1A1A1A", "surface_1": "#222222", "surface_hover": "#303030",
    "border": "rgba(255,255,255,0.08)", "text_primary": "#F0F0F0",
    "text_secondary": "#A0A0A0", "text_muted": "#606060", "accent": "#4B9EFF",
    "success": "#3FB950", "warning": "#D29922", "error": "#F85149",
    "input_bg": "#222222", "input_border": "rgba(255,255,255,0.12)",
}


def theme_colors() -> dict:
    """Mismos nombres que KatphiPanelBase.get_theme_colors()."""
    try:
        from ui.core.theme_engine import get_theme_engine
        te = get_theme_engine()
        if te:
            c = te.get_theme_data().get("colors", {})
            return {
                "surface_0": c.get("background", _FALLBACK["surface_0"]),
                "surface_1": c.get("surface", _FALLBACK["surface_1"]),
                "surface_hover": c.get("hover", _FALLBACK["surface_hover"]),
                "border": c.get("border", _FALLBACK["border"]),
                "text_primary": c.get("primary", _FALLBACK["text_primary"]),
                "text_secondary": c.get("secondary", _FALLBACK["text_secondary"]),
                "text_muted": c.get("text_disabled", c.get("secondary", _FALLBACK["text_muted"])),
                "accent": c.get("accent", _FALLBACK["accent"]),
                "success": c.get("success", _FALLBACK["success"]),
                "warning": c.get("warning", _FALLBACK["warning"]),
                "error": c.get("error", _FALLBACK["error"]),
                "input_bg": c.get("input_background", c.get("surface", _FALLBACK["input_bg"])),
                "input_border": c.get("input_border", c.get("border", _FALLBACK["input_border"])),
            }
    except Exception:
        pass
    return dict(_FALLBACK)


def widget_qss(c: dict) -> str:
    return f"""
        QLabel {{ background: transparent; }}
        QLabel[role="muted"] {{ color: {c['text_secondary']}; font-size: 11px; }}
        QLabel[role="title"] {{ font-size: 15px; font-weight: 600; }}
        QLabel[role="live"] {{ color: #ffffff; background: {c['error']}; border-radius: 3px;
                               padding: 1px 6px; font-size: 10px; font-weight: 700; }}
        QLineEdit, QPlainTextEdit, QSpinBox, QComboBox {{
            background: {c['input_bg']}; border: 1px solid {c['input_border']};
            border-radius: 5px; padding: 5px 7px; color: {c['text_primary']};
        }}
        QLineEdit:focus, QPlainTextEdit:focus, QSpinBox:focus, QComboBox:focus {{
            border-color: {c['accent']};
        }}
        QPushButton {{
            background: {c['surface_1']}; border: 1px solid {c['border']}; border-radius: 5px;
            padding: 5px 12px; color: {c['text_primary']};
        }}
        QPushButton:hover {{ background: {c['surface_hover']}; }}
        QPushButton:disabled {{ color: {c['text_muted']}; }}
        QPushButton[role="primary"] {{
            background: {c['accent']}; border: none; color: #ffffff; font-weight: 600;
            padding: 8px 14px;
        }}
        QPushButton[role="danger"] {{
            background: {c['error']}; border: none; color: #ffffff; font-weight: 600;
            padding: 8px 14px;
        }}
        QListWidget, QTableWidget {{
            background: {c['surface_0']}; border: 1px solid {c['border']}; border-radius: 6px;
            outline: none;
        }}
        QListWidget::item {{ padding: 6px 8px; border-bottom: 1px solid {c['border']}; }}
        QListWidget::item:selected, QTableWidget::item:selected {{
            background: {c['surface_hover']}; color: {c['text_primary']};
        }}
        QGroupBox {{
            border: 1px solid {c['border']}; border-radius: 6px; margin-top: 14px;
            padding: 10px 8px 8px 8px; font-weight: 600;
        }}
        QGroupBox::title {{ subcontrol-origin: margin; left: 10px; padding: 0 4px;
                            color: {c['text_secondary']}; }}
        QCheckBox {{ background: transparent; }}
    """


def fmt_kbps(kbps) -> str:
    try:
        kbps = float(kbps)
    except (TypeError, ValueError):
        return "—"
    return f"{kbps / 1000:.1f} Mbps" if kbps >= 1000 else f"{kbps:.0f} kbps"


def fmt_duration(started_ms) -> str:
    if not started_ms:
        return ""
    secs = max(0, int(time.time() - started_ms / 1000))
    h, rem = divmod(secs, 3600)
    m, s = divmod(rem, 60)
    return f"{h}:{m:02d}:{s:02d}" if h else f"{m}:{s:02d}"


def esc(text) -> str:
    return html.escape(str(text or ""))
