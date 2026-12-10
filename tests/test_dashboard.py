from pathlib import Path

import pytest

from polykal.scanner import Scanner

from tests.conftest import make_settings, no_sleep
from tests.test_scanner_session import _connectors

APP = Path(__file__).resolve().parents[1] / "dashboard" / "app.py"


async def test_streamlit_dashboard_renders_account(tmp_path, clock, monkeypatch):
    testing = pytest.importorskip("streamlit.testing.v1")
    settings = make_settings(tmp_path)
    scanner = Scanner(settings, connectors=_connectors(), session_id="s", clock=clock, sleep=no_sleep)
    await scanner.scan_once()

    (tmp_path / "config").mkdir()
    (tmp_path / "config" / "default.yaml").write_text(
        f"database:\n  path: {settings.database.path}\n", encoding="utf-8"
    )
    monkeypatch.chdir(tmp_path)
    app = testing.AppTest.from_file(str(APP), default_timeout=60).run()
    assert not app.exception
    labels = {m.label: m.value for m in app.metric}
    assert labels["Paper trades"] == "1"
    assert labels["Equity"] == "$1,008.25"
    assert len(app.tabs) == 10
