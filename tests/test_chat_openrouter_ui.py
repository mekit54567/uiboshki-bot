"""Дымовая проверка PWA с реальным локальным API. Для живого провайдера см. live_chat_ui.py."""
import re

import pytest

from tests.test_chat_openrouter import prepare
from tests.test_my_ai_browser import account, chromium, open_shell, stand  # noqa: F401


@pytest.fixture
async def ui_run(request, db, monkeypatch):
    return await prepare(db, monkeypatch, live=getattr(request, "param", False), size=1)


def browser_smoke(local_stand, monkeypatch, run):
    page, origin = open_shell(local_stand, monkeypatch, 390, "light")
    # open_shell подменяет фоновые API оболочки. Эти два обслуживает FastAPI.
    page.route(origin + "/api/v1/subjects", lambda route: route.continue_())
    def send_chat(route):
        run.begin("221", "13")
        route.continue_()
    page.route(origin + "/api/v1/chat", send_chat)
    page.goto(origin + "/app")
    page.get_by_role("tab", name="Учёба", exact=True).click()
    page.get_by_role("button", name=re.compile("Kapi ИИ")).click()
    page.get_by_role("textbox", name="Вопрос").fill("Сколько будет 13 умножить на 17? Ответь числом.")
    with page.expect_response(origin + "/api/v1/chat", timeout=150000) as response:
        page.get_by_role("button", name="Отправить", exact=True).click()
    assert response.value.status == 200
    page.get_by_text(re.compile(r"\b221\b")).last.wait_for()
    assert run.api == run.provider == 1


def test_chat_ui(ui_run, stand, monkeypatch):  # noqa: F811
    browser_smoke(stand, monkeypatch, ui_run)
