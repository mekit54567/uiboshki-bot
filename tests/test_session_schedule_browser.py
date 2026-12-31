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


# Перемена часового пояса между воскресеньем и понедельником.
LESSON = {
    "title": "Анализ данных", "start": "18:00", "end": "19:30",
    "start_iso": "2026-12-27T18:00:00+03:00", "end_iso": "2026-12-27T19:30:00+03:00",
    "kind": "лекция", "room": "А-1",
}
NEXT = {
    **LESSON, "title": "Базы данных", "start": "09:00", "end": "10:30",
    "start_iso": "2026-12-28T09:00:00+03:00", "end_iso": "2026-12-28T10:30:00+03:00",
}
DUE = {"id": 9, "subject": "Практика", "due_date": "2026-12-27", "due_time": "23:59", "days": 0}
AT = datetime.fromisoformat("2026-12-27T18:30:00+03:00")


def _serve(route):
    uri = urlsplit(route.request.url)
    path = uri.path
    if uri.hostname != "schedule.test":
        return route.abort()
    if path.startswith("/api/v1/"):
        key = path.removeprefix("/api/v1")
        if key == "/day":
            day = parse_qs(uri.query)["date"][0]
            lessons = {"2026-12-27": [LESSON], "2026-12-28": [NEXT]}.get(day, [])
            return route.fulfill(json={"date": day, "lessons": lessons})
        if key == "/week":
            return route.fulfill(json={"week": 17 if "12-21" in uri.query else 18, "days": []})
        return route.fulfill(json={
            "/today": {"date": "2026-12-27", "lessons": [LESSON], "tomorrow_first": NEXT,
                       "deadlines": {"active": 1, "soon": [DUE]}},
            "/meta": {"features": {"design2": True, "design3": "new"}},
            "/me": {"id": 222, "group": {"name": "Тестовая", "own": True}},
            "/deadlines": {"items": [DUE]},
        }.get(key, {}))
    if path == "/app":
        file = STATIC / "app-html" / "index.html"
    elif path.startswith(("/js/", "/css/", "/fonts/")):
        file = STATIC / "app-html" / path.lstrip("/")
    else:
        file = STATIC / path.lstrip("/")
    return route.fulfill(path=file) if file.is_file() else route.fulfill(status=404)


@pytest.mark.parametrize(("zone", "width"), [("Europe/Moscow", 390), ("Asia/Vladivostok", 320)])
def test_campus_time(zone, width):
    """Asia/Vladivostok соответствует поясу Хабаровска, UTC+10."""
    pw = pytest.importorskip("playwright.sync_api")
    exe = os.environ.get("CHROMIUM") or shutil.which("chromium")
    if not exe:
        pytest.skip("нужен Chromium")

    with pw.sync_playwright() as p:
        browser = p.chromium.launch(executable_path=exe)
        page = browser.new_page(viewport={"width": width, "height": 850}, timezone_id=zone,
                                service_workers="block", reduced_motion="reduce")
        page.set_default_timeout(5000)
        page.route("**/*", _serve)
        page.clock.set_fixed_time(AT)
        for key, value in {"uib_token": "fixture-only", "uib_design3": "new", "uib_dark_stage": "done",
                           "uib_theme": "light", "uib_toured": True, "uib_fresh_moved": True}.items():
            page.add_init_script(f"localStorage.setItem('flutter.{key}', JSON.stringify({json.dumps(value)}));")

        def shot(name):
            assert page.evaluate("document.documentElement.scrollWidth") == width
            folder = os.environ.get("SCHEDULE_SCREENSHOTS")
            if folder:
                page.screenshot(animations="disabled", path=f"{folder}/{name}-{width}.png")

        page.goto("https://schedule.test/app")
        today = page.locator("[data-tab=today]")
        pw.expect(today).to_contain_text("Анализ данных")
        pw.expect(today).to_contain_text("5 ч 29 мин")
        assert page.evaluate("[isoDay(), mondayOf(), minutesTo(now(), dueOf(" + json.dumps(DUE) + "))]") == [
            "2026-12-27", "2026-12-21", 329,
        ]
        shot("today")
        if zone == "Europe/Moscow":
            pw.expect(today).not_to_contain_text("местное")
        else:
            pw.expect(today).to_contain_text("01:00–02:30")
            pw.expect(today).to_contain_text("06:59")
            pw.expect(today).to_contain_text("28.12")
        page.get_by_role("tab", name="Неделя").click()
        week = page.locator("[data-tab=week]")
        pw.expect(week.locator(".wk-day.today")).to_have_attribute("data-i", "6")
        pw.expect(week).to_contain_text("Анализ данных")
        shot("week")
        page.get_by_role("tab", name="Сдать").click()
        due = page.locator("[data-tab=deadlines]")
        pw.expect(due).to_contain_text("Практика")
        if zone != "Europe/Moscow":
            pw.expect(due).to_contain_text("06:59")
        shot("deadline")

        # Оболочка приложения доступна, а все запросы данных теперь обрываются.
        page.route("**/api/**", lambda route: route.abort())
        page.reload()
        page.get_by_role("tab", name="Сегодня").click()
        pw.expect(today).to_contain_text("Анализ данных")
        pw.expect(today).to_contain_text("5 ч 29 мин")
        page.get_by_role("tab", name="Неделя").click()
        pw.expect(week.locator(".wk-day.today")).to_have_attribute("data-i", "6")
        page.clock.set_fixed_time(datetime.fromisoformat("2026-12-28T00:00:00+03:00"))
        page.reload()
        page.get_by_role("tab", name="Сегодня").click()
        pw.expect(today).to_contain_text("Базы данных")
        pw.expect(today).not_to_contain_text("Анализ данных")
        pw.expect(today).not_to_contain_text("Практика")
        shot("monday-offline")
        # После частичного восстановления связи /me и /week свежие, /today ещё из запаса.
        page.unroute("**/api/**")
        page.route("**/api/v1/today", lambda route: route.abort())
        page.reload()
        page.get_by_role("tab", name="Сегодня").click()
        pw.expect(today).to_contain_text("18 неделя")
        pw.expect(today).to_contain_text("Базы данных")
        pw.expect(today).not_to_contain_text("Анализ данных")
        # Без запаса за нужное число воскресенье не выдаём за понедельник.
        page.evaluate("localStorage.removeItem('uib_cache:/day?date=2026-12-28')")
        page.reload()
        page.get_by_role("tab", name="Сегодня").click()
        pw.expect(today).to_contain_text("Расписание на сегодня ещё не загружено")
        browser.close()


@pytest.mark.parametrize("zone", ["Europe/Moscow", "Asia/Vladivostok"])
def test_account_cache_races(zone):
    """Запросы прошлого входа не могут изменить новый профиль даже после обрыва сети."""
    pw = pytest.importorskip("playwright.sync_api")
    exe = os.environ.get("CHROMIUM") or shutil.which("chromium")
    if not exe:
        pytest.skip("нужен Chromium")
    with pw.sync_playwright() as p:
        browser = p.chromium.launch(executable_path=exe, args=["--mute-audio"])
        try:
            page = browser.new_page(timezone_id=zone, service_workers="block")
            page.route("**/*", lambda route: route.fulfill(body="<main></main>", content_type="text/html")
                       if route.request.url == "https://schedule.test/" else route.abort())
            page.goto("https://schedule.test/")
            page.add_script_tag(path=STATIC / "app-html/js/core.js")
            result = page.evaluate("""async () => {
                const out = {};
                for (const path of ["/sdo/grades", "/notify", "/today", "/me", "/inbox"]) {
                    Api.token = "first";
                    let finish;
                    window.fetch = () => new Promise(resolve => { finish = resolve; });
                    const old = Api.get(path).then(() => "accepted", () => "rejected");
                    Api.token = null;
                    Api.clearCache();
                    Api.token = "second";
                    window.fetch = async () => new Response('{"score":0}');
                    await Api.get(path);
                    finish(new Response('{"score":97}'));
                    const status = await old;
                    window.fetch = async () => { throw new TypeError("offline"); };
                    out[path] = [status, (await Api.get(path)).score];
                }
                let finish, unauthorized = 0;
                Api.onUnauthorized = () => { unauthorized++; };
                const delayed = () => new Promise(resolve => { finish = resolve; });
                window.fetch = delayed;
                const old = Api.get("/me").catch(() => null);
                Api.token = "third";
                finish(new Response(null, {status:401}));
                await old;
                out.late401 = unauthorized;
                out.afterSwitch = Api.cached("/me") === undefined;
                let fail;
                window.fetch = () => new Promise((_, reject) => { fail = reject; });
                const lost = Api.get("/notify").then(() => "accepted", () => "rejected");
                Api.token = "fourth";
                window.fetch = async () => new Response('{"new":true}');
                await Api.get("/notify");
                fail(new TypeError("offline"));
                out.lost = await lost;
                // Смена входа в другой вкладке, когда заголовки уже пришли, а тело ещё нет.
                let reading;
                const started = new Promise(resolve => { reading = resolve; });
                window.fetch = async () => ({status:200, text:() => new Promise(resolve => {
                    finish = resolve;
                    reading();
                })});
                const body = Api.get("/me").then(() => "accepted", () => "rejected");
                await started;
                Prefs.set("uib_token", "other-tab");
                finish('{"source":"stale"}');
                out.body = await body;
                window.fetch = delayed;
                const group = Api.get("/today").then(() => "accepted", () => "rejected");
                window.fetch = async () => new Response('{"group":{"name":"Б"}}');
                await Api.post("/me/group", {});
                finish(new Response('{"lessons":[]}'));
                out.group = await group;
                out.groupCache = Api.cached("/today") === undefined;
                window.fetch = async () => new Response(null, {status:401});
                await Api.get("/me").catch(() => null);
                out.current401 = unauthorized;
                return out;
            }""")
            for path in ("/sdo/grades", "/notify", "/today", "/me", "/inbox"):
                assert result[path] == ["rejected", 0], result
            assert result["late401"] == 0 and result["current401"] == 1
            assert result["afterSwitch"]
            assert result["lost"] == result["body"] == result["group"] == "rejected"
            assert result["groupCache"]
        finally:
            browser.close()


@pytest.mark.parametrize(("endpoint", "reply"), [
    ("/me/group", {"group": {"name": "Б"}}),
    ("/sdo/connect", {"group_changed": True}),
])
def test_group_changed_in_another_tab(endpoint, reply):
    """Тот же вход, но уже другая группа, пока старая вкладка ждёт расписание."""
    pw = pytest.importorskip("playwright.sync_api")
    exe = os.environ.get("CHROMIUM") or shutil.which("chromium")
    if not exe:
        pytest.skip("нужен Chromium")
    with pw.sync_playwright() as p:
        browser = p.chromium.launch(executable_path=exe, args=["--mute-audio"])
        try:
            context = browser.new_context(service_workers="block")
            context.route("**/*", lambda route: route.fulfill(body="<main></main>", content_type="text/html")
                          if route.request.url == "https://schedule.test/" else route.abort())
            first, second = context.new_page(), context.new_page()
            for tab in (first, second):
                tab.goto("https://schedule.test/")
                tab.add_script_tag(path=STATIC / "app-html/js/core.js")
            first.evaluate("""() => {
                Api.token = "same";
                Prefs.set("uib_cache:chats", "свой чат");
                Prefs.set("uib_cache:/sdo/grades", "старая группа");
            }""")
            # Между вкладками запись и её видимость могут приходиться на разные такты.
            second.wait_for_function(
                """() => Api.token === "same" && Prefs.get("uib_cache:/sdo/grades") === "старая группа" """,
                polling=25, timeout=5000,
            )
            for phase in ("headers", "body", "offline"):
                first.evaluate("""async phase => {
                    let started;
                    const ready = new Promise(resolve => { started = resolve; });
                    const pause = () => new Promise((resolve, reject) => {
                        window.finish = () => {
                            if (phase === "offline") reject(new TypeError("offline"));
                            const old = JSON.stringify({group:"А"});
                            resolve(phase === "body" ? old : new Response(old));
                        };
                        started();
                    });
                    window.fetch = phase === "body" ? async () => ({status:200, text:pause}) : pause;
                    window.pending = Api.get("/today").then(data => data.group, e => e.status);
                    await ready;
                }""", phase)
                stamp = second.evaluate("""async ([endpoint, reply]) => {
                    window.fetch = async () => new Response(JSON.stringify(reply));
                    await Api.post(endpoint);
                    window.fetch = async () => new Response(JSON.stringify({group:"Б"}));
                    await Api.get("/today");
                    return Api.groupStamp;
                }""", [endpoint, reply])
                # Сначала только метка. Старый ответ обязан отклоняться и без свежего кэша.
                first.wait_for_function("s => !!s && Api.groupStamp === s", arg=stamp, polling=25, timeout=5000)
                status = first.evaluate("""async () => {
                    window.finish();
                    return await window.pending;
                }""")
                assert status == 409, phase
                first.wait_for_function(
                    """s => Api.groupStamp === s && Api.cached("/today")?.group === "Б" """,
                    arg=stamp, polling=25, timeout=5000,
                )
                result = first.evaluate("""async () => {
                    window.fetch = async () => { throw new TypeError("offline"); };
                    return [(await Api.get("/today")).group, Api.token,
                            Prefs.get("uib_cache:chats"), Prefs.get("uib_cache:/sdo/grades")];
                }""")
                assert result == ["Б", "same", "свой чат", None], phase
                assert second.evaluate("Api.cached('/today').group") == "Б"
            second.evaluate("""async () => {
                window.fetch = async () => new Response('{"group_changed":false}');
                await Api.post("/sdo/connect");
            }""")
            first.reload()
            first.add_script_tag(path=STATIC / "app-html/js/core.js")
            assert first.evaluate("Api.cached('/today').group") == "Б"
            first.evaluate("Api.token = null")
            second.wait_for_function("() => Api.token === null && Api.cached('/today') === undefined",
                                     polling=25, timeout=5000)
        finally:
            browser.close()
