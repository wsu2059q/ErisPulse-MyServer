"""版本单一真相：pyproject / 包 / get_meta / 后端接口一致，前端无硬编码。"""

from __future__ import annotations

import re
import tomllib
from pathlib import Path

import MyServer
from MyServer.Main import Main
from MyServer.dashboard.page import view_html

ROOT = Path(__file__).resolve().parents[1]
STATIC = ROOT / "MyServer" / "dashboard" / "static"


def test_version_matches_pyproject():
    pyproject = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    assert MyServer.__version__ == pyproject["project"]["version"]
    meta = Main.get_meta()
    version = meta["version"] if isinstance(meta, dict) else meta.version
    assert version == MyServer.__version__


async def test_overview_reports_package_version(main):
    from MyServer.dashboard import DashboardIntegration

    data = await DashboardIntegration(main)._api_overview(None)
    assert data["version"] == MyServer.__version__
    assert data["local_name"] == "local"


def test_view_html_has_no_template_version():
    html = view_html()
    assert "__MS_VERSION__" not in html
    assert 'id="brand-version"' in html
    # 包版本不进模板，侧栏版本由 /api/overview 下发
    assert MyServer.__version__ not in html


def test_frontend_has_no_hardcoded_version():
    ui = (STATIC / "ui.js").read_text(encoding="utf-8")
    app = (STATIC / "app.js").read_text(encoding="utf-8")
    assert not re.search(r'\bversion\s*:\s*"\d+\.\d+', ui)
    assert not re.search(r'"[23]\.\d+\.\d+"', app)
