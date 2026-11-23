"""Colores del tema activo de Katphi y hojas de estilo comunes del plugin."""
from __future__ import annotations

from katnet._tr import tr
import html
import time

CATEGORY_LABELS = {
    "gaming": tr("Videojuegos"), "music": tr("Música"), "talk": tr("Charla"), "creative": tr("Creatividad"),
    "irl": "IRL", "education": tr("Educación"), "tech": tr("Tecnología"), "sports": tr("Deportes"),
    "news": tr("Noticias"), "other": tr("Otros"),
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
        QCheckBox {{ background: transparent; spacing: 8px; }}
        QCheckBox::indicator {{ width: 14px; height: 14px; border-radius: 4px;
                                border: 1px solid {c['input_border']}; background: {c['input_bg']}; }}
        QCheckBox::indicator:checked {{ background: {c['accent']}; border-color: {c['accent']}; }}
        QCheckBox::indicator:hover {{ border-color: {c['accent']}; }}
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


def fmt_size(n) -> str:
    try:
        n = float(n)
    except (TypeError, ValueError):
        return ""
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if n < 1024 or unit == "TB":
            return f"{n:.0f} {unit}" if unit == "B" else f"{n:.1f} {unit}"
        n /= 1024
    return ""


def fmt_time(ts_ms, full: bool = False) -> str:
    """Hora si es de hoy; si no, fecha corta."""
    if not ts_ms:
        return ""
    t = time.localtime(ts_ms / 1000)
    now = time.localtime()
    if full:
        return time.strftime("%d/%m/%Y %H:%M", t)
    if t.tm_yday == now.tm_yday and t.tm_year == now.tm_year:
        return time.strftime("%H:%M", t)
    if t.tm_year == now.tm_year:
        return time.strftime("%d/%m", t)
    return time.strftime("%d/%m/%y", t)


def is_dark(c: dict) -> bool:
    col = c.get("surface_0", "#1A1A1A").lstrip("#")
    try:
        r, g, b = int(col[0:2], 16), int(col[2:4], 16), int(col[4:6], 16)
    except (ValueError, IndexError):
        return True
    return (0.299 * r + 0.587 * g + 0.114 * b) < 128


def mix(c1: str, c2: str, t: float) -> str:
    """Mezcla dos colores #RRGGBB (t=0 → c1, t=1 → c2)."""
    try:
        a = [int(c1.lstrip("#")[i:i + 2], 16) for i in (0, 2, 4)]
        b = [int(c2.lstrip("#")[i:i + 2], 16) for i in (0, 2, 4)]
    except ValueError:
        return c1
    return "#" + "".join(f"{round(x + (y - x) * t):02x}" for x, y in zip(a, b))


def app_qss(c: dict) -> str:
    """Hoja de estilo de la ventana de Katphi Net."""
    raised = mix(c["surface_0"], c["text_primary"], 0.06 if is_dark(c) else 0.04)
    return widget_qss(c) + f"""
        QWidget {{ color: {c['text_primary']}; }}
        QDialog {{ background: {c['surface_0']}; }}
        QWidget#knRoot {{ background: {c['surface_0']}; color: {c['text_primary']}; }}
        QWidget#knRail {{ background: {raised}; border-right: 1px solid {c['border']}; }}
        QToolButton#knNav {{ border: none; border-radius: 8px; padding: 8px; background: transparent; }}
        QToolButton#knNav:hover {{ background: {c['surface_hover']}; }}
        QToolButton#knNav:checked {{ background: {mix(c['surface_0'], c['accent'], 0.18)}; }}
        QToolButton#knTool {{ border: none; border-radius: 6px; padding: 5px; background: transparent; }}
        QToolButton#knTool:hover {{ background: {c['surface_hover']}; }}
        QToolButton#knTool:disabled {{ background: transparent; }}
        QWidget#knSide {{ background: {c['surface_0']}; border-right: 1px solid {c['border']}; }}
        QScrollArea#knScroll, QWidget#knBody {{ background: {c['surface_0']}; border: none; }}
        QWidget#knHeader {{ background: {c['surface_0']}; border-bottom: 1px solid {c['border']}; }}
        QWidget#knComposer {{ background: {c['surface_0']}; border-top: 1px solid {c['border']}; }}
        QListWidget#knList {{ border: none; background: transparent; }}
        QListWidget#knList::item {{ border: none; padding: 0; }}
        QListWidget#knList::item:selected {{ background: {mix(c['surface_0'], c['accent'], 0.16)}; }}
        QListWidget#knList::item:hover {{ background: {c['surface_hover']}; }}
        QListWidget#knChat {{ border: none; background: {c['surface_0']}; }}
        QListWidget#knChat::item, QListWidget#knChat::item:selected, QListWidget#knChat::item:hover {{
            background: transparent; border: none; padding: 0; margin: 0; }}
        QFrame#knBubbleIn {{ background: {raised}; border-radius: 12px; }}
        QFrame#knBubbleOut {{ background: {mix(c['surface_0'], c['accent'], 0.28 if is_dark(c) else 0.18)};
                              border-radius: 12px; }}
        QFrame#knQuote {{ border-left: 3px solid {c['accent']}; background: transparent; padding-left: 6px; }}
        QFrame#knFileCard {{ background: {mix(raised, c['surface_0'], 0.3)}; border: 1px solid {c['border']};
                             border-radius: 8px; }}
        QFrame#knCard {{ background: {raised}; border: 1px solid {c['border']}; border-radius: 10px; }}
        QLabel#knBadge {{ background: {c['accent']}; color: #ffffff; border-radius: 9px; padding: 0 6px;
                          font-size: 11px; font-weight: 600; }}
        QLabel#knTitle {{ font-size: 15px; font-weight: 600; }}
        QLabel#knH1 {{ font-size: 20px; font-weight: 600; }}
        QLabel#knMuted {{ color: {c['text_secondary']}; }}
        QLabel#knSystem {{ color: {c['text_secondary']}; font-size: 12px; }}
        QPlainTextEdit#knInput {{ border: 1px solid {c['input_border']}; border-radius: 18px;
                                  padding: 7px 12px; background: {c['input_bg']}; }}
        QProgressBar {{ border: none; background: {c['surface_hover']}; border-radius: 3px; height: 6px;
                        text-align: center; }}
        QProgressBar::chunk {{ background: {c['accent']}; border-radius: 3px; }}
        QTableWidget#knTable {{ border: none; background: transparent; gridline-color: transparent; }}
        QTableWidget#knTable::item {{ padding: 4px 6px; border-bottom: 1px solid {c['border']}; }}
        QHeaderView {{ background: {c['surface_0']}; border: none; }}
        QTableCornerButton::section {{ background: {c['surface_0']}; border: none; }}
        QPushButton[flat="true"] {{ background: transparent; border: none; padding: 4px 6px;
                                    color: {c['text_primary']}; }}
        QPushButton[flat="true"]:hover {{ background: {c['surface_hover']}; }}
        QPushButton[flat="true"]:checked {{ background: {mix(c['surface_0'], c['accent'], 0.18)};
                                            color: {c['accent']}; border-radius: 6px; }}
        QHeaderView::section {{ background: {c['surface_0']}; border: none; border-bottom: 1px solid {c['border']};
                                padding: 6px; color: {c['text_secondary']}; font-weight: 600; }}
        QMenu {{ background: {raised}; border: 1px solid {c['border']}; padding: 4px; }}
        QMenu::item {{ padding: 6px 18px 6px 10px; border-radius: 4px; }}
        QMenu::item:selected {{ background: {c['surface_hover']}; }}
        QScrollBar:vertical {{ background: transparent; width: 8px; margin: 0; }}
        QScrollBar::handle:vertical {{ background: {c['surface_hover']}; border-radius: 4px; min-height: 30px; }}
        QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical {{ height: 0; }}
    """
