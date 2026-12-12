"""控制台视觉收口：扁平无光斑/无模糊，明暗主题 token，表格列宽策略。"""

from __future__ import annotations

from pathlib import Path

from MyServer.dashboard.page import view_html

STATIC = Path(__file__).resolve().parents[1] / "MyServer" / "dashboard" / "static"


def test_no_glow_or_blur_in_console():
    html = view_html()
    css = (STATIC / "app.css").read_text(encoding="utf-8")
    assert "ms-glow" not in html
    assert "backdrop-filter" not in css
    assert "linear-gradient" not in css and "radial-gradient" not in css


def test_theme_tokens_cover_light_and_dark():
    css = (STATIC / "app.css").read_text(encoding="utf-8")
    assert '[data-theme="light"]' in css
    assert '[data-theme="dark"]' in css
    assert "--text:" in css and "--surface:" in css and "--border:" in css


def test_index_resolves_host_theme():
    index = (STATIC / "index.html").read_text(encoding="utf-8")
    assert "ep_theme" in index
    assert "data-theme" in index


def test_table_cells_declare_nowrap_or_wrap():
    css = (STATIC / "app.css").read_text(encoding="utf-8")
    assert ".ms-cell-nowrap" in css
    assert ".ms-cell-wrap" in css
    app = (STATIC / "app.js").read_text(encoding="utf-8")
    assert "ms-cell-nowrap" in app


def test_brand_version_filled_from_api():
    app = (STATIC / "app.js").read_text(encoding="utf-8")
    assert "brand-version" in app
    assert "data.version" in app
