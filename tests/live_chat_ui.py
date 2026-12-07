"""Отдельный живой smoke PWA: python -m pytest -s tests/live_chat_ui.py"""
import pytest

from tests.test_chat_openrouter_ui import browser_smoke, ui_run  # noqa: F401
from tests.test_my_ai_browser import account, chromium, stand  # noqa: F401


@pytest.mark.parametrize("ui_run", [True], indirect=True)
def test_live_pwa(ui_run, stand, monkeypatch):  # noqa: F811
    browser_smoke(stand, monkeypatch, ui_run)
