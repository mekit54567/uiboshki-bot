"""
Дымовой тест WebApp в настоящем Chromium: главная открывается на тестовой
базе без ошибок JS. Ловит то, что node-проверки (tests/test_webapp_static.py)
не видят: порядок скриптов, обращения к DOM при загрузке, сломанный запуск
из main.js. Telegram — заглушкой window.Telegram.WebApp (скрипт telegram.org
не грузим). Нет Playwright или Chromium (как в CI) — тест пропускается.
"""
import asyncio
import os
import socket
from pathlib import Path

import pytest

from tests.test_webapp_auth import BOT_TOKEN, _make_init_data

CHROMIUM = "/opt/pw-browsers/chromium-1194/chrome-linux/chrome"

try:
    from playwright.sync_api import sync_playwright
except Exception:          # нет пакета — пропускаем
    sync_playwright = None

pytestmark = pytest.mark.skipif(sync_playwright is None or not os.path.exists(CHROMIUM),
                                reason="нужны Playwright и Chromium")


def test_postcard_control_cannot_scroll_the_picture():
    """Центрирование кнопки не должно прокручивать рисунок вслед за слоем снега."""
    site = Path(__file__).resolve().parents[1] / "webapp" / "static" / "site"
    base = "https://postcard.test/site/"
    files = {base + f.name: f for f in site.glob("new-year-2027.*")}
    files.update({base + "fonts/" + f.name: f for f in (site / "fonts").glob("*.woff2")})

    def local(route):
        path = files.get(route.request.url)
        if path is None:
            route.abort()
        else:
            route.fulfill(path=path)

    with sync_playwright() as pw:
        browser = pw.chromium.launch(executable_path=CHROMIUM)
        try:
            page = browser.new_page(reduced_motion="no-preference")
            page.route("**/*", local)
            page.goto(base + "new-year-2027.html")
            page.evaluate("document.fonts.ready.then(() => true)")
            assert page.locator("figure img").evaluate("img => img.naturalWidth > 0")
            toggle = page.get_by_role("checkbox", name="Остановить снег")
            for width, height in ((390, 844), (844, 390), (320, 568)):
                page.set_viewport_size({"width": width, "height": height})
                toggle.evaluate("el => el.scrollIntoView({block:'center', inline:'center'})")
                toggle.focus()
                was_paused = toggle.is_checked()
                page.keyboard.press("Space")
                assert toggle.is_checked() != was_paused
                assert page.locator("figure").evaluate("""f => {
                    const image = f.querySelector("img").getBoundingClientRect();
                    const frame = f.getBoundingClientRect();
                    return f.scrollTop === 0 && f.scrollLeft === 0
                        && Math.abs(image.top - frame.top) < 1 && Math.abs(image.left - frame.left) < 1;
                }"""), (width, height)
        finally:
            browser.close()


def test_submission_requires_explicit_confirmation():
    """Результат без state не должен превращаться в успех даже при наличии status."""
    root = Path(__file__).resolve().parents[1] / "webapp" / "static"
    with sync_playwright() as pw:
        browser = pw.chromium.launch(executable_path=CHROMIUM)
        try:
            page = browser.new_page()
            page.route("**/*", lambda route: route.abort())
            page.set_content('<input id="submit-file" type="file"><div id="submit-body"></div><main></main>')
            page.add_script_tag(content="""
                const esc = String, escapeHtml = String, icon = () => "", capy = () => "", on = () => {};
                const Sheet = {show(html, init) {
                    const box = document.querySelector("main");
                    box.innerHTML = html;
                    init(box, () => {});
                }};
                const Api = {get() {}, post() {}, put() {}, del() {}};
            """)
            for name in ("js/more.js", "app-html/js/screens/deadlines.js", "app-html/js/screens/extras.js"):
                page.add_script_tag(path=root / name)
            for payload, expected in [
                (None, "unknown"), ({"status": "Отправлено для оценивания"}, "unknown"),
                ({"state": True}, "unknown"), ({"state": "pending"}, "unknown"),
                ({"state": "draft"}, "draft"), ({"state": "submitted"}, "submitted"),
            ]:
                state, award = page.evaluate("""r => {
                    const state = dlSubmissionState(r);
                    dlDoneSheet("", state, "");
                    submitting = {item:{subject:"Тест", description:""}, files:[]};
                    renderSubmit("done", r);
                    let award = false;
                    AcStore._submitted = () => { award = true; };
                    AcStore.onApi("POST", "/sdo/submit", {deadline_id:7}, r);
                    return [state, award];
                }""", payload)
                assert state == expected
                assert award == (state == "submitted")
                assert page.locator("main .ttl").inner_text() == {
                    "submitted": "Сдано", "draft": "Сохранено черновиком", "unknown": "Проверь сдачу в СДО",
                }[state]
                assert (page.locator("#submit-body h3").inner_text() == "Отправлено") == (state == "submitted")
        finally:
            browser.close()

TG_STUB = """
window.Telegram = { WebApp: {
  initData: %s, initDataUnsafe: { user: { id: 222, first_name: "Alice" } },
  platform: "tdesktop", colorScheme: "dark", themeParams: {}, version: "7.0",
  isVersionAtLeast: () => false, ready() {}, expand() {}, setHeaderColor() {},
  onEvent() {}, offEvent() {}, openLink() {}, openTelegramLink() {},
  BackButton: { onClick() {}, offClick() {}, show() {}, hide() {} },
  HapticFeedback: { impactOccurred() {}, notificationOccurred() {} },
} };
"""


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _browse(url: str, init_data: str):
    """Открыть главную и пройтись по вкладкам; → (ошибки JS, текст карточки сверху).
    Браузер — в своём потоке: у цикла теста запуск подпроцессов не работает."""
    import json
    errors = []
    with sync_playwright() as p:
        browser = p.chromium.launch(executable_path=CHROMIUM)
        page = browser.new_page(viewport={"width": 390, "height": 844})
        page.on("pageerror", lambda e: errors.append(str(e)))
        # 4xx/5xx API (СДО не подключён и т.п.) Chromium тоже пишет в консоль — это не ошибки JS
        page.on("console", lambda m: m.type == "error" and "Failed to load resource" not in m.text
                and errors.append(m.text))
        page.route("https://telegram.org/**", lambda route: route.abort())
        page.add_init_script(TG_STUB % json.dumps(init_data))
        page.goto(url)
        page.wait_for_function("document.querySelectorAll('#daychips button').length === 6")
        page.wait_for_function("document.getElementById('hero').textContent.includes('Повторить')")
        hero = page.inner_text("#hero")
        page.evaluate("document.getElementById('onboard').classList.remove('open')")   # знакомство не мешает
        # первый вход — лист согласия (152-ФЗ): без галочки «Продолжить» неактивна
        page.wait_for_selector("#consent-sheet.open")
        assert page.is_disabled("#pd-go")
        page.click("#consent-sheet .consent-box")
        page.click("#pd-go")
        page.wait_for_selector("#consent-sheet.open", state="hidden")
        for tab in ("search", "chat", "sdo", "today"):
            page.click(f"nav.tabs button[data-tab='{tab}']")
        page.wait_for_timeout(300)
        browser.close()
    return errors, hero


@pytest.mark.asyncio
async def test_home_opens_without_js_errors(db, monkeypatch):
    import bot
    import kapibara.features.weather.forecast
    from kapibara.features.schedule import parser as schedule_parser
    import webapp.deps as deps

    async def mirea_down(*a, **k):
        raise RuntimeError("МИРЭА не отвечает")

    async def no_weather(*a, **k):
        return ""

    monkeypatch.setattr(deps, "BOT_TOKEN", BOT_TOKEN)
    from kapibara.core import config
    await db.upsert_user(222, "", "Alice")
    await db.set_user_group(222, config.HOME_GROUP_ID)          # группа уже выбрана — лист выбора не мешает
    monkeypatch.setattr(schedule_parser, "fetch_schedule_raw", mirea_down)
    monkeypatch.setattr(kapibara.features.weather.forecast, "get_weather_for_morning", no_weather)
    port = _free_port()
    server, task = bot.start_webapp(port)
    try:
        for _ in range(50):
            if server.started:
                break
            await asyncio.sleep(0.1)
        errors, hero = await asyncio.to_thread(_browse, f"http://127.0.0.1:{port}/", _make_init_data())
        assert not errors, errors
        assert "НЕ ЗАГРУЗИЛОСЬ" in hero.upper() and "Повторить" in hero     # МИРЭА лежит — так и пишем
    finally:
        await bot.stop_webapp(server, task)


def _landing(url: str) -> str:
    """Корень в обычном браузере (initData пустой) → адрес, где оказались."""
    import json
    with sync_playwright() as p:
        browser = p.chromium.launch(executable_path=CHROMIUM)
        page = browser.new_page()
        page.route("https://telegram.org/**", lambda route: route.abort())
        page.add_init_script(TG_STUB % json.dumps(""))
        page.goto(url)
        page.wait_for_url("**/about")
        final = page.url
        browser.close()
    return final


@pytest.mark.asyncio
async def test_root_in_plain_browser_goes_to_site(db, monkeypatch):
    """www.uiboshki.ru вне Telegram — сайт /about, а не приложение без входа."""
    import bot
    port = _free_port()
    server, task = bot.start_webapp(port)
    try:
        for _ in range(50):
            if server.started:
                break
            await asyncio.sleep(0.1)
        final = await asyncio.to_thread(_landing, f"http://127.0.0.1:{port}/")
        assert final.endswith("/about")
    finally:
        await bot.stop_webapp(server, task)


async def _pwa_user(db, monkeypatch) -> str:
    """Знакомый пользователь с выбранной группой. Внешние источники в тесте не нужны."""
    from database.privacy import give_consent
    from database.sessions import create_session
    from kapibara.core import config
    from kapibara.features.privacy import privacy
    from kapibara.features.schedule import parser
    from kapibara.features.weather import forecast

    async def fixed_weather(*args, **kwargs):
        # В пустой тестовой базе нет названия группы. Шапка всегда содержит прогноз с нашего API.
        return "+18°C, ясно"

    async def offline(*args, **kwargs):
        raise RuntimeError("МИРЭА не отвечает")

    monkeypatch.setattr(parser, "fetch_schedule_raw", offline)
    monkeypatch.setattr(forecast, "get_weather_for_morning", fixed_weather)
    await db.upsert_user(222, "", "Alice")
    await db.set_user_group(222, config.HOME_GROUP_ID)
    await give_consent(222, "pd", privacy.VERSION, "app")
    return await create_session(222, "test")


def _pwa(url: str, token: str, standalone: bool = False) -> tuple[bool, bool | float, list]:
    """Дождаться фактического экрана /app. На iPhone измерить начало шапки «Сегодня»."""
    import json
    errors = []
    with sync_playwright() as p:
        browser = p.chromium.launch(executable_path=CHROMIUM)
        page = browser.new_page(
            viewport={"width": 390, "height": 844}, is_mobile=True,
            user_agent="Mozilla/5.0 (iPhone; CPU iPhone OS 18_0 like Mac OS X) AppleWebKit/605.1.15 Mobile",
        )
        page.on("pageerror", lambda e: errors.append(str(e)))
        page.route("https://telegram.org/**", lambda route: route.abort())
        page.add_init_script(TG_STUB % json.dumps(""))
        if token:
            page.add_init_script(f"localStorage.setItem('uib_token', {json.dumps(token)})")
        if standalone:
            page.add_init_script("Object.defineProperty(navigator, 'standalone', { get: () => true })")
            # Передаём вырез браузеру. Если в CSS пропадёт env(safe-area-inset-top), проверка упадёт.
            page.context.new_cdp_session(page).send(
                "Emulation.setSafeAreaInsetsOverride", {"insets": {"top": 44, "bottom": 34}},
            )
        page.goto(url)
        login = page.get_by_role("button", name="Войти через Telegram")
        home = page.locator(".td-top")
        (home if token else login).wait_for(timeout=10000)
        if token:
            assert page.evaluate("localStorage.getItem('uib_token') === null")
            assert page.evaluate("JSON.parse(localStorage.getItem('flutter.uib_token'))") == token
        if standalone:
            assert page.locator("html.ios-home").count() == 1
        visible = login.is_visible()
        content = home.locator('[data-act="wx"]').filter(has_text="+18")
        if token:
            content.wait_for(timeout=5000)
        result = content.evaluate("e => e.getBoundingClientRect().top") if standalone else content.is_visible()
        browser.close()
    return visible, result, errors


@pytest.mark.asyncio
async def test_pwa_login_screen_and_token(db, monkeypatch):
    """Этап 2: /app вне Telegram — без входа «Войти через Telegram», с токеном — приложение."""
    import bot
    import webapp.deps as deps
    monkeypatch.setattr(deps, "BOT_TOKEN", BOT_TOKEN)
    token = await _pwa_user(db, monkeypatch)
    port = _free_port()
    server, task = bot.start_webapp(port)
    try:
        for _ in range(50):
            if server.started:
                break
            await asyncio.sleep(0.1)
        login, _, errors = await asyncio.to_thread(_pwa, f"http://127.0.0.1:{port}/app", "")
        assert login and not errors, errors
        login, home, errors = await asyncio.to_thread(_pwa, f"http://127.0.0.1:{port}/app", token)
        assert not login and home and not errors, errors
    finally:
        await bot.stop_webapp(server, task)


@pytest.mark.asyncio
async def test_pwa_home_screen_header_below_clock(db, monkeypatch):
    """Баг (скрин владельца, iPhone 16 Pro): PWA с экрана «Домой» — шапка под часами.
    В режиме standalone учитываются и вырез (44 px), и собственный отступ шапки."""
    import bot
    import webapp.deps as deps
    monkeypatch.setattr(deps, "BOT_TOKEN", BOT_TOKEN)
    token = await _pwa_user(db, monkeypatch)
    port = _free_port()
    server, task = bot.start_webapp(port)
    try:
        for _ in range(50):
            if server.started:
                break
            await asyncio.sleep(0.1)
        _, top, errors = await asyncio.to_thread(_pwa, f"http://127.0.0.1:{port}/app", token, True)
        assert not errors, errors
        assert top >= 52
        _, home, _ = await asyncio.to_thread(_pwa, f"http://127.0.0.1:{port}/app", token)
        assert home
    finally:
        await bot.stop_webapp(server, task)


# ── Ночь 09.10: сайт ──
SITE_FIO = "Константинопольский-Великорецкий Александр Владимирович"


def _site_layout(url: str, width: int) -> dict:
    """/about на узком экране: поиск с длинными названиями и расписание преподавателя."""
    with sync_playwright() as p:
        browser = p.chromium.launch(executable_path=CHROMIUM)
        page = browser.new_page(viewport={"width": width, "height": 800})
        page.goto(url + "/about")
        page.fill("#schedule-query", "иванов")
        page.wait_for_selector(".search-results button")
        page.click(".search-results button[data-i='1']")
        page.wait_for_selector(".schedule-heading h3")
        res = page.evaluate("""() => {
          const r = (q) => document.querySelector(q).getBoundingClientRect();
          const ph = r('.phone'), ex = r('.demo-expand');
          // слово заголовка (до пробела или дефиса) не рвётся на две строки: один прямоугольник
          const t = document.querySelector('.schedule-heading h3').firstChild, words = [];
          for (const m of t.textContent.matchAll(/[^\\s-]+/g)) {
            const rg = document.createRange(); rg.setStart(t, m.index); rg.setEnd(t, m.index + m[0].length);
            words.push([m[0], rg.getClientRects().length]);
          }
          return {scroll: document.documentElement.scrollWidth, inner: innerWidth, words,
                  expandUnderPhone: ex.left < ph.right && ex.right > ph.left && ex.top < ph.bottom && ex.bottom > ph.top};
        }""")
        browser.close()
    return res


@pytest.mark.asyncio
async def test_site_narrow_layout(db, monkeypatch):
    """Баги сайта на узком экране: длинное название в поиске давало прокрутку
    вбок, кнопка «демо в отдельной вкладке» пряталась под телефоном, фамилия в
    заголовке расписания рвалась посреди слова."""
    import bot
    from kapibara.core import ratelimit
    from kapibara.features.schedule import index as schedule_index
    import webapp.routes.schedule as sched

    async def search(q="", type=0, user=None):
        return {"items": [{"type": 1, "id": 1, "title": "УИБО-03-24", "hint": "Группа"},
                          {"type": 2, "id": 2, "title": SITE_FIO, "hint": "Преподаватель"},
                          {"type": 1, "id": 3, "title": "ОченьДлинноеНазваниеБезПробелов" * 2, "hint": "Группа"}]}

    async def target(t, i, user=None):
        return {"type": t, "id": i, "title": SITE_FIO, "today": "2026-10-09", "stale": False, "weeks": []}

    async def ready():
        return False

    monkeypatch.setattr(sched, "api_search", search)
    monkeypatch.setattr(sched, "api_target", target)
    monkeypatch.setattr(schedule_index, "is_ready", ready)
    ratelimit.reset()
    port = _free_port()
    server, task = bot.start_webapp(port)
    try:
        for _ in range(50):
            if server.started:
                break
            await asyncio.sleep(0.1)
        for width in (320, 375, 430, 681, 700, 901):
            res = await asyncio.to_thread(_site_layout, f"http://127.0.0.1:{port}", width)
            assert res["scroll"] <= res["inner"], (width, res)
            assert not res["expandUnderPhone"], width
            if width <= 680:
                assert all(n == 1 for _, n in res["words"]), (width, res["words"])
    finally:
        await bot.stop_webapp(server, task)
        ratelimit.reset()


def test_site_search_before_demo_ready():
    """Два независимых порядка запуска: ввод до site.js и попытка Flutter забрать фокус после load."""
    site = Path(__file__).resolve().parents[1] / "webapp" / "static" / "site"
    html = (site / "index.html").read_text(encoding="utf-8")
    # Управляем моментом подключения настоящего скрипта. В демо достаточно
    # реального механизма запуска и кнопки, которую Flutter пытается сфокусировать.
    script = '<script src="/site/site.js"></script>'
    assert html.count(script) == 1
    demo = ('<!doctype html><html><head><script src="/site/demo-app.js"></script></head>'
            '<body><button id="client">Демо</button></body></html>')
    calls = []

    def fixture(route):
        path = route.request.url.removeprefix("https://site.test")
        if path == "/about":
            return route.fulfill(content_type="text/html; charset=utf-8", body=html.replace(script, ""))
        if path == "/about/demo":
            return route.fulfill(content_type="text/html; charset=utf-8", body=demo)
        if path == "/site/demo-app.js":
            return route.fulfill(path=site / "demo-app.js", content_type="text/javascript")
        if path == "/site/demo.json":
            return route.fulfill(json={"fx": {}})
        if path.startswith("/about/api/search?"):
            calls.append(path)
            return route.fulfill(json={"items": [{"type": 1, "id": 1, "title": "Группа"}]})
        return route.abort()

    with sync_playwright() as pw:
        browser = pw.chromium.launch(executable_path=CHROMIUM)
        try:
            page = browser.new_page(viewport={"width": 375, "height": 800}, offline=True, service_workers="block")
            page.route("**/*", fixture)
            page.goto("https://site.test/about")
            query = page.locator("#schedule-query")
            query.fill("группа")
            page.add_script_tag(path=site / "site.js")
            frame = page.frame_locator("#demo-frame")
            frame.locator("#client").evaluate("button => button.focus()")
            assert query.evaluate("el => el === document.activeElement")
            frame.locator("body").evaluate("() => window.dispatchEvent(new Event('flutter-first-frame'))")
            page.wait_for_selector(".demo-loading.loaded")
            assert query.evaluate("el => el === document.activeElement")
            page.wait_for_selector(".search-results button")
            assert query.input_value() == "группа" and len(calls) == 1
            frame.locator("#client").evaluate("button => button.focus()")
            assert frame.locator("#client").evaluate("el => el === document.activeElement")
            page.goto("https://site.test/about/demo")
            assert not page.locator("html").evaluate("el => el.inert")
        finally:
            browser.close()


# ── Ночь 09.10: зона B ──

def _narrow_phone(url: str, init_data: str):
    """iPhone 320×568 в полном экране Telegram: (ширина страницы с блоком кода
    в чате, низ кнопки «Дальше» в знакомстве)."""
    import json
    stub = (TG_STUB % json.dumps(init_data)).replace('platform: "tdesktop"', 'platform: "ios"') \
        .replace('version: "7.0"', 'version: "8.0", isFullscreen: true, requestFullscreen() {}, '
                 'safeAreaInset: { top: 20, bottom: 0 }, contentSafeAreaInset: { top: 46, bottom: 0 }') \
        .replace("isVersionAtLeast: () => false", "isVersionAtLeast: () => true")
    with sync_playwright() as p:
        browser = p.chromium.launch(executable_path=CHROMIUM)
        page = browser.new_page(viewport={"width": 320, "height": 568})
        page.route("https://telegram.org/**", lambda route: route.abort())
        page.add_init_script(stub)
        page.goto(url)
        page.wait_for_function("document.querySelectorAll('#daychips button').length === 6")
        page.evaluate("document.getElementById('onboard').classList.remove('open'); switchTab('chat');"
                      "appendMsg('assistant', 'код', '', 'Вот:\\n\\n<pre>' + 'x = 1 + '.repeat(60) + '</pre>\\n\\nВсё.')")
        width = page.evaluate("document.documentElement.scrollWidth")
        page.evaluate("showOnboard(0)")
        bottom = page.evaluate("document.querySelector('#onboard .ob-next').getBoundingClientRect().bottom")
        browser.close()
    return width, bottom


@pytest.mark.asyncio
async def test_narrow_phone_chat_code_and_onboarding(db, monkeypatch):
    """Блок кода в ответе ИИ раздвигал страницу вбок; на 320×568 в полном
    экране кнопка «Дальше» знакомства уезжала за нижний край."""
    import bot
    from kapibara.core import config
    from kapibara.features.schedule import parser as schedule_parser
    import webapp.deps as deps

    async def mirea_down(*a, **k):
        raise RuntimeError("МИРЭА не отвечает")

    monkeypatch.setattr(deps, "BOT_TOKEN", BOT_TOKEN)
    monkeypatch.setattr(schedule_parser, "fetch_schedule_raw", mirea_down)
    await db.upsert_user(222, "", "Alice")
    await db.set_user_group(222, config.HOME_GROUP_ID)
    port = _free_port()
    server, task = bot.start_webapp(port)
    try:
        for _ in range(50):
            if server.started:
                break
            await asyncio.sleep(0.1)
        width, bottom = await asyncio.to_thread(_narrow_phone, f"http://127.0.0.1:{port}/", _make_init_data())
        assert width <= 320
        assert bottom <= 568
    finally:
        await bot.stop_webapp(server, task)


# ── Ночь 09.10: WebApp, часть A ──

FULLSCREEN_STUB = TG_STUB.replace('platform: "tdesktop"', 'platform: "ios"').replace('version: "7.0"', 'version: "8.0"').replace(
    "isVersionAtLeast: () => false", "isVersionAtLeast: () => true, isFullscreen: true, requestFullscreen() {}, "
    "safeAreaInset: { top: 0, bottom: 0 }, contentSafeAreaInset: { top: 46, bottom: 0 }").replace(
    "onEvent() {}", "onEvent(n, f) { (window.__ev[n] = window.__ev[n] || []).push(f); }")


def _layout(url: str, init_data: str) -> dict:
    """Геометрия на телефоне в полном экране Telegram и на компьютере → словарь замеров."""
    import json
    res = {}
    with sync_playwright() as p:
        browser = p.chromium.launch(executable_path=CHROMIUM)
        page = browser.new_page(viewport={"width": 320, "height": 568})
        page.route("https://telegram.org/**", lambda route: route.abort())
        page.add_init_script("window.__ev = {};")
        page.add_init_script(FULLSCREEN_STUB % json.dumps(init_data))
        page.goto(url)
        page.wait_for_function("document.querySelectorAll('#daychips button').length === 6")
        page.evaluate("document.getElementById('onboard').classList.remove('open')")
        # Telegram присылает отступ под полоску «Домой» уже после загрузки
        page.evaluate("Telegram.WebApp.safeAreaInset = {top: 59, bottom: 34}; (__ev.safeAreaChanged || []).forEach(f => f())")
        page.wait_for_timeout(200)
        res["nav"] = page.evaluate("[parseFloat(getComputedStyle(document.documentElement).getPropertyValue('--nav-h')),"
                                   " document.querySelector('nav.tabs').offsetHeight]")
        page.evaluate("openDeadlinesSeg('dl')")
        page.wait_for_timeout(400)          # пока вкладка въезжает (transform), fixed считается от неё
        res["fab_gap"] = page.evaluate("document.querySelector('nav.tabs').getBoundingClientRect().top"
                                       " - document.getElementById('fab-add').getBoundingClientRect().bottom")
        page.evaluate("openAddSheet()")
        page.wait_for_timeout(300)
        res["sheet_pad"] = page.evaluate("parseFloat(getComputedStyle(document.querySelector('#add-sheet .sheet')).paddingBottom)")
        res["time_over"] = page.evaluate("document.getElementById('nd-time').getBoundingClientRect().right"
                                         " - document.getElementById('nd-subject').getBoundingClientRect().right")
        page.evaluate("closeAddSheet(); switchTab('search')")
        res["search_hscroll"] = page.evaluate("document.documentElement.scrollWidth - innerWidth")
        page.set_viewport_size({"width": 1280, "height": 800})
        page.evaluate("switchTab('today')")
        res["desktop_main"] = page.evaluate("document.querySelector('main').getBoundingClientRect().width")
        browser.close()
    return res


@pytest.mark.asyncio
async def test_layout_safe_area_narrow_and_wide(db, monkeypatch):
    """Ночь 09.10: «＋» дедлайнов вставал на нижнюю панель (отступ пришёл
    safeAreaChanged после загрузки), кнопка листа — на полоску «Домой», поле
    времени вылезало за лист на 320px, «Поиск» ездил вбок, на компьютере всё
    тянулось на 1280px."""
    import bot
    from kapibara.core import config
    import kapibara.features.weather.forecast
    from kapibara.features.schedule import parser as schedule_parser
    import webapp.deps as deps

    async def mirea_down(*a, **k):
        raise RuntimeError("МИРЭА не отвечает")

    async def no_weather(*a, **k):
        return ""

    monkeypatch.setattr(deps, "BOT_TOKEN", BOT_TOKEN)
    await db.upsert_user(222, "", "Alice")
    await db.set_user_group(222, config.HOME_GROUP_ID)
    monkeypatch.setattr(schedule_parser, "fetch_schedule_raw", mirea_down)
    monkeypatch.setattr(kapibara.features.weather.forecast, "get_weather_for_morning", no_weather)
    port = _free_port()
    server, task = bot.start_webapp(port)
    try:
        for _ in range(50):
            if server.started:
                break
            await asyncio.sleep(0.1)
        r = await asyncio.to_thread(_layout, f"http://127.0.0.1:{port}/", _make_init_data())
        assert r["nav"][0] == r["nav"][1], r
        assert r["fab_gap"] >= 8, r
        assert r["sheet_pad"] >= 18 + 34, r
        assert r["time_over"] <= 0.5, r
        assert r["search_hscroll"] <= 0, r
        assert r["desktop_main"] <= 680, r
    finally:
        await bot.stop_webapp(server, task)


# ── Ревью безопасности 09.10: токен из адреса ──
def _token_in_url(url: str, token: str, pending: bool) -> bool:
    """Открыть /app#token=… (pending — вход начат в этом браузере) → токен сохранён?"""
    import json
    with sync_playwright() as p:
        browser = p.chromium.launch(executable_path=CHROMIUM)
        page = browser.new_page()
        page.route("https://telegram.org/**", lambda route: route.abort())
        page.add_init_script(TG_STUB % json.dumps(""))
        if pending:
            page.add_init_script("if (!sessionStorage.getItem('x')) { sessionStorage.setItem('x', 1);"
                                 " localStorage.setItem('uib_oauth_at', String(Date.now())); }")
        page.goto(f"{url}#token={token}")
        page.wait_for_function("!location.hash.includes('token=')", timeout=5000)
        assert page.evaluate("['uib_oauth_at', 'flutter.uib_oauth_at', 'uib_token'].every(k => !localStorage.getItem(k))")
        saved = page.evaluate("JSON.parse(localStorage.getItem('flutter.uib_token'))")
        assert saved == (token if pending else None)
        browser.close()
    return saved == token


@pytest.mark.asyncio
async def test_foreign_token_link_is_ignored(db, monkeypatch):
    import bot
    import webapp.deps as deps
    monkeypatch.setattr(deps, "BOT_TOKEN", BOT_TOKEN)
    token = await _pwa_user(db, monkeypatch)
    port = _free_port()
    server, task = bot.start_webapp(port)
    try:
        for _ in range(50):
            if server.started:
                break
            await asyncio.sleep(0.1)
        url = f"http://127.0.0.1:{port}/app"
        assert not await asyncio.to_thread(_token_in_url, url, token, False)   # чужая ссылка — мимо
        assert await asyncio.to_thread(_token_in_url, url, token, True)        # свой вход — принят
    finally:
        await bot.stop_webapp(server, task)


# ── Баг (скрины для поста 23): строка пушей в PWA — над шапкой листа и
#    пропадала после любого тумблера (лист перерисовывается целиком) ──
PUSH_STUB = """
const reg = { pushManager: { getSubscription: async () => null } };
Object.defineProperty(navigator, 'serviceWorker', { value: { ready: Promise.resolve(reg), register: async () => reg,
    getRegistration: async () => reg } });
window.PushManager = function () {};
window.Notification = { permission: 'default' };
"""


def _push_row(url: str, token: str) -> None:
    """Строка веб-пушей ровно одна, под заголовком и до общей настройки, даже после перерисовки."""
    import json
    with sync_playwright() as p:
        browser = p.chromium.launch(executable_path=CHROMIUM)
        page = browser.new_page(viewport={"width": 390, "height": 844})
        page.route("https://telegram.org/**", lambda route: route.abort())
        page.add_init_script(TG_STUB % json.dumps(""))
        page.add_init_script(f"localStorage.setItem('uib_token', {json.dumps(token)});"
                             "localStorage.setItem('flutter.uib_toured', 'true');"
                             "localStorage.setItem('flutter.uib_fresh_moved', 'true');")
        page.add_init_script(PUSH_STUB)
        page.goto(url)
        page.wait_for_selector(".td-top", timeout=10000)
        page.evaluate("openNotify()")
        push = page.locator('[role="switch"][data-k="push"]')
        master = page.locator('[role="switch"][data-k="subscribed"]')
        heading = page.locator(".ttl").filter(has_text="Уведомления")
        push.wait_for(timeout=8000)

        def ordered():
            assert push.count() == 1 and push.is_visible()
            title_end = heading.evaluate("e => e.getBoundingClientRect().bottom", timeout=5000)
            top, bottom = push.evaluate("e => [e.getBoundingClientRect().top, e.getBoundingClientRect().bottom]")
            assert title_end <= top < bottom <= master.evaluate("e => e.getBoundingClientRect().top")

        ordered()
        old = master.get_attribute("aria-checked")
        with page.expect_response(lambda r: r.request.method == "POST" and r.url.endswith("/api/v1/notify")) as saved:
            master.click()
        assert saved.value.ok
        assert saved.value.json()["subscribed"] == (old == "false")
        page.wait_for_selector(f'[data-k="subscribed"][aria-checked="{str(old == "false").lower()}"]')
        ordered()
        browser.close()


@pytest.mark.asyncio
async def test_pwa_push_row_under_header(db, monkeypatch):
    import bot
    import webapp.deps as deps
    monkeypatch.setattr(deps, "BOT_TOKEN", BOT_TOKEN)
    token = await _pwa_user(db, monkeypatch)
    port = _free_port()
    server, task = bot.start_webapp(port)
    try:
        for _ in range(50):
            if server.started:
                break
            await asyncio.sleep(0.1)
        await asyncio.to_thread(_push_row, f"http://127.0.0.1:{port}/app", token)
    finally:
        await bot.stop_webapp(server, task)


def _vote_page(url: str) -> dict:
    """Слепой тест ИИ на телефоне: длинное свёрнуто, «Лучший» уходит на сервер
    и держится после перезагрузки без копии в браузере."""
    out = {"errors": []}
    with sync_playwright() as p:
        browser = p.chromium.launch(executable_path=CHROMIUM)
        page = browser.new_page(viewport={"width": 390, "height": 760})
        page.on("pageerror", lambda e: out["errors"].append(str(e)))
        page.goto(url)
        out["more"] = page.locator("button.more").count()
        page.click("[data-i='0'][data-j='1'] button")
        page.wait_for_function("document.getElementById('cnt').textContent.includes('выбрано 1')")
        page.wait_for_timeout(300)
        page.evaluate("localStorage.clear()")
        page.reload()
        page.wait_for_function("document.querySelector(\"[data-i='0'][data-j='1']\").classList.contains('on')")
        page.click("button.more")
        out["open"] = page.locator(".t.cut").count()
        out["wide"] = page.evaluate("document.documentElement.scrollWidth > innerWidth")
        page.click(".bar button")
        out["res"] = page.inner_text("#res")
        browser.close()
    return out


@pytest.mark.asyncio
async def test_ai_vote_page_keeps_picks_on_server(db, monkeypatch):
    from kapibara.features.ai import bench as ai_bench
    import bot
    import webapp.deps as deps
    from webapp.routes import aitest
    monkeypatch.setattr(deps, "BOT_TOKEN", BOT_TOKEN)
    items = [{"kind": "Конспект", "title": "Лекция 1", "subject": "БД", "answers": [
        {"text": ("длинный конспект\n" * 80) if m == "a/x" else "коротко", "model": m, "cost": 0.001, "secs": 2}
        for m in ("a/x", "b/y")]}]
    key = ai_bench.vote_key(items, {"a/x": "Икс", "b/y": "Игрек"})
    await ai_bench.save(ai_bench.page(items, key["names"]), "vote", key)
    port = _free_port()
    server, task = bot.start_webapp(port)
    try:
        for _ in range(50):
            if server.started:
                break
            await asyncio.sleep(0.1)
        q = aitest.link("vote").split("/aitest")[1]
        out = await asyncio.to_thread(_vote_page, f"http://127.0.0.1:{port}/aitest{q}")
    finally:
        await bot.stop_webapp(server, task)
    assert not out["errors"], out["errors"]
    assert out["more"] == 1 and out["open"] == 0 and not out["wide"]        # свёрнут только длинный
    assert "Игрек: побед 1" in out["res"]
    assert await ai_bench.vote_picks() == {"0": 1}
