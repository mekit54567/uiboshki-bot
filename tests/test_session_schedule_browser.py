"""Синтетический iCal через парсер и настоящие экраны HTML PWA в Chromium."""
from datetime import date, datetime
import json
import os
from pathlib import Path
import shutil
from urllib.parse import parse_qs, urlsplit

import pytest

from kapibara.features.schedule.events import lessons_for_date, week_overview
from tests.test_session_schedule import _ICS, MONDAY, PRACTICE_DAY

STATIC = Path(__file__).resolve().parents[1] / "webapp" / "static"
TODAY = {"lessons": lessons_for_date(_ICS, MONDAY), "weather": "",
         "deadlines": {"active": 0, "soon": []}, "tomorrow_first": None}


@pytest.mark.parametrize(("width", "theme", "design"), [(320, "dark", "new"), (390, "light", "off")])
def test_session_ui(width, theme, design):
    playwright = pytest.importorskip("playwright.sync_api")
    exe = os.environ.get("CHROMIUM") or shutil.which("chromium")
    if not exe:
        pytest.skip("нужен Chromium")
    screenshots = os.environ.get("SCHEDULE_SCREENSHOTS")
    today_payload = TODAY

    def serve(route):
        uri = urlsplit(route.request.url)
        path = uri.path
        if uri.hostname != "schedule.test":
            return route.abort()
        if path.startswith("/api/v1/"):
            key = path.removeprefix("/api/v1")
            params = parse_qs(uri.query)
            if key == "/day":
                d = date.fromisoformat(params["date"][0])
                return route.fulfill(json={"date": d.isoformat(), "lessons": lessons_for_date(_ICS, d)})
            if key == "/week":
                d = date.fromisoformat(params["start"][0])
                return route.fulfill(json=week_overview(_ICS, d))
            return route.fulfill(json={
                "/today": today_payload, "/meta": {"features": {"design2": True, "design3": design}},
                "/me": {"id": 222, "first_name": "Тест", "group": {"name": "Тестовая", "own": True}},
            }.get(key, {}))
        if path == "/app":
            file = STATIC / "app-html" / "index.html"
        elif path.startswith(("/js/", "/css/", "/fonts/")):
            file = STATIC / "app-html" / path.lstrip("/")
        else:
            file = STATIC / path.lstrip("/")
        return route.fulfill(path=file) if file.is_file() else route.fulfill(status=404)

    with playwright.sync_playwright() as p:
        browser = p.chromium.launch(executable_path=exe)
        page = browser.new_page(viewport={"width": width, "height": 850}, color_scheme=theme, service_workers="block",
                                reduced_motion="reduce")
        page.set_default_timeout(6000)
        page.route("**/*", serve)
        page.clock.set_fixed_time(datetime.fromisoformat("2027-01-11T16:00:00+03:00"))
        for key, value in {"uib_token": "fixture-only", "uib_design3": design, "uib_dark_stage": "done",
                           "uib_theme": theme, "uib_toured": True, "uib_fresh_moved": True}.items():
            page.add_init_script(f"localStorage.setItem('flutter.{key}', JSON.stringify({json.dumps(value)}));")
        page.goto("https://schedule.test/app?tab=week")
        page.get_by_role("tab", name="Неделя").click()
        week = page.locator("[data-tab=week]")
        if design == "new":
            title = week.locator(".wk-head .ttl").bounding_box()
            search = week.get_by_role("button", name="Найти расписание").bounding_box()
            assert title and search and title["y"] + title["height"] <= search["y"]
        playwright.expect(week.get_by_text("Экзамен", exact=True)).to_be_visible()
        playwright.expect(week.get_by_text("Зачёт", exact=True)).to_be_visible()
        playwright.expect(week.locator('[data-i="0"] .wk-dots i')).to_have_count(1)
        playwright.expect(week.locator('[data-i="1"] .wk-dots i')).to_have_count(0)
        playwright.expect(week.get_by_text("Э Анализ данных", exact=True)).to_have_count(0)
        playwright.expect(week.get_by_text("Сессия", exact=True)).to_have_count(0)
        if screenshots:
            page.screenshot(animations="disabled", path=f"{screenshots}/week-list-{theme}-{width}.png")
        week.get_by_role("button", name="По дням").click()
        week.locator('button[data-i="0"]').click()
        playwright.expect(week.get_by_text("Экзамен", exact=True)).to_be_visible()
        playwright.expect(week.get_by_text("18:00", exact=True)).to_be_visible()
        playwright.expect(week.get_by_text("ИВЦ-126 (В-78)", exact=True)).to_be_visible()
        if screenshots:
            page.screenshot(animations="disabled", path=f"{screenshots}/week-exam-{theme}-{width}.png")
        week.locator('button[data-i="1"]').click()
        playwright.expect(week.get_by_text("Пар нет", exact=True)).to_be_visible()
        if screenshots:
            page.screenshot(animations="disabled", path=f"{screenshots}/week-empty-{theme}-{width}.png")
        week.get_by_role("button", name="Прошлая неделя").click()
        week.locator('button[data-i="5"]').click()
        playwright.expect(week.get_by_text("Консультация", exact=True)).to_be_visible()
        playwright.expect(week.get_by_text("12:40", exact=True)).to_be_visible()
        playwright.expect(week.get_by_text("Дистанционно (СДО)", exact=True)).to_be_visible()
        if screenshots:
            page.screenshot(animations="disabled", path=f"{screenshots}/week-consultation-{theme}-{width}.png")
        page.get_by_role("tab", name="Сегодня").click()
        today = page.locator("[data-tab=today]")
        playwright.expect(today.get_by_text("Экзамен", exact=True).first).to_be_visible()
        playwright.expect(today.get_by_text("Сессия", exact=True)).to_have_count(0)
        assert page.evaluate("document.documentElement.scrollWidth") == width
        if screenshots:
            page.screenshot(animations="disabled", path=f"{screenshots}/today-{theme}-{width}.png")
        # Декабрьская неделя: открываем тот же мобильный URL, что и у пользователя,
        # затем явно выбираем «Неделя» и нужный день в режиме «По дням».
        today_payload = {**TODAY, "lessons": lessons_for_date(_ICS, PRACTICE_DAY)}
        page.clock.set_fixed_time(datetime.fromisoformat("2026-12-23T12:00:00+03:00"))
        page.goto("https://schedule.test/app?tab=schedule")
        today = page.locator("[data-tab=today]")
        playwright.expect(today.get_by_text("Зачёт с оценкой", exact=True).first).to_be_visible()
        page.get_by_role("tab", name="Неделя").click()
        week = page.locator("[data-tab=week]")
        playwright.expect(week.locator('[data-i="2"] .wk-dots i')).to_have_count(1)
        playwright.expect(week.locator('[data-i="3"] .wk-dots i')).to_have_count(0)
        week.get_by_role("button", name="По дням").click()
        week.locator('button[data-i="2"]').click()
        playwright.expect(week.get_by_text("Зачёт с оценкой", exact=True)).to_be_visible()
        playwright.expect(week.get_by_text("Производственная практика", exact=True)).to_be_visible()
        playwright.expect(week.get_by_text("ЗД Производственная практика", exact=True)).to_have_count(0)
        playwright.expect(week.get_by_text("Сессия", exact=True)).to_have_count(0)
        for label in ("12:40", "14:10", "кафедра (В-78)"):
            playwright.expect(week.get_by_text(label, exact=True)).to_be_visible()
        assert page.evaluate("document.documentElement.scrollWidth") == width
        if screenshots:
            page.screenshot(animations="disabled", path=f"{screenshots}/week-graded-credit-{theme}-{width}.png")
        week.locator('button[data-i="3"]').click()
        playwright.expect(week.get_by_text("Пар нет", exact=True)).to_be_visible()
        browser.close()
