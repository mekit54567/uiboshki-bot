"""«Капибара+» в боте: /plus — статус, кнопка «Оплатить на сайте» и счёт в
звёздах Telegram (Stars: цифровое внутри Telegram — только они; дороже
рублей, stars.stars_price), /invite —
готовое сообщение для друга с личной ссылкой, /donate — «Поддержать
проект» (донат на сайте, не подписка), /grant — ручные выдачи
Никиты (plus_grant.py). В инлайне «@бот share» —
то же сообщение в любой чат (handlers/inline.py)."""

from aiogram import F, Router
from aiogram.filters import Command
from aiogram.types import (CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, LabeledPrice, Message,
                           PreCheckoutQuery)
from aiogram.exceptions import TelegramAPIError
from kapibara.core.errors import NETWORK
from kapibara.bot.tg import data_of, msg, sender

router = Router()


async def plus_text(uid: int) -> tuple[str, InlineKeyboardMarkup]:
    from kapibara.features.billing import billing, stars
    from kapibara.core import config
    from kapibara.features.billing import referrals
    st = await billing.status(uid)
    inv = await referrals.summary(uid)
    if st["unlimited"]:
        head = ("✨ <b>У тебя безлимит</b> «Капибары+» "
                + (f"до {billing.fmt_day(st['unlimited_until'])}" if st["unlimited_until"] else "навсегда")
                + ": ИИ без дневных лимитов. Платить ничего не нужно.")
    elif st["paid_until"]:
        head = f"✨ <b>Капибара+</b> до {billing.fmt_day(st['until'])}."
    elif st["gift"]:
        head = (f"✨ <b>Капибара+</b> — подарок твоей группе до {billing.fmt_day(st['gift'])}. "
                "Платить ничего не нужно.")
    else:
        head = "✨ <b>Капибара+</b> — подписка на Капибару. Сейчас её нет."
    if st["founder"]:
        head += "\nУ тебя метка Early Supporter: цена первых пользователей остаётся за тобой навсегда."
    prices = " · ".join(f"{p['title'].lower()} {p['price']} ₽" for p in st["prices"])
    price_line = (f"Цены первых пользователей: {prices}. Кто оплатит по ним, так и платит всегда."
                  if st["prices"][0]["founder"] else f"Цены: {prices}.")
    lines = [head, ""]
    if not st["unlimited"]:      # безлимиту цены и оплата ни к чему (робот 18.10)
        lines += [f"Что даёт: ИИ — до {config.AI_SUB_DAILY} вопросов в день для любой группы, "
                  "иконки и наряды капибары «по подписке», значок «друг Капибары».",
                  price_line + " Без автосписаний, июль и август не считаются.",
                  "Оплата — на сайте uiboshki.ru по кнопке ниже (или «Ещё → Капибара+» в приложении: "
                  "здесь, на Android и на uiboshki.ru/app). Подписка работает везде, и на iPhone.", ""]
    lines += [f"🎁 Позови друга — /invite. {referrals.invite_line(inv)} Пришло по твоей ссылке: {inv['came']}.",
              "🏅 Закрыл ранг ачивок в приложении — тоже дни подписки (Ещё → Ачивки)."]
    rows = []
    stars_ok = stars.stars_on() and not st["unlimited"]
    if st["provider"] and not st["unlimited"]:
        rows.append([InlineKeyboardButton(text="💳 Оплатить на сайте", url=billing.pay_link(uid))])
    elif not st["unlimited"] and not stars_ok:
        lines.append("\nОплата скоро заработает.")
    if stars_ok:
        lines.append("\n⭐ Или звёздами Telegram прямо здесь — они дороже рублей: в цену входит комиссия Telegram.")
        rows.append([InlineKeyboardButton(text=f"⭐ {p['title']} · {stars.stars_price(p['price'])} ⭐",
                                          callback_data=f"plus:stars:{p['plan']}") for p in st["prices"]])
    rows.append([InlineKeyboardButton(text="🎁 Позвать друга", callback_data="plus:invite")])
    rows.append([InlineKeyboardButton(text="💛 Поддержать проект", callback_data="plus:donate")])
    if config.is_starosta(uid):
        lines.append("\n" + await admin_text())
    return "\n".join(lines), InlineKeyboardMarkup(inline_keyboard=rows)


async def admin_text() -> str:
    from kapibara.features.billing import billing
    gift = await billing.gift_until()
    stage = ("цена первых (месяц 149 ₽) — <code>/plus stage full</code> переключит новых на полную"
             if await billing.early() else
             "новым — полная цена; <code>/plus stage early</code> вернёт цену первых")
    gift_line = (f"подарок своей группе до {billing.fmt_day(gift)} — <code>/plus gift 15.01.2027</code> "
                 f"или <code>/plus gift off</code>" if gift else
                 "подарка своей группе нет — <code>/plus gift 31.12.2026</code>")
    return (f"<b>Для старосты:</b>\n• {stage}\n• {gift_line}\n"
            "• <code>/grant @ник 3m</code> — продлить вручную, <code>/grant @ник unlimited</code> — безлимит, "
            "<code>/grant</code> — подробнее")


async def admin_cmd(uid: int, args: list[str]) -> str | None:
    """/plus stage full|early, /plus gift ДД.ММ.ГГГГ|off — только староста.
    None — это не команда старосты."""
    from kapibara.core import config
    from datetime import datetime

    from database import set_setting
    if not args or args[0] not in ("stage", "gift") or not config.is_starosta(uid):
        return None
    val = args[1].lower() if len(args) > 1 else ""
    if args[0] == "stage":
        if val not in ("full", "early"):
            return "Так: <code>/plus stage full</code> или <code>/plus stage early</code>."
        await set_setting("plus:stage", val)
    else:
        if val != "off":
            try:
                val = datetime.strptime(val, "%d.%m.%Y").date().isoformat()
            except ValueError:
                return "Так: <code>/plus gift 31.12.2026</code> или <code>/plus gift off</code>."
        await set_setting("plus:gift", val)
    return "Готово.\n" + await admin_text()


@router.message(Command("plus"))
async def cmd_plus(message: Message):
    args = (message.text or "").split()[1:]
    done = await admin_cmd(sender(message).id, args)
    if done is not None:
        await message.answer(done, parse_mode="HTML")
        return
    text, kb = await plus_text(sender(message).id)
    await message.answer(text, parse_mode="HTML", reply_markup=kb, disable_web_page_preview=True)


# ── «Поддержать проект»: донат на сайте, не подписка ───────────────────────

def donate_text(uid: int) -> tuple[str, InlineKeyboardMarkup | None]:
    from kapibara.features.billing import billing, donate
    amounts = " · ".join(f"{a} ₽" for a in donate.DONATE_AMOUNTS)
    lines = ["💛 <b>Поддержать проект</b>", "",
             "Если Капибара помогает тебе учиться — можно сказать спасибо рублём: деньги идут на сервер, "
             "ИИ и время на новые функции.", "",
             "<b>Это не подписка — просто спасибо.</b> Всё бесплатное остаётся бесплатным, "
             "«Капибара+» — отдельно (/plus). А в ответ откроется роадмап — что я делаю сейчас "
             "и что дальше (/roadmap).", ""]
    if not billing.provider(uid=uid):
        lines.append("Поддержать можно будет совсем скоро — оплата ещё подключается.")
        return "\n".join(lines), None
    lines.append(f"Сумма — на выбор: {amounts} или своя (от {donate.DONATE_MIN} ₽). Разово, без автосписаний; "
                 "оплата — на сайте uiboshki.ru по кнопке ниже, ссылка твоя и живёт сутки.")
    kb = InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text="💛 Поддержать на сайте", url=billing.donate_link(uid))]])
    return "\n".join(lines), kb


async def send_donate(message: Message, uid: int):
    text, kb = donate_text(uid)
    await message.answer(text, parse_mode="HTML", reply_markup=kb, disable_web_page_preview=True)


async def claim_donation(message: Message, uid: int, claim: str):
    """/start dn_<код> со страницы «спасибо» после доната без входа (/donate без
    личной ссылки): донат становится твоим — спасибо и роадмап."""
    from database import billing as store
    from kapibara.features.billing import donate
    from kapibara.features.content import roadmap
    if message.chat.type != "private":          # uid = чат: только в личке с ботом
        return
    don = await store.donation_by_claim(claim)
    if don and don["payer_id"] is None:
        don = await store.claim_donation(claim, uid)
    if not don or don["payer_id"] != uid:
        await message.answer("Не нашёл этот платёж — возможно, его уже привязали к другому аккаунту. "
                             "Если это ошибка — напиши @Partykq.")
        return
    if don["status"] != "succeeded":
        await message.answer("💛 Платёж привязан к тебе. Как только касса подтвердит оплату, я напишу "
                             "и открою роадмап.")
        return
    kb = roadmap.open_keyboard(roadmap.page_link(uid))
    await message.answer(donate.donate_thanks(don["amount"]), reply_markup=kb, disable_web_page_preview=True)


@router.message(Command("donate"))
async def cmd_donate(message: Message):
    await send_donate(message, sender(message).id)


@router.message(Command("roadmap"))
async def cmd_roadmap(message: Message):
    """Роадмап — тем, кто поддержал проект (roadmap.py), остальным — как его открыть."""
    from kapibara.features.content import roadmap
    if message.chat.type != "private":
        await message.answer("Роадмап открывается в личке с ботом.",
                             reply_markup=roadmap.open_keyboard(roadmap.bot_link()))
        return
    uid = sender(message).id
    if await roadmap.can_see(uid):
        link_kb = roadmap.open_keyboard(roadmap.page_link(uid))
        await message.answer(roadmap.text(), parse_mode="HTML", reply_markup=link_kb, disable_web_page_preview=True)
        return
    text, kb = donate_text(uid)
    await message.answer("🗺 Роадмап — что я делаю сейчас и что дальше — открывается тем, кто поддержал "
                         "проект любой суммой. Это спасибо, а не покупка.\n\n" + text,
                         parse_mode="HTML", reply_markup=kb, disable_web_page_preview=True)


@router.callback_query(F.data == "plus:donate")
async def donate_button(callback: CallbackQuery):
    await callback.answer()
    await send_donate(msg(callback), callback.from_user.id)


@router.message(Command("grant"))
async def cmd_grant(message: Message):
    """/grant — ручные выдачи «Капибары+» и безлимита (plus_grant.py). Только
    Никита (config.is_starosta), старостам групп и замам — нет."""
    from kapibara.core import config
    from kapibara.features.billing import grants as plus_grant
    if not config.is_starosta(sender(message).id):
        await message.answer("Эта команда только для владельца бота.")
        return
    parts = (message.text or "").split(None, 1)          # приписка — с переносами строк, как написана
    raw = parts[1] if len(parts) > 1 else ""
    await message.answer(await plus_grant.command(message.bot, sender(message).id, raw), parse_mode="HTML")


# ── Рассылка о запуске «Капибары+» (только по кнопке старосты) ─────────────

async def launch_text(uid: int) -> str:
    """Сообщение всем при запуске: своей группе — про подарок, остальным —
    что бесплатное остаётся бесплатным. Где платить — сайт; на iPhone внутри
    приложения об оплате ни слова (App Store 3.1.1), поэтому говорим здесь."""
    from kapibara.features.billing import billing
    from kapibara.features.billing import referrals
    st = await billing.status(uid)
    inv = await referrals.summary(uid)
    m = next(p for p in st["prices"] if p["plan"] == "month")
    lines = ["✨ <b>Появилась «Капибара+»</b> — подписка на Капибару.", ""]
    if st["gift"]:
        lines += [f"Твоей группе — в подарок до {billing.fmt_day(st['gift'])}: всё уже включено, "
                  "платить ничего не нужно.", ""]
    else:
        lines += ["Расписание, дедлайны, баллы СДО, файлы и напоминания остаются бесплатными.", ""]
    from kapibara.core import config
    lines += [f"Что даёт: ИИ — до {config.AI_SUB_DAILY} вопросов в день для любой группы, иконки и наряды "
              "капибары «по подписке», значок «друг Капибары».",
              (f"Цена первых пользователей — {m['price']} ₽ в месяц, и кто оплатит по ней, так и платит "
               "всегда." if m["founder"] else f"Месяц — {m['price']} ₽."),
              "Оплата — на сайте uiboshki.ru: /plus здесь или «Ещё → Капибара+» в приложении. "
              "Подписка работает везде, и на iPhone." if st["provider"] else
              "Оплата заработает совсем скоро — на сайте uiboshki.ru, напишу.", "",
              f"🎁 Позови друга — /invite. {referrals.invite_line(inv)}"]
    return "\n".join(lines)


def _launch_kb() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text="✨ Подробнее", callback_data="plus:show"),
        InlineKeyboardButton(text="🎁 Позвать друга", callback_data="plus:invite")]])


@router.message(Command("plusnews"))
async def cmd_plusnews(message: Message):
    """Староста: показать рассылку о запуске (как её увидит он сам) и кнопку «Разослать»."""
    from kapibara.core import config
    from database import get_setting
    if not config.is_starosta(sender(message).id):
        return
    done = await get_setting("plus:announced")
    await message.answer(await launch_text(sender(message).id), parse_mode="HTML", reply_markup=_launch_kb())
    await message.answer(
        "👆 Так увидят все: своей группе — с подарком, остальным — без. "
        + (f"Уже рассылал {done}. " if done else "") + "Разослать?",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[[
            InlineKeyboardButton(text="📢 Разослать всем", callback_data="plus:news:go")]]))


@router.callback_query(F.data == "plus:news:go")
async def plusnews_go(callback: CallbackQuery):
    from kapibara.core import config
    from kapibara.features.notifications import delivery
    from kapibara.jobs import scheduler
    from database import get_all_subscribed_users, set_setting
    from datetime import datetime

    from kapibara.core.utils import TZ
    if not config.is_starosta(callback.from_user.id):
        await callback.answer()
        return
    await callback.answer("Рассылаю…")
    await msg(callback).edit_reply_markup(reply_markup=None)
    await set_setting("plus:announced", datetime.now(TZ).strftime("%d.%m %H:%M"))
    sent = failed = 0
    for uid in await get_all_subscribed_users():
        try:
            await delivery.deliver(callback.bot, uid, await launch_text(uid), kind="plus", tab="more",
                                   reply_markup=_launch_kb())
            sent += 1
        except (TelegramAPIError, *NETWORK):   # бот заблокирован, пуш не ушёл — считаем и дальше
            failed += 1
        await scheduler.pace()
    await msg(callback).answer(f"✅ Разослал: {sent}, не дошло: {failed}.")


@router.callback_query(F.data == "plus:show")
async def plus_show(callback: CallbackQuery):
    await callback.answer()
    text, kb = await plus_text(callback.from_user.id)
    await msg(callback).answer(text, parse_mode="HTML", reply_markup=kb, disable_web_page_preview=True)


async def share_kb(uid: int) -> InlineKeyboardMarkup:
    from kapibara.features.billing import referrals
    return InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text=referrals.share_button(), url=await referrals.link(uid))]])


async def send_invite(message: Message, uid: int):
    """Готовое сообщение — переслать другу; и кнопка выбрать чат (инлайн)."""
    from kapibara.features.billing import referrals
    kb = await share_kb(uid)
    try:
        await message.answer_photo(referrals.share_image(), caption=referrals.share_text(), reply_markup=kb)
    except (TelegramAPIError, OSError):  # картинка не ушла (или не собралась) — текстом
        await message.answer(referrals.share_text(), reply_markup=kb)
    inv = {"ref_max": referrals.REF_MAX, "ref_counted": await referrals.counted(uid)}
    await message.answer(
        "👆 Перешли это сообщение другу или нажми кнопку ниже и выбери чат. Ссылка твоя. "
        + referrals.invite_line(inv),
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[[
            InlineKeyboardButton(text="📤 Отправить в чат", switch_inline_query="share")]]))


@router.message(Command("invite"))
async def cmd_invite(message: Message):
    await send_invite(message, sender(message).id)


@router.callback_query(F.data == "plus:invite")
async def invite_button(callback: CallbackQuery):
    await callback.answer()
    await send_invite(msg(callback), callback.from_user.id)


# ── Оплата звёздами (Stars) ──────────────────────────────────────────────────

@router.callback_query(F.data.startswith("plus:stars:"))
async def cb_stars(cb: CallbackQuery):
    from kapibara.features.billing import billing, stars
    try:
        inv = await stars.stars_invoice(cb.from_user.id, data_of(cb).split(":", 2)[2])
    except billing.PayError as e:
        await cb.answer(str(e), show_alert=True)
        return
    await msg(cb).answer_invoice(title=inv["title"], description=inv["description"], payload=inv["payload"],
                                    currency="XTR", prices=[LabeledPrice(label=inv["title"], amount=inv["stars"])])
    await cb.answer()


@router.pre_checkout_query()
async def stars_pre_checkout(q: PreCheckoutQuery):
    from kapibara.features.billing import stars
    err = await stars.stars_check(q.invoice_payload, q.from_user.id, q.total_amount, q.currency)
    await q.answer(ok=not err, error_message=err or None)


@router.message(F.successful_payment)
async def stars_done(message: Message):
    from kapibara.features.billing import stars
    sp = message.successful_payment
    if sp is None or sp.currency != "XTR":          # None не бывает: фильтр F.successful_payment
        return
    await stars.stars_paid(sp.invoice_payload, sender(message).id, sp.telegram_payment_charge_id, message.bot)
