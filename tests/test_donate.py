"""«Поддержать проект» (Никита 18.10): донат той же кассой на сайте — своя
таблица donations, дней подписки не даёт, на iPhone скрыт, без реквизитов
закрыт, уведомления касс отличают его от подписки, человеку — спасибо,
Никите — строка в чат и в /status."""
import hashlib
from urllib.parse import parse_qs, urlparse

import aiosqlite
import pytest

from kapibara.features.billing import billing, donate, kassa, settlement
from kapibara.core import config
from tests.conftest import STAROSTA_ID
from tests.test_plus import robokassa  # noqa: F401 — фикстура
from tests.test_review_bot import press, send
from tests.test_review_bot import bot, dp  # noqa: F401 — фикстуры
from tests.test_webapp_home import _headers_for, client  # noqa: F401 — фикстура

ME = 601


async def _rows(db, table):
    async with aiosqlite.connect(db.DATABASE_PATH) as conn:
        conn.row_factory = aiosqlite.Row
        return [dict(r) for r in await (await conn.execute(f"SELECT * FROM {table} ORDER BY created_at")).fetchall()]


def _to(bot, uid):  # noqa: F811
    return [m.text for m in bot.session.named("SendMessage") if m.chat_id == uid]


def test_amounts():
    assert donate.donate_amount("300") == 300 and donate.donate_amount(" 1 000 ₽") == 1000
    for bad in ("", "abc", "49", "15001", "-5", None):
        with pytest.raises(billing.PayError):
            donate.donate_amount(bad)
    assert donate.DONATE_AMOUNTS == (100, 300, 500) and donate.DONATE_MIN == 50


@pytest.mark.asyncio
async def test_robokassa_donation_gives_no_days(db, bot, client, monkeypatch, robokassa):  # noqa: F811
    c, _ = client
    monkeypatch.setattr(config, "STAROSTA_ID", STAROSTA_ID)
    await db.upsert_user(ME, "vasya", "Вася")
    url = await donate.create_donation(ME, 300, "https://x/done")
    q = parse_qs(urlparse(url).query)
    assert url.startswith(kassa.ROBOKASSA_URL) and q["OutSum"] == ["300.00"]
    assert q["Description"] == ["Добровольная поддержка проекта «Капибара»"]          # позиция в чеке
    don = await _rows(db, "donations")
    assert [(d["payer_id"], d["amount"], d["status"]) for d in don] == [(ME, 300, "pending")]
    assert await _rows(db, "payments") == []                                          # не подписка
    inv = don[0]["id"]

    def hook(out_sum):
        sig = hashlib.md5(f"{out_sum}:{inv}:p2".encode()).hexdigest()
        return c.post("/api/billing/robokassa", data={"OutSum": out_sum, "InvId": inv, "SignatureValue": sig})

    assert hook("50.00").status_code == 400                                          # сумма меньше
    assert hook("300.00").text == f"OK{inv}"
    st = await billing.status(ME)
    assert not st["active"] and not st["paid_until"]                                  # дней подписки — ноль
    assert (await _rows(db, "donations"))[0]["status"] == "succeeded"
    assert not await settlement.settle(inv, bot)                                         # повтор — без второго спасибо

    inv2 = (parse_qs(urlparse(await donate.create_donation(ME, "500", "https://x")).query))["InvId"][0]
    assert await settlement.settle(inv2, bot)
    thanks = _to(bot, ME)[-1]
    assert "Спасибо за поддержку! 500 ₽" in thanks and "Это не подписка" in thanks
    owner = _to(bot, STAROSTA_ID)[-1]
    assert "Поддержка проекта: 500 ₽ от Вася @vasya" in owner and "Всего: 2 · 800 ₽" in owner
    assert not (await billing.status(ME))["active"]

    from kapibara.ops import health
    assert "Поддержка проекта (/donate): 2 · 800 ₽, за 30 дней — 2 · 800 ₽" in await health.report()


@pytest.mark.asyncio
async def test_yookassa_hook_tells_donation_from_sub(db, client, monkeypatch):  # noqa: F811
    c, _ = client
    await db.upsert_user(ME, "", "u")
    from database.billing import add_donation, add_payment, get_donation
    await add_donation("yk-d1", "yookassa", ME, 300)
    await add_donation("yk-d2", "yookassa", ME, 100)
    await add_payment("yk-s1", "yookassa", ME, "month", 149, 30)
    answers = {"yk-d1": "pending", "yk-d2": "canceled", "yk-s1": "succeeded"}

    async def check(pid):
        return answers[pid]
    monkeypatch.setattr(settlement, "yookassa_check", check)

    def hook(pid):
        return c.post("/api/billing/yookassa", json={"event": "payment.succeeded", "object": {"id": pid}}).json()

    assert hook("yk-d1") == {"ok": True}
    assert (await get_donation("yk-d1"))["status"] == "pending"                       # телу не верим
    answers["yk-d1"] = "succeeded"
    hook("yk-d1")
    assert (await get_donation("yk-d1"))["status"] == "succeeded"
    assert not (await billing.status(ME))["active"]                                   # донат — без дней
    hook("yk-d2")
    assert (await get_donation("yk-d2"))["status"] == "canceled"
    hook("yk-s1")                                                                     # подписка — как была
    assert (await billing.status(ME))["active"]


@pytest.mark.asyncio
async def test_api_donate_hidden_on_iphone_and_closed_without_requisites(db, client, monkeypatch, robokassa):  # noqa: F811
    from kapibara.features.privacy import privacy
    c, _ = client
    h = _headers_for(ME)
    d = c.get("/api/donate", headers=h).json()
    assert not d["hidden"] and d["url"].startswith(billing.site() + "/donate?k=")
    assert d["amounts"] == [100, 300, 500] and d["min"] == 50 and "не подписка" in d["note"]
    assert c.get("/api/plus", headers=h).json()["donate_url"].startswith(billing.site() + "/donate?k=")
    assert c.get("/api/donate", headers={**h, "X-App": "ios"}).json() == {"hidden": True}   # App Store
    assert c.get("/api/plus", headers={**h, "X-App": "ios"}).json() == {"hidden": True}

    monkeypatch.setattr(privacy, "INN", "")                                           # без реквизитов — закрыто
    assert c.get("/api/donate", headers=h).json()["url"] == ""
    assert c.get("/api/plus", headers=h).json()["donate_url"] == ""
    with pytest.raises(billing.PayError):
        await donate.create_donation(ME, 300, "https://x")
    key = billing.make_key(ME)
    assert "совсем скоро" in c.get(f"/donate?k={key}").text
    assert c.post("/donate/pay", data={"k": key, "amount": "300"}, follow_redirects=False).status_code == 400


@pytest.mark.asyncio
async def test_donate_page(db, client, robokassa):  # noqa: F811
    c, _ = client
    await db.upsert_user(ME, "", "u")
    assert c.get("/donate").status_code == 200 and 'name="own"' in c.get("/donate").text   # без входа тоже
    key = billing.make_key(ME)
    page = c.get(f"/donate?k={key}").text
    assert "<h1>Поддержать проект</h1>" in page and "Это не подписка — просто спасибо" in page and "роадмап" in page
    assert all(f"{a}&nbsp;₽" in page for a in (100, 300, 500)) and 'name="own"' in page and "/offer" in page
    r = c.post("/donate/pay", data={"k": key, "amount": "own", "own": "250"}, follow_redirects=False)
    assert r.status_code == 303 and "OutSum=250.00" in r.headers["location"]
    r = c.post("/donate/pay", data={"k": key, "amount": "own", "own": "10"}, follow_redirects=False)
    assert r.status_code == 400 and "от 50" in r.text
    r = c.post("/donate/pay", data={"k": "чужой", "amount": "300"}, follow_redirects=False)
    assert r.status_code == 303 and "c%3D" in r.headers["location"]          # устаревшая ссылка — донат без входа
    assert (await _rows(db, "donations"))[-1]["payer_id"] is None
    assert c.get(f"/donate/done?k={key}").status_code == 200
    assert c.get(f"/donate/state?k={key}").json() == {"paid": False, "amount": 0}
    inv = [d for d in await _rows(db, "donations") if d["payer_id"] == ME][-1]["id"]
    await settlement.settle(inv)
    assert c.get(f"/donate/state?k={key}").json() == {"paid": True, "amount": 250}
    assert c.get("/donate/state?k=битый").status_code == 403
    assert "Поддержка проекта" in c.get("/offer").text                                # раздел в оферте


@pytest.mark.asyncio
async def test_yookassa_donation_metadata_without_person(db, monkeypatch, robokassa):  # noqa: F811
    monkeypatch.setattr(kassa, "YOOKASSA_SHOP_ID", "shop")
    monkeypatch.setattr(kassa, "YOOKASSA_SECRET_KEY", "key")
    sent = {}

    class Resp:
        def raise_for_status(self):
            pass

        def json(self):
            return {"id": "yk-d9", "confirmation": {"confirmation_url": "https://yoomoney.ru/pay"}}

    class Client:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            pass

        async def post(self, url, json, headers):
            sent.update(json)
            return Resp()

    monkeypatch.setattr(kassa, "yk_client", lambda: Client())
    await db.upsert_user(ME, "", "u")
    assert await donate.create_donation(ME, 100, "https://x/done") == "https://yoomoney.ru/pay"
    assert str(ME) not in str(sent) and sent["metadata"] == {"kind": "donation"}
    assert sent["description"] == donate.DONATE_TITLE and sent["amount"]["value"] == "100.00"
    assert [d["id"] for d in await _rows(db, "donations")] == ["yk-d9"] and await _rows(db, "payments") == []


@pytest.mark.asyncio
async def test_bot_donate(db, bot, dp, robokassa):  # noqa: F811
    await db.upsert_user(ME, "", "u")
    await send(dp, bot, "/donate", uid=ME)
    m = bot.session.named("SendMessage")[-1]
    assert "Поддержать проект" in m.text and "не подписка — просто спасибо" in m.text and "/roadmap" in m.text
    assert m.reply_markup.inline_keyboard[0][0].url.startswith(billing.site() + "/donate?k=")
    await send(dp, bot, "/plus", uid=ME)
    kb = bot.session.named("SendMessage")[-1].reply_markup.inline_keyboard
    assert any(b.callback_data == "plus:donate" for row in kb for b in row)
    await press(dp, bot, "plus:donate", uid=ME)
    assert "Поддержать проект" in bot.session.texts()[-1]
    await send(dp, bot, "/start donate", uid=ME)
    assert "Поддержать проект" in bot.session.texts()[-1]
    await send(dp, bot, "/help", uid=ME)
    assert "/donate" in bot.session.texts()[-1]


@pytest.mark.asyncio
async def test_bot_donate_closed_without_requisites(db, bot, dp, monkeypatch, robokassa):  # noqa: F811
    from kapibara.features.privacy import privacy
    monkeypatch.setattr(privacy, "INN", "")
    await send(dp, bot, "/donate", uid=ME)
    m = bot.session.named("SendMessage")[-1]
    assert "совсем скоро" in m.text and m.reply_markup is None


@pytest.mark.asyncio
async def test_erase_keeps_donations_without_person(db):
    from kapibara.features.privacy import privacy
    from database.billing import add_donation
    await db.upsert_user(ME, "", "u")
    await add_donation("d-1", "robokassa", ME, 300)
    await privacy.erase(ME)
    rows = await _rows(db, "donations")
    assert [(r["payer_id"], r["amount"]) for r in rows] == [(None, 300)]               # налоговый учёт — без человека


@pytest.mark.asyncio
async def test_roadmap_for_supporters(db, bot, dp, client, robokassa):  # noqa: F811
    """Роадмап (Никита 18.10) — тем, кто поддержал проект любой суммой, как спасибо;
    до доната — замок и ссылка на донат; на iPhone — нет вовсе (как и доната)."""
    from kapibara.features.content import roadmap
    c, _ = client
    h = _headers_for(ME)
    await db.upsert_user(ME, "", "u")
    d = c.get("/api/roadmap", headers=h).json()
    assert d["locked"] and d["donate_url"].startswith(billing.site() + "/donate?k=") and "items" not in d
    assert c.get("/api/roadmap", headers={**h, "X-App": "ios"}).json() == {"hidden": True}
    await send(dp, bot, "/roadmap", uid=ME)
    m = bot.session.named("SendMessage")[-1]
    assert "открывается тем, кто поддержал" in m.text and m.reply_markup.inline_keyboard[0][0].url

    inv = parse_qs(urlparse(await donate.create_donation(ME, 50, "https://x")).query)["InvId"][0]
    assert not (await roadmap.can_see(ME))                                            # ещё не оплачен
    assert await settlement.settle(inv, bot)
    thanks = [m for m in bot.session.named("SendMessage") if m.chat_id == ME][-1]
    assert "/roadmap" in thanks.text
    link = urlparse(thanks.reply_markup.inline_keyboard[0][0].url)
    page = c.get(f"{link.path}?{link.query}")
    assert page.status_code == 200 and f"Роадмап №{roadmap.load()['edition']}" in page.text
    d = c.get("/api/roadmap", headers=h).json()
    assert not d["locked"] and d["items"] and set(d["statuses"]) == {"now", "next", "idea", "done", "failed"}
    assert d["page_url"].startswith(billing.site() + "/roadmap?k=")                  # красивая страница
    order = [i["status"] for i in d["items"]]
    assert order == sorted(order, key=list(roadmap.STATUSES).index)                    # сейчас → дальше → вышло
    await send(dp, bot, "/roadmap", uid=ME)
    assert "Роадмап Капибары" in bot.session.texts()[-1] and "Делаю сейчас" in bot.session.texts()[-1]
    m = bot.session.named("SendMessage")[-1]
    assert "/roadmap?k=" in m.reply_markup.inline_keyboard[0][0].url                  # кнопка на страницу
    assert roadmap.bot_link() in c.get("/roadmap").text
    await send(dp, bot, "/start roadmap", uid=ME)
    m = bot.session.named("SendMessage")[-1]
    assert m.text == roadmap.text() and "/roadmap?k=" in m.reply_markup.inline_keyboard[0][0].url
    assert await roadmap.can_see(STAROSTA_ID)                                         # Никите — всегда


@pytest.mark.asyncio
async def test_group_roadmap_links_to_the_bot_without_a_personal_key(db, bot, dp):  # noqa: F811
    from aiogram.types import Chat, Message, Update, User
    from database.billing import add_donation, mark_donation_paid
    from kapibara.features.content import roadmap

    await db.upsert_user(ME, "", "u")
    await add_donation("roadmap-group", "robokassa", ME, 50)
    assert await mark_donation_paid("roadmap-group")
    message = Message(message_id=7, date=0, chat=Chat(id=-1007, type="supergroup"),
                      from_user=User(id=ME, is_bot=False, first_name="X"), text="/roadmap")
    await dp.feed_update(bot, Update(update_id=7, message=message))
    answer = bot.session.named("SendMessage")[-1]
    assert answer.chat_id == -1007
    assert answer.reply_markup.inline_keyboard[0][0].url == roadmap.bot_link()


def test_roadmap_file_is_valid():
    from kapibara.features.content import roadmap
    data = roadmap.load()
    assert data["updated"] and data["edition"] >= 1 and all(i["title"] and i["about"] for i in data["items"])
    assert all(i.get("from", 0) < data["edition"] for i in data["items"])         # итоги — только прошлых номеров
    assert len(roadmap.text()) < 4096


@pytest.mark.asyncio
async def test_roadmap_page(db, client, monkeypatch, robokassa):  # noqa: F811
    """Страница роадмапа (Никита 20.10): по личной ссылке, только поддержавшим;
    итоги прошлого номера — «Сделано N из M», не вышло — со ссылкой на пост."""
    from kapibara.features.content import channel_posts
    from kapibara.features.content import roadmap
    from webapp.routes import roadmap_page
    c, _ = client
    await db.upsert_user(ME, "", "u")
    assert c.get("/roadmap").status_code == 403 and c.get("/roadmap?k=битый").status_code == 403
    page = c.get(roadmap.page_link(ME).split(billing.site())[1]).text
    assert "Поддержать проект" in page and "Сделано" not in page                     # ещё не поддержал
    inv = parse_qs(urlparse(await donate.create_donation(ME, 50, "https://x")).query)["InvId"][0]
    await settlement.settle(inv, None)
    page = c.get(roadmap.page_link(ME).split(billing.site())[1]).text
    assert "Роадмап №" in page and "Спасибо за поддержку" in page and "/site/roadmap.css" in page

    async def fake_published():
        return {"18-semantic": {"ids": [42]}}
    monkeypatch.setattr(channel_posts, "published", fake_published)
    monkeypatch.setattr(channel_posts, "target", lambda slug: "@uiboshki_dev")
    data = {"edition": 3, "updated": "2026-11-01", "items": [
        {"status": "done", "from": 2, "title": "А", "about": "а", "post": "18-semantic"},
        {"status": "failed", "from": 2, "title": "Б<script>", "about": "б", "post": "https://t.me/uiboshki_dev/7"},
        {"status": "now", "from": 2, "title": "В", "about": "в", "progress": 40},
        {"status": "done", "title": "старое", "about": "без номера — не в итогах"},
        {"status": "done", "bonus": True, "title": "Сверх плана", "about": "д", "post": "https://apps.apple.com/app/id1", "label": "Открыть в App Store"},
        {"status": "next", "title": "Г", "about": "г"}]}
    assert roadmap.score(data) == (1, 3)
    html = roadmap_page.render(await roadmap.with_links(data))
    assert "Сделано 1 из 3" in html and "33%" in html and "1 ноября 2026" in html
    assert "https://t.me/uiboshki_dev/42" in html and "Почему не вышло" in html and "width:40%" in html
    assert "<script>" not in html and "старое" not in html and "Дальше" in html
    assert "Сверх плана" in html and "Открыть в App Store →" in html                 # вышло вне плана, своя подпись


def test_robokassa_returns_to_own_page(robokassa):  # noqa: F811
    """Success URL в кабинете Robokassa один (/plus/done), поэтому донат
    возвращает на «спасибо» сам — SuccessUrl2, отказ — FailUrl2; оба в подписи."""
    url = kassa.robokassa_url(7, 300, "x", "https://x/donate/done?k=K")
    q = {k: v[0] for k, v in parse_qs(urlparse(url).query).items()}
    assert q["SuccessUrl2"] == "https://x/donate/done?k=K" and q["SuccessUrl2Method"] == "GET"
    assert q["FailUrl2"] == "https://x/donate?k=K" and q["FailUrl2Method"] == "GET"
    want = hashlib.md5(b"shop:300.00:7:https://x/donate/done?k=K:GET:https://x/donate?k=K:GET:p1")
    assert q["SignatureValue"] == want.hexdigest()
    plain = {k: v[0] for k, v in parse_qs(urlparse(kassa.robokassa_url(7, 300, "x")).query).items()}
    assert "SuccessUrl2" not in plain and plain["SignatureValue"] == hashlib.md5(b"shop:300.00:7:p1").hexdigest()


@pytest.mark.asyncio
async def test_robokassa_test_mode_only_for_nikita(db, bot, client, monkeypatch, robokassa):  # noqa: F811
    """21.10: тестовый режим Robokassa (ROBOKASSA_TEST=1) реально давал «Капибару+» —
    любой мог набрать её бесплатно. Теперь касса в тесте открыта только Никите,
    а тестовое уведомление за чужой платёж сервер не засчитывает."""
    c, _ = client
    monkeypatch.setattr(config, "STAROSTA_ID", STAROSTA_ID)
    monkeypatch.setattr(kassa, "ROBOKASSA_TEST", True)
    await db.upsert_user(ME, "", "u")
    assert billing.provider(uid=ME) == "" and billing.provider(uid=STAROSTA_ID) == "robokassa"
    assert not (await billing.status(ME))["provider"]
    with pytest.raises(billing.PayError):
        await billing.create(ME, "month", "https://x")
    with pytest.raises(billing.PayError):
        await donate.create_donation(ME, 100, "https://x")
    assert "оплата ещё подключается" in c.get(f"/donate?k={billing.make_key(ME)}").text
    assert (await billing.create(STAROSTA_ID, "month", "https://x")).startswith(kassa.ROBOKASSA_URL)

    # платёж, созданный до теста (или подделанный), тестовым уведомлением не засчитывается
    monkeypatch.setattr(kassa, "ROBOKASSA_TEST", False)
    inv = parse_qs(urlparse(await billing.create(ME, "month", "https://x")).query)["InvId"][0]
    out_sum = (await billing.find_payment(inv))["amount"]
    out_sum = f"{out_sum}.00"
    sig = hashlib.md5(f"{out_sum}:{inv}:p2".encode()).hexdigest()
    r = c.post("/api/billing/robokassa", data={"OutSum": out_sum, "InvId": inv, "SignatureValue": sig, "IsTest": "1"})
    assert r.status_code == 400 and not (await billing.status(ME))["active"]
    r = c.post("/api/billing/robokassa", data={"OutSum": out_sum, "InvId": inv, "SignatureValue": sig})
    assert r.text == f"OK{inv}" and (await billing.status(ME))["active"]          # боевой — как раньше


@pytest.mark.asyncio
async def test_yookassa_test_shop_only_for_nikita(db, bot, client, monkeypatch, robokassa):  # noqa: F811
    """31.10: тестовый магазин ЮKassa (ключ test_…) — как тест Robokassa: касса
    открыта только Никите, а тестовую оплату чужого платежа сервер не засчитывает."""
    from database.billing import add_payment
    c, _ = client
    monkeypatch.setattr(config, "STAROSTA_ID", STAROSTA_ID)
    monkeypatch.setattr(kassa, "YOOKASSA_SHOP_ID", "shop")
    monkeypatch.setattr(kassa, "YOOKASSA_SECRET_KEY", "test_abc")
    await db.upsert_user(ME, "", "u")
    assert kassa.test_mode()
    assert billing.provider(uid=ME) == "" and billing.provider(uid=STAROSTA_ID) == "yookassa"
    with pytest.raises(billing.PayError):
        await billing.create(ME, "month", "https://x")

    await add_payment("yk-t1", "yookassa", ME, "month", 149, 30)        # создан до теста или подделан
    await add_payment("yk-t2", "yookassa", STAROSTA_ID, "month", 149, 30)

    class Resp:
        def __init__(self, pid):
            self.pid = pid

        def raise_for_status(self):
            pass

        def json(self):
            return {"id": self.pid, "status": "succeeded", "test": True,
                    "amount": {"value": "149.00", "currency": "RUB"}}

    class Client:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            pass

        async def get(self, url):
            return Resp(url.rsplit("/", 1)[1])
    monkeypatch.setattr(kassa, "yk_client", Client)

    def hook(pid):
        return c.post("/api/billing/yookassa", json={"event": "payment.succeeded", "object": {"id": pid}})
    assert hook("yk-t1").status_code == 200 and not (await billing.status(ME))["active"]
    assert hook("yk-t2").status_code == 200 and (await billing.status(STAROSTA_ID))["active"]

    monkeypatch.setattr(kassa, "YOOKASSA_SECRET_KEY", "live_abc")      # боевой магазин — как раньше
    assert not kassa.test_mode() and billing.provider(uid=ME) == "yookassa"


def _run_done_script(html: str, answer: dict) -> dict:
    """Скрипт страницы «после оплаты» в node: заглушки document и fetch,
    касса сразу отвечает answer. → что стало с «s» и подсказкой «h»."""
    import json
    import re
    import shutil
    import subprocess
    node = shutil.which("node")
    if not node:
        pytest.skip("нет node")
    script = re.search(r"<script>(.*?)</script>", html, re.S).group(1)
    harness = """
var els={s:{textContent:"",innerHTML:""},h:{removed:false,remove:function(){this.removed=true}},
         cl:HAS_ROADMAP?{hidden:true}:null};
var document={getElementById:function(i){return els[i]}};
function fetch(){return Promise.resolve({json:function(){return ANSWER}})}
function setTimeout(){}
SCRIPT
setImmediate(function(){setImmediate(function(){console.log(JSON.stringify(
  {s:els.s.innerHTML||els.s.textContent,h:els.h.removed,roadmap:!!els.cl&&!els.cl.hidden}))})});
""".replace("HAS_ROADMAP", json.dumps('id="cl" hidden' in html)).replace("ANSWER", json.dumps(answer)).replace("SCRIPT", script)
    out = subprocess.run([node, "-e", harness], capture_output=True, text=True, timeout=20, check=True).stdout
    return json.loads(out)


def test_done_pages_hide_hint_after_payment(client):  # noqa: F811
    """Никита 05.11: после «50 ₽ дошли до Капибары» ниже висело «Можно закрыть
    страницу: когда оплата пройдёт, бот напишет». Прошла — подсказку убираем."""
    c, _ = client
    page = c.get("/donate/done?k=K").text
    assert 'href="/roadmap?k=K"' in page
    assert _run_done_script(page, {"paid": True, "amount": 50}) == {
        "s": "Спасибо за поддержку! <b>50&nbsp;₽</b> дошли до Капибары.", "h": True, "roadmap": True}
    pending = _run_done_script(page, {"paid": False, "amount": 0})
    assert not pending["h"] and not pending["roadmap"]
    page = c.get("/plus/done?k=K").text
    got = _run_done_script(page, {"active": True, "until_text": "5 декабря 2026"})
    assert "5 декабря 2026" in got["s"] and got["h"] is True


@pytest.mark.asyncio
async def test_anonymous_donation_and_claim(db, bot, dp, client, monkeypatch, robokassa):  # noqa: F811
    """Отзыв папы Никиты (09.11): на iPhone доната нет, на сайте просило войти.
    Теперь /donate без входа: платёж ничей, после оплаты — кнопка в бота,
    которая привязывает донат и открывает роадмап."""
    c, _ = client
    monkeypatch.setattr(config, "STAROSTA_ID", STAROSTA_ID)
    page = c.get("/donate").text
    assert "Входить никуда не нужно" in page and "адрес недействителен" in page
    assert 'name="k" value=""' in page
    assert "Личная ссылка устарела" in c.get("/donate?k=битый").text
    r = c.post("/donate/pay", data={"k": "", "amount": "300"}, follow_redirects=False)
    assert r.status_code == 303 and "OutSum=300.00" in r.headers["location"]
    don = (await _rows(db, "donations"))[-1]
    assert don["payer_id"] is None and len(don["claim"]) >= 20
    claim = don["claim"]
    assert "c%3D" + claim in r.headers["location"] or "c=" + claim in r.headers["location"]
    done = c.get(f"/donate/done?c={claim}").text
    assert f"start=dn_{claim}" in done and "Открыть роадмап в Telegram" in done
    assert c.get(f"/donate/state?c={claim}").json() == {"paid": False, "amount": 0, "claimed": False}
    assert c.get("/donate/state?c=nope").status_code == 404
    await settlement.settle(don["id"], bot)
    assert "без аккаунта" in _to(bot, STAROSTA_ID)[-1]
    assert c.get(f"/donate/state?c={claim}").json() == {"paid": True, "amount": 300, "claimed": False}
    assert _run_done_script(done, {"paid": True, "amount": 300, "claimed": False})["roadmap"]

    from kapibara.features.content import roadmap
    await db.upsert_user(ME, "", "u")
    assert not await roadmap.can_see(ME)
    await send(dp, bot, f"/start dn_{claim}", uid=ME)
    m = bot.session.named("SendMessage")[-1]
    assert "Спасибо за поддержку! 300 ₽" in m.text and "/roadmap?k=" in m.reply_markup.inline_keyboard[0][0].url
    assert await roadmap.can_see(ME)
    assert c.get(f"/donate/state?c={claim}").json()["claimed"] is True
    await send(dp, bot, f"/start dn_{claim}", uid=ME + 1)                            # чужой — не перехватит
    assert "Не нашёл" in bot.session.texts()[-1]
    assert (await _rows(db, "donations"))[-1]["payer_id"] == ME


@pytest.mark.asyncio
async def test_anonymous_donation_closed_in_test_mode(db, client, monkeypatch, robokassa):  # noqa: F811
    c, _ = client
    monkeypatch.setattr(kassa, "ROBOKASSA_TEST", True)
    assert "совсем скоро" in c.get("/donate").text
    assert c.post("/donate/pay", data={"k": "", "amount": "300"}, follow_redirects=False).status_code == 400
