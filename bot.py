import asyncio
import contextlib
import logging
import signal
import sys
import time

import anyio
from aiogram import Bot, Dispatcher
from aiogram.filters import ExceptionTypeFilter
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.types import BotCommand, ErrorEvent, MenuButtonWebApp, WebAppInfo

from kapibara.core.config import BOT_TOKEN, STAROSTA_ID, WEBAPP_PORT, WEBAPP_URL, GROUP_NAME
from database import init_db
from kapibara.ops import health
from kapibara.ops.build import full_commit
from kapibara.ops.lifecycle import Lifecycle, LocalControl, PollRequests, POLLING_TIMEOUT
from handlers import register_handlers
from kapibara.jobs.scheduler import DrainableExecutor, start_scheduler
from kapibara.bot.middleware import (ConsentMiddleware, GroupContextMiddleware, MenuInterruptMiddleware,
                        OptionalSubjectsMiddleware, StatsMiddleware)
from kapibara.core.telegram import cosmetic
from kapibara.core.tasks import spawn
from kapibara.core.errors import EXTERNAL, StaleMessage, aside
from kapibara.bot.tg import stale_message

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(name)s: %(message)s")
health.install()   # ошибки из логов за сутки — в /status у старосты
# httpx на INFO пишет полный адрес каждого запроса — с sesskey СДО в query.
# Секрету в логах не место (и шума меньше).
logging.getLogger("httpx").setLevel(logging.WARNING)
logger = logging.getLogger(__name__)

# Минимальный алертинг без внешних сервисов: любая необработанная ошибка
# внутри хендлера (aiogram сам ловит такие на уровне апдейта и не роняет
# polling) логируется как раньше, но ТЕПЕРЬ ещё и коротко летит старосте в
# личку — иначе о падении фичи узнаёшь только от жалоб студентов через
# день-два. Троттлинг на 5 минут, чтобы одна и та же повторяющаяся ошибка
# (например упавшее внешнее API) не заспамила личку сотней сообщений подряд.
#
# Сентинел -inf, а не 0.0: time.monotonic() отсчитывается от старта процесса
# (не от эпохи!) — на свежем контейнере/хосте в первые минуты жизни он сам
# может быть маленьким числом (реально пойман на CI: now=106.58 на 106-й
# секунде жизни джобы). C 0.0 в качестве "никогда не алертили" первый же
# настоящий алерт в первые 5 минут работы бота молча проглатывался бы.
_LAST_ERROR_ALERT_AT = float("-inf")
_ERROR_ALERT_COOLDOWN_SECONDS = 5 * 60


def _network_blip(e: BaseException) -> bool:
    """Telegram не ответил (таймаут, 5xx, обрыв через прокси) — не баг бота.
    17.11 такие сыпались старосте алертами «Бот словил ошибку» и копились в
    «За час 5 ошибок», хотя чинить в коде нечего."""
    from aiogram.exceptions import TelegramNetworkError, TelegramServerError
    from kapibara.core.errors import NETWORK
    return isinstance(e, (TelegramNetworkError, TelegramServerError, *NETWORK))


async def notify_starosta_on_error(event: ErrorEvent, bot: Bot):
    global _LAST_ERROR_ALERT_AT
    if _network_blip(event.exception):
        logger.warning(f"Сеть Telegram в хендлере: {type(event.exception).__name__}: {event.exception}")
        return
    logger.exception(f"Необработанная ошибка в хендлере: {event.exception}")

    if not STAROSTA_ID:
        return
    now = time.monotonic()
    if now - _LAST_ERROR_ALERT_AT < _ERROR_ALERT_COOLDOWN_SECONDS:
        return
    _LAST_ERROR_ALERT_AT = now
    with aside(logger, "Не смог отправить алерт старосте"):
        await bot.send_message(
            STAROSTA_ID,
            f"⚠️ Бот словил ошибку: {type(event.exception).__name__}: {event.exception}\n\n"
            f"Подробности — в логах (следующий такой алерт не раньше чем через 5 минут).",
        )


# Команды в меню «/» клиента Telegram — коротко: главное в приложении
# («Корнилов»). Старосте (всем его аккаунтам) — ещё свои, остальным не видны.
BOT_COMMANDS = [
    BotCommand(command="app", description="🚀 Открыть приложение"),
    BotCommand(command="schedule", description="📅 Расписание на сегодня"),
    BotCommand(command="next", description="⏭ Следующая пара"),
    BotCommand(command="deadlines", description="📋 Дедлайны"),
    BotCommand(command="settings", description="⚙️ Уведомления"),
    BotCommand(command="help", description="📖 Что умеет бот"),
    BotCommand(command="privacy", description="🔒 Мои данные: согласие и удаление"),
]
STAROSTA_COMMANDS = BOT_COMMANDS + [
    BotCommand(command="announce", description="📣 Рассылка группе"),
    BotCommand(command="sdofiles", description="📥 Файлы из СДО"),
    BotCommand(command="tidyfiles", description="🧹 Понятные названия файлов"),
    BotCommand(command="stats", description="📊 Статистика"),
    BotCommand(command="status", description="🩺 Состояние бота"),
    BotCommand(command="channel", description="📢 Посты канала"),
    BotCommand(command="delnote", description="🗑 Удалить заметку к паре"),
    BotCommand(command="pulsecheck", description="📡 Пускает ли Пульс"),
    BotCommand(command="netcheck", description="🌐 Сеть сервера: прокси и доступность"),
    BotCommand(command="pushtest", description="📲 Пробный пуш на свои телефоны"),
    BotCommand(command="embedtest", description="🧪 Своя модель векторов против Gemini"),
    BotCommand(command="backup", description="💾 Копия базы"),
    BotCommand(command="restore", description="♻️ Восстановить базу из копии"),
]


# Что Telegram показывает до /start: «Что умеет этот бот?» в пустом чате и
# короткая строка в профиле бота и при пересылке ссылки. Задаём из кода —
# описание всегда совпадает с тем, что бот умеет сейчас, без похода в BotFather.
BOT_DESCRIPTION = (
    "Бот и мини-приложение для студентов РТУ МИРЭА — любой группы. Сделан в {group}.\n\n"
    "📅 Расписание твоей группы, любого преподавателя или аудитории\n"
    "🎓 Баллы и дедлайны из СДО, сдача работ прямо из Telegram\n"
    "📂 Файлы курсов, поиск внутри лекций и конспекты\n"
    "✨ ИИ, который отвечает по лекциям группы и показывает слайд\n"
    "🔔 Новые задания, сроки и пары — напоминания под себя\n\n"
    "📱 И без Telegram: uiboshki.ru/app на телефоне и компьютере, на Android — приложение в RuStore"
)
BOT_SHORT_DESCRIPTION = "Расписание, СДО, лекции и ИИ для любой группы МИРЭА — в Telegram и на uiboshki.ru"
# Имя бота в Telegram (Никита 17.10: «Капибара МИРЭА»; адрес @UiboshkiBot не
# меняем — старые ссылки умрут). Ставит сам бот, без BotFather.
BOT_NAME = "Капибара МИРЭА"


def bot_description(group: str) -> str:
    from kapibara.core import config
    from kapibara.features.identity import login_channel
    news = login_channel.news_line()
    text = BOT_DESCRIPTION.format(group=group)
    if config.APPSTORE_URL:              # iPhone-приложение уже в App Store
        text = text.replace("на Android — приложение в RuStore", "приложение — в RuStore и App Store")
    return text + (f"\n{news}" if news else "")


async def setup_bot_menu(bot: Bot):
    """Список команд и кнопка меню слева от поля ввода. Если WebApp поднят —
    кнопка меню открывает его сразу (как у приложений-ботов), без отдельной
    настройки в BotFather. Не критично: при ошибке бот работает дальше."""
    with aside(logger, "Не смог настроить меню бота"):
        await bot.set_my_commands(BOT_COMMANDS)
        from aiogram.types import BotCommandScopeChat
        from kapibara.core.config import STAROSTA_IDS
        for sid in STAROSTA_IDS:
            with aside(logger, f"Команды старосты {sid}", level=logging.INFO):  # староста ещё не писал боту — чата нет
                await bot.set_my_commands(STAROSTA_COMMANDS, scope=BotCommandScopeChat(chat_id=sid))
        from kapibara.core.config import GROUP_NAME
        with aside(logger, "Имя бота", level=logging.INFO):
            # имя — только если другое: Telegram ограничивает частую смену
            if (await bot.get_my_name()).name != BOT_NAME:
                await bot.set_my_name(BOT_NAME)
        with aside(logger, "Описание бота", level=logging.INFO):  # лимит Telegram на частую смену — не страшно
            await bot.set_my_description(bot_description(GROUP_NAME))
            await bot.set_my_short_description(BOT_SHORT_DESCRIPTION.format(group=GROUP_NAME))
        if WEBAPP_URL:
            await bot.set_chat_menu_button(
                menu_button=MenuButtonWebApp(text="Открыть приложение", web_app=WebAppInfo(url=WEBAPP_URL))
            )


async def notify_rollback(bot: Bot):
    """deploy/timeweb/update.sh откатил выкладку (новая сборка не дошла до
    /ready): он кладёт rollback.txt «плохой_коммит прошлый_коммит» рядом с
    базой, а вернувшийся бот говорит старосте и убирает отметку."""
    import os
    from database import _conn
    path = os.path.join(os.path.dirname(_conn.DATABASE_PATH), "rollback.txt")
    try:
        bad, _, prev = (await anyio.Path(path).read_text(encoding="utf-8")).strip().partition(" ")
    except OSError:
        return
    if STAROSTA_ID:
        try:
            await bot.send_message(STAROSTA_ID, f"🔴 Сборка {bad} не поднялась на сервере — откатил на {prev}. "
                                   "Её больше не пробую; починка — новым мержем (логи: kap logs).")
        except EXTERNAL as e:
            logger.warning(f"не смог сказать об откате: {e!r}")
            return
    os.remove(path)


def start_webapp(port: int, lifecycle: Lifecycle | None = None):
    """WebApp (webapp/server.py) в том же процессе, что и бот: одна служба на
    хостинге, один диск с SQLite — отдельный процесс не видел бы ту же базу.
    Сигналы (SIGTERM при редеплое) обрабатывает бот, uvicorn свои не ставит —
    останавливаем его сами (stop_webapp) после выхода из polling. Падение
    WebApp не роняет бота. Возвращает (server, task) или (None, None)."""
    try:
        import uvicorn
        from webapp.server import app
    except ImportError as e:
        logger.error(f"WebApp не запустился: {e}")
        return None, None
    class Server(uvicorn.Server):
        @contextlib.contextmanager
        def capture_signals(self):
            yield

    http_app = lifecycle.wrap_http(app) if lifecycle else app
    server = Server(uvicorn.Config(http_app, host="0.0.0.0", port=port, log_level="warning"))

    async def serve():
        with aside(logger, "WebApp упал"):
            logger.info(f"🌐 WebApp слушает порт {port}")
            await server.serve()

    return server, asyncio.create_task(serve())


async def stop_webapp(server, task):
    if not task:
        return
    server.should_exit = True
    try:
        await asyncio.wait_for(task, timeout=10)
    except Exception:
        task.cancel()


async def main():
    from kapibara.core import net
    bot = Bot(token=BOT_TOKEN, session=net.tg_session())   # прокси для Telegram из России (net.py)
    # Длиннее лимита Telegram — несколькими сообщениями (long_messages.py)
    from kapibara.bot.long_messages import SplitLongMessages
    bot.session.middleware(SplitLongMessages())
    dp  = Dispatcher(storage=MemoryStorage())
    polling = PollRequests(dp._handle_update_tasks)
    bot.session.middleware(polling)

    # Outer middleware — должен успеть сбросить FSM-состояние ДО того, как
    # роутеры начнут сверять его с фильтрами хендлеров. Иначе нажатие кнопки
    # меню посреди диалога (добавление дедлайна, выбор предмета и т.д.)
    # проглатывалось как обычный текстовый ввод. См. middleware.py.
    dp.message.outer_middleware(MenuInterruptMiddleware())
    dp.update.outer_middleware(OptionalSubjectsMiddleware())
    dp.update.outer_middleware(GroupContextMiddleware())
    dp.message.outer_middleware(StatsMiddleware())
    consent = ConsentMiddleware()      # 152-ФЗ: без «Даю согласие» — ничего (handlers/privacy.py)
    dp.message.outer_middleware(consent)
    dp.callback_query.outer_middleware(consent)
    dp.inline_query.outer_middleware(consent)
    dp.error.register(stale_message, ExceptionTypeFilter(StaleMessage))   # кнопка под старым сообщением — не баг
    dp.error.register(notify_starosta_on_error)

    async def polling_started():            # /ready: бот принимает сообщения
        health.mark_ready("polling")
    dp.startup.register(polling_started)

    from kapibara.ops import backup                   # init_db меняет схему — сначала копия базы рядом
    await backup.keep_before_start()
    await init_db()
    health.mark_ready("db")
    executor = DrainableExecutor()
    scheduler = start_scheduler(bot, executor=executor)
    lifecycle = Lifecycle(polling, scheduler, executor.wait_idle, full_commit())
    # Сайт и API — сразу после базы, до первых запросов к Telegram: когда Telegram
    # не отвечает (упал VPN), каждый вызов ждёт таймаут, и сайт лежал минутами (502)
    webapp_server, webapp_task = start_webapp(WEBAPP_PORT, lifecycle) if WEBAPP_PORT else (None, None)
    from kapibara.features.identity import login_channel
    await login_channel.start()             # отметка «с какого момента канал для новых»
    register_handlers(dp)
    health.mark_ready("handlers")

    scheduler.start()
    health.mark_ready("scheduler")

    await setup_bot_menu(bot)
    await notify_rollback(bot)

    async def offer_post():         # новый пост канала — превью старосте после деплоя
        with aside(logger, "превью поста канала", level=logging.INFO):
            from handlers.channel import offer_next
            await offer_next(bot)
    spawn(offer_post(), name="offer_post")

    from kapibara.features.sdo import accounts as sdo_accounts             # задали SDO_CRYPT_KEY/фразу — входы СДО на новый ключ сразу
    spawn(sdo_accounts.rotate_all(), name="sdo_rotate")
    from kapibara.features.notifications import app_push
    spawn(app_push.rotate_keys(), name="push_rotate")         # ключи телефонов для пушей — тем же секретом

    from kapibara.features.privacy import privacy                  # 152-ФЗ: тексты без данных оператора — сказать старосте после деплоя
    if (missing := privacy.operator_missing()) and STAROSTA_ID:
        with aside(logger, "данные оператора", level=logging.INFO):
            await bot.send_message(STAROSTA_ID, "⚠️ В согласии и политике (/consent, /privacy) нет данных "
                                   f"оператора. Задай на хостинге: {', '.join(missing)}.")
    # Справочник для /teacher, /group, /room и поиска в WebApp — в фоне:
    # первый обход ~полчаса, дальше продолжается с места остановки.
    from kapibara.features.schedule import index as schedule_index
    spawn(schedule_index.ensure_fresh(), name="schedule_index")
    lag_task = asyncio.create_task(health.watch_loop())     # «самое долгое зависание» в /status

    control = LocalControl(lifecycle)
    signals = (signal.SIGINT, signal.SIGTERM) if sys.platform == "linux" else ()
    loop = asyncio.get_running_loop()
    stop_task = None

    async def stop_polling_when_drained():
        await lifecycle.drained.wait()
        await dp.stop_polling()

    def request_shutdown():
        nonlocal stop_task
        if stop_task is None:
            lifecycle.stopping = True
            lifecycle.quiesce()
            stop_task = asyncio.create_task(stop_polling_when_drained())

    logger.info(f"🚀 Бот {GROUP_NAME} запущен!")
    try:
        if signals:
            with aside(logger, "Локальный lifecycle недоступен"):
                await control.start()
            for sig in signals:
                loop.add_signal_handler(sig, request_shutdown)
        await dp.start_polling(bot, polling_timeout=POLLING_TIMEOUT, handle_signals=not signals,
                               close_bot_session=False, skip_updates=True)
    except Exception as e:
        lifecycle.stopping = True
        lifecycle.quiesce()
        # Сюда попадают только фатальные сбои самого polling (не ошибки
        # хендлеров — те ловит dp.error выше): невалидный токен, обрыв сети
        # на уровне aiogram и т.п. Лучший эффорт — предупредить старосту,
        # хотя если причина именно в сети, само сообщение тоже может не уйти.
        logger.critical(f"Polling упал целиком: {e}")
        if STAROSTA_ID:
            with cosmetic("bot.main"):
                await bot.send_message(STAROSTA_ID, f"🔴 Бот полностью упал: {type(e).__name__}: {e}")
        raise
    finally:
        lag_task.cancel()
        await lifecycle.finish_after_polling()
        await control.close()
        await stop_webapp(webapp_server, webapp_task)
        scheduler.shutdown()
        await bot.session.close()
        for sig in signals:
            loop.remove_signal_handler(sig)
        if stop_task is not None:
            stop_task.cancel()
            await asyncio.gather(stop_task, return_exceptions=True)


if __name__ == "__main__":
    asyncio.run(main())
