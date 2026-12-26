"""Локальная браузерная проверка нового чата на HTML PWA."""
import json
import re

import pytest

from tests.test_my_ai_browser import account, chromium, open_shell, stand  # noqa: F401


@pytest.mark.parametrize("fresh", [True, False], ids=["fresh", "classic"])
def test_new_chat_keeps_drafts_attachments_and_pending_answer_in_its_own_thread(stand, monkeypatch, fresh):  # noqa: F811
    page, origin = open_shell(stand, monkeypatch, 390, "light", fresh=fresh)
    title = "Исходный вопрос"
    state = {"current": "old-chat", "chats": [{
        "id": "old-chat", "title": title, "subject": "Анализ данных", "updated": 1796500000000,
        "log": [{"role": "user", "content": title}, {"role": "assistant", "content": "Исходный ответ"}],
    }]}
    page.add_init_script(
        f"localStorage.setItem('flutter.uib_cache:chats', JSON.stringify({json.dumps(state, ensure_ascii=False)}));",
    )
    page.route("**/api/v1/subjects", lambda r: r.fulfill(json={
        "subjects": [{"name": "Анализ данных", "lectures": True}], "quota": {"left": 9, "limit": 10},
    }))
    pending = []

    def queue(route):
        pending.append(route)

    page.route("**/api/v1/chat", queue)
    page.goto(origin + "/app")
    page.get_by_role("tab", name="Учёба", exact=True).click()
    page.get_by_role("button", name=re.compile("Kapi ИИ")).click()
    field = page.get_by_role("textbox", name="Вопрос")
    page.get_by_text(title, exact=True).wait_for()
    page.locator(".ch-top").get_by_text("Анализ данных", exact=True).wait_for()
    field.fill("Черновик старого чата")
    page.locator(".ch-file").set_input_files({"name": "old.txt", "mimeType": "text/plain", "buffer": b"old"})
    page.get_by_text("прикреплено: old.txt", exact=True).wait_for()
    page.get_by_role("button", name="Новый чат", exact=True).click()
    assert field.input_value() == ""
    assert not page.get_by_text("прикреплено: old.txt", exact=True).is_visible()
    page.locator(".ch-top").get_by_text("Все предметы", exact=True).wait_for()

    history = page.get_by_role("button", name="Прошлые чаты", exact=True)
    history.click()
    page.get_by_text(title, exact=True).click()
    page.locator(".ch-top").get_by_text("Анализ данных", exact=True).wait_for()
    field.fill("Вопрос со старым контекстом")
    page.get_by_role("button", name="Отправить", exact=True).click()
    page.wait_for_function("document.querySelector('.ch-send').disabled")
    page.get_by_role("button", name="Новый чат", exact=True).click()
    page.locator(".ch-top").get_by_text("Все предметы", exact=True).wait_for()
    assert len(pending) == 1
    assert pending[0].request.post_data_json["subject"] == "Анализ данных"
    pending.pop().fulfill(json={"content": "Ответ в старый чат", "html": "Ответ в старый чат", "reasoning": ""})

    field.fill("Первый вопрос нового чата")
    page.get_by_role("button", name="Отправить", exact=True).click()
    page.wait_for_function("document.querySelector('.ch-send').disabled")
    assert len(pending) == 1
    body = pending[0].request.post_data_json
    assert body == {"subject": "", "history": [{"role": "user", "content": "Первый вопрос нового чата"}]}
    pending.pop().fulfill(json={"content": "Ответ в новый чат", "html": "Ответ в новый чат", "reasoning": ""})
    page.get_by_text("Ответ в новый чат", exact=True).wait_for()
    assert not page.get_by_text("Ответ в старый чат", exact=True).is_visible()

    history.click()
    page.get_by_text(title, exact=True).click()
    page.locator(".ch-top").get_by_text("Анализ данных", exact=True).wait_for()
    page.get_by_text("Ответ в старый чат", exact=True).wait_for()
    assert not page.get_by_text("Ответ в новый чат", exact=True).is_visible()


@pytest.mark.parametrize("fresh", [True, False], ids=["fresh", "classic"])
def test_logout_while_chat_is_waiting_keeps_new_session_clean(stand, monkeypatch, fresh):  # noqa: F811
    page, origin = open_shell(stand, monkeypatch, 320, "dark", fresh=fresh)
    page.goto(origin + "/app")
    page.get_by_role("tab", name="Учёба", exact=True).click()
    page.get_by_role("button", name=re.compile("Kapi ИИ")).click()
    page.get_by_role("textbox", name="Вопрос").fill("Вопрос из предыдущего аккаунта")
    page.evaluate("""() => {
        const native = window.fetch;
        window.fetch = (url, opts) => url === "/api/v1/chat"
            ? new Promise(resolve => { window.finishChat = resolve; })
            : native(url, opts);
    }""")
    page.get_by_role("button", name="Отправить", exact=True).click()
    page.wait_for_function("typeof window.finishChat === 'function'")
    stored = page.evaluate("""async () => {
        await logout(true);
        Api.token = "next-session";
        Prefs.set("uib_cache:chats", "next-history");
        window.finishChat(new Response('{"content":"old","html":"old"}'));
        // Дожидаемся обработчика ответа и записи истории в очереди микрозадач.
        await new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve)));
        return Prefs.get("uib_cache:chats");
    }""")
    assert stored == "next-history"


@pytest.fixture
async def mini_group(account):  # noqa: F811
    from database import set_user_group
    from kapibara.core import config
    await set_user_group(222, config.HOME_GROUP_ID)


def test_telegram_mini_app_new_chat_resets_composer_and_restores_subject(mini_group, stand, monkeypatch):  # noqa: F811
    from kapibara.features.schedule import parser
    from kapibara.features.weather import forecast
    from tests.test_webapp_auth import BOT_TOKEN, _make_init_data
    from tests.test_webapp_smoke_browser import TG_STUB
    from webapp import deps

    async def no_mirea(*args, **kwargs):
        raise RuntimeError("Расписание недоступно на локальном стенде")

    async def no_weather(*args, **kwargs):
        return ""

    monkeypatch.setattr(forecast, "get_weather_for_morning", no_weather)
    monkeypatch.setattr(deps, "BOT_TOKEN", BOT_TOKEN)
    monkeypatch.setattr(parser, "fetch_schedule_raw", no_mirea)
    _, open_page, _, origin = stand
    page = open_page()
    page.route("**/api/subjects", lambda r: r.fulfill(json={
        "subjects": [{"name": "Анализ данных", "lectures": True}], "quota": None,
    }))
    page.add_init_script(TG_STUB % json.dumps(_make_init_data()))
    page.add_init_script('''
        localStorage.setItem('chats.current', 'old-chat');
        localStorage.setItem('chats.v1', JSON.stringify([{
            id: 'old-chat', title: 'Исходный вопрос', subject: 'Анализ данных', updated: 1796500000000,
            log: [{role: 'user', content: 'Исходный вопрос'}, {role: 'assistant', content: 'Исходный ответ'}],
        }]));
    ''')
    page.goto(origin + "/")
    page.wait_for_function("document.querySelectorAll('#daychips button').length === 6")
    page.evaluate("document.getElementById('onboard').classList.remove('open'); switchTab('chat')")
    page.wait_for_function("document.getElementById('chat-subject').value === 'Анализ данных'")
    page.locator("#chat-input").fill("Черновик старого чата")
    page.locator("#chat-file").set_input_files({"name": "old.txt", "mimeType": "text/plain", "buffer": b"old"})
    page.get_by_text("old.txt", exact=False).wait_for()
    page.get_by_role("button", name="Новый", exact=True).click()
    assert page.locator("#chat-input").input_value() == ""
    assert page.locator("#chat-subject").input_value() == ""
    assert not page.get_by_text("old.txt", exact=False).is_visible()
    page.get_by_role("button", name="Чаты", exact=True).click()
    page.get_by_text("Исходный вопрос", exact=True).click()
    assert page.locator("#chat-subject").input_value() == "Анализ данных"
    assert page.get_by_text("Исходный ответ", exact=True).is_visible()
