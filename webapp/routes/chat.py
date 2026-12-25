"""Чат с ИИ в WebApp: лекции под вопрос, вложения (фото, документы), файл
по просьбе («скинь практику 3»), запасной ответ без лекций."""

import logging
import re

from fastapi import APIRouter, Header, HTTPException
from pydantic import BaseModel

from webapp.deps import CurrentUser

from kapibara.core.errors import NETWORK, aside, log_failure

logger = logging.getLogger(__name__)

router = APIRouter()


# ── Чат с ИИ (DeepSeek с трейсом рассуждений, без его ключа — Gemini) ─────

def _short_reason(e: Exception) -> str:
    """Причина ошибки ИИ для пользователя: у GeminiError она уже человеческая
    («не ответил вовремя», «лимит запросов»), у прочих — хотя бы тип."""
    text = str(e) if isinstance(e, RuntimeError) and str(e) else type(e).__name__
    return text[:160]


BUSY_TEXT = "Не получилось ответить — ИИ сейчас перегружен. Нажми «Повторить» через минуту."


async def _chat_with_fallback(history: list, subject: str, context: str, lectures: str) -> dict:
    """С лекциями запрос уходит в Gemini с большим контекстом — если он не
    прошёл (живой тест: «Дебет и кредит — что это?» без предмета → «ИИ
    недоступен», а «Привет» без лекций — ок), отвечаем без лекций и честно
    пишем почему, а не оставляем человека без ответа."""
    from kapibara.features.ai.solver import chat_with_reasoning
    try:
        return await chat_with_reasoning(history, subject=subject, extra_system=context, lectures=lectures)
    except (*NETWORK, RuntimeError) as e:          # модель не ответила (GeminiError — RuntimeError); баг — в reply
        if not lectures:
            raise
        logger.warning(f"webapp chat: с лекциями не вышло ({e!r}) — отвечаю без них")
        result = await chat_with_reasoning(history, subject=subject, extra_system=context, lectures="")
        result["content"] = (result.get("content") or "") + "\n\n_(ответил без лекций — с ними сейчас не получилось)_"
        result["no_lectures"] = True
        return result


class ChatMessage(BaseModel):
    role: str
    content: str
    image_name: str | None = None  # прежнее фото, байты в истории не храним


class ChatAttachment(BaseModel):
    name: str = "файл"
    mime: str = ""
    data: str  # base64


class ChatBody(BaseModel):
    history: list[ChatMessage]
    subject: str = ""
    attachment: ChatAttachment | None = None
    # «Подумать ещё» (think.py): история кончается вопросом, ответ на него
    # заново решает модель второго уровня; дневной лимит — свой
    think: bool = False
    # «Подумать» включили до вопроса (переключатель у поля ввода): вопрос
    # сразу решает та же модель, первого обычного ответа не было
    think_first: bool = False


MAX_ATTACHMENT_BYTES = 10 * 1024 * 1024
DOC_TEXT_LIMIT = 60_000
# Сколько текста вложенного документа фронт помнит в истории чата (file_text):
# файл уходит ИИ один раз, а следующие вопросы («а что во втором разделе?»)
# без него оставались без файла.
FILE_MEMORY_LIMIT = 10_000


@router.get("/api/subjects")
async def api_subjects(user: dict = CurrentUser, x_app: str = Header(default="")):
    """Предметы для чата: с загруженными лекциями (чат будет опираться на
    них) — сверху, дальше остальные предметы группы из расписания. quota —
    сколько вопросов осталось сегодня (null — без лимита, например староста).
    think — переключатель «Подумать» у поля ввода ({label, left, daily};
    null — не подписчик, выключено, iPhone)."""
    from kapibara.features.ai import quota as ai_quota
    from kapibara.features.ai import think
    from database import get_subjects_with_lecture_text
    from kapibara.features.schedule.parser import get_group_subjects
    with_lectures = await get_subjects_with_lecture_text()
    rest = [s for s in await get_group_subjects() if s not in with_lectures]
    return {"subjects": [{"name": s, "lectures": True} for s in with_lectures]
                        + [{"name": s, "lectures": False} for s in rest],
            "quota": await ai_quota.left(user["id"]),
            "think": await think.offer(user["id"], x_app)}


_HEAD = re.compile(r"^=== (?:\[(\d+)\] )?(.+?) ===$", re.M)
_CITE = re.compile(r"\[(\d{1,2}(?:\s*[,;]\s*\d{1,2})*)\]")


def _number_lectures(lectures: str) -> str:
    """Целые лекции (lecture_picker) — с номерами [n], как куски поиска по
    смыслу: ИИ ссылается на номер, и под ответом остаются только лекции, на
    которые он опирался (Никита 20.10: на «погоду глянешь?» — шесть плашек)."""
    if not lectures or lectures.lstrip().startswith("=== [1]"):
        return lectures
    n = 0

    def head(m):
        nonlocal n
        n += 1
        return f"=== [{n}] {m.group(2)} ==="
    return _HEAD.sub(head, lectures)


def _natural(text: str) -> list:
    """«Лекция 10» после «Лекция 9»: числа в названии сравниваются как числа."""
    return [(0, int(x), "") if x.isdigit() else (1, 0, x.lower()) for x in re.split(r"(\d+)", text) if x]


def cited(answer: str) -> set[int]:
    """Номера материалов, на которые сослался ИИ: [2], [1, 3]. Диапазон
    «[1–10]» — не ссылка: так ИИ говорит о материалах вообще («в [1–10] этого
    нет», живой тест 20.10), а не опирается на них."""
    out: set[int] = set()
    plain = re.sub(r"```.*?(?:```|$)|`[^`\n]*`", "", answer or "", flags=re.S)
    for group in _CITE.findall(plain):
        out.update(int(x) for x in re.split(r"\s*[,;]\s*", group))
    return out


def merge_same_sources(content: str, sources: list[dict]) -> tuple[str, list[dict]]:
    """Один чип на одно место: куски с тем же файлом-названием и страницей
    (две копии лекции, длинная страница двумя кусками) сливаются в первый
    номер, и в тексте ответа «[5][8]» становится «[5]» — иначе пузырёк 8 вёл
    бы в никуда (одногруппник Никиты 09.11: три пары одинаковых чипов)."""
    canon: dict = {}
    keep: dict[tuple, dict] = {}
    for s in sources:
        key = (s.get("id"), str(s.get("title") or "").strip().lower(), s.get("page"), s.get("kind"))
        first = keep.setdefault(key, s)
        canon[s.get("n")] = first.get("n")
    if len(keep) == len(sources):
        return content, sources

    def group(m):
        nums = []
        for x in re.split(r"\s*[,;]\s*", m.group(1)):
            n = canon.get(int(x), int(x))
            if n not in nums:
                nums.append(n)
        return "[" + ", ".join(str(n) for n in nums) + "]"
    # код не трогаем: «a[8]» в примере — не ссылка
    parts = re.split(r"(```.*?```|`[^`\n]*`)", content, flags=re.S)
    for i in range(0, len(parts), 2):
        parts[i] = re.sub(r"(\[(\d+)\])(?:\s*\[\2\])+", r"\1", _CITE.sub(group, parts[i]))  # «[5] [5]» → «[5]»
    return "".join(parts), list(keep.values())


async def _lecture_sources(lectures: str, subject: str) -> list[dict]:
    """Какие лекции ушли ИИ вместе с вопросом — «📖 по: ЛК3 · ЛК5» под
    ответом, с переходом к файлу. Заголовки блоков — «[n] файл» (выбран
    предмет) или «[n] предмет: файл» (get_all_lecture_context); n — для
    отбора процитированных, наружу не уходит."""
    from database import get_files
    heads = _HEAD.findall(lectures)
    if not heads:
        return []
    by_key: dict[tuple[str, str], list[dict]] = {}
    for row in await get_files(include_sdo=False):
        by_key.setdefault(((row.get("subject") or "Без предмета"), row["title"]), []).append(row)
    out, seen = [], set()
    for n, t in heads:
        if subject:
            matches = by_key.get((subject, t), [])
        elif ": " in t:
            subj, _, title = t.partition(": ")
            matches = by_key.get((subj, title), [])
        else:
            matches = []
        if len(matches) == 1 and matches[0]["id"] not in seen:
            f = matches[0]
            seen.add(f["id"])
            out.append({"n": int(n) if n else None, "id": f["id"], "title": f["title"]})
    return out


async def _lecture_of_day(user_id: int, subject: str, text: str, query: str) -> tuple[str, str]:
    """(тексты лекции, строка для ИИ) — вопрос про лекцию конкретного дня
    («завтра», «сегодня на первой паре», «что будет на лекции») по предмету.
    Не про лекцию дня — ("", "")."""
    from datetime import datetime
    from kapibara.features.schedule import attendance
    from kapibara.features.lectures import day as lecture_day
    from kapibara.features.lectures import picker as lecture_picker
    from database import get_subject_lecture_context
    from kapibara.features.schedule.parser import raw_for_user
    from kapibara.core.utils import TZ
    if not lecture_day.asks_about_lecture(text):
        return "", ""
    now = datetime.now(TZ)
    raw = await raw_for_user(user_id)
    found = lecture_day.lecture_on(attendance.lecture_dates(raw, subject, now.date()), text, now)
    if not found:
        return "", ""
    day, n = found
    when = f"{day:%d.%m}, {'сегодня' if day == now.date() else 'по расписанию'}"
    block = lecture_day.numbered_blocks(await get_subject_lecture_context(subject), n)
    if not block:
        return "", (f"Вопрос — про лекцию №{n} по предмету «{subject}» ({when}). Файла этой лекции "
                    "в материалах нет: так и скажи. Не угадывай тему по другим лекциям.")
    return (lecture_picker.pick(block, query),
            f"Вопрос — про лекцию №{n} по предмету «{subject}» ({when}). Материал ниже — эта лекция: "
            "отвечай по ней, а не обзором всего курса.")


_PRACTICE_REQUIREMENTS = re.compile(
    r"\b(?:требован[а-яё]*|что\s+(?:надо\s+|нужно\s+)?(?:сделать|сдать)|услови[еяй]|задани[еяй])\b", re.I,
)
_NUMBERED_PRACTICE = re.compile(
    r"\b(?:практи[а-яё]*(?:\s+работ[а-яё]*)?|пр)\s*№?\s*(\d{1,3})(?!\d)"
    r"|\b(\d{1,3})\s*(?:-?(?:я|ю|й|ой|ую)\s*)?практи[а-яё]*", re.I,
)


async def _practice_material(text: str, subject: str) -> tuple[str, str] | None:
    """Условия конкретной работы — не угадываем их по учебнику."""
    number = _NUMBERED_PRACTICE.search(text)
    if not number or not _PRACTICE_REQUIREMENTS.search(text):
        return None
    from database import get_file_text, get_files
    from kapibara.features.lectures.request import find
    n = number[1] or number[2]
    _, files = find(f"Практика {n}", await get_files(subject, include_sdo=False), subject, strict=True)
    materials = [(f["title"], (await get_file_text(f["id"])).strip()) for f in files[:3]]
    lectures = "\n\n".join(f"=== {title} ===\n{body[:DOC_TEXT_LIMIT]}" for title, body in materials if body)
    if not lectures:
        return "", (f"Не могу подтвердить условия практической работы №{n} по предмету «{subject}»: "
                    "в каталоге нет подходящего документа с доступным текстом. "
                    "Открой карточку задания в СДО или прикрепи сам файл.")
    return lectures, ("Вопрос об условиях работы. Используй только эти материалы. Если в них требования "
                      "прямо не указаны, не подменяй их догадкой и скажи, что нужно открыть карточку в СДО.")


_COURSE_HINT = re.compile(
    r"\b(?:по|из)\s+(?:предмету|курсу|курса)\b|\bпо\s+[А-ЯЁ]{2,}[А-ЯЁа-яё]{0,5}\b"
    r"|\b(?i:ооп|ооаип|оаип)\b|\b(?i:предмет|курс)\s*[:=]"
    r"|\bпо\s+[А-ЯЁа-яё]{3,}(?:[- ][А-ЯЁа-яё]{3,}){1,}\b",
)


async def _scheduled_subject(text: str, user_id: int) -> str | None:
    """Указанный в вопросе курс может быть в расписании, но без файлов."""
    from database import get_user_group
    from kapibara.features.lectures.picker import subject_mentioned
    from kapibara.features.schedule.parser import get_group_subjects
    return subject_mentioned(text, await get_group_subjects(group_id=await get_user_group(user_id)))


async def _chat_file_request(text: str, subject: str, user_id: int) -> dict | None:
    """«Скинь 5 лк по уч деят на предпрят» в чате WebApp — файлы карточками
    (📥 / «В чат»), а не пересказ лекции от ИИ (живой тест). Не просьба о
    файле или предмет не угадан — None, отвечает ИИ."""
    from kapibara.features.lectures import request as file_request
    from database import get_file_ids_with_text, get_files
    from kapibara.core.categories import LABELS, category_of
    from kapibara.core.utils import esc
    if not file_request.is_request(text):
        return None
    catalog = await get_files()
    from kapibara.features.lectures.picker import subject_mentioned
    course_text = file_request.named_file_course_text(text, catalog)
    lookup_text = course_text if course_text is not None else text
    catalog_subjects = sorted({f["subject"] for f in catalog if f.get("subject")})
    named_qualifier = course_text is not None and file_request.has_file_qualifier(course_text)
    explicit = None
    if course_text is None or named_qualifier:
        explicit = subject_mentioned(lookup_text, catalog_subjects) or await _scheduled_subject(lookup_text, user_id)
    if not explicit:
        if course_text is not None:
            unresolved = named_qualifier
        else:
            unresolved = bool(_COURSE_HINT.search(text) and file_request.match_subjects(text, catalog_subjects) != [subject])
        if unresolved:
            msg = "Не могу однозначно определить предмет из запроса. Укажи точное название или выбери предмет сверху и повтори без названия."
            return {"content": msg, "html": esc(msg), "reasoning": ""}
    subjects, items = file_request.find(text, catalog, explicit or subject, strict=True)
    if len(subjects) > 1:
        msg = "По какому предмету искать файл?"
        return {"content": msg, "html": esc(msg), "reasoning": "", "choose": subjects[:8]}
    scope = {"subject": explicit} if explicit else {}
    if not items:
        where = f" по предмету «{subjects[0]}»" if subjects else ""
        msg = (f"Не нашёл этот файл{where} в разделе «Файлы». Если он прикреплён только к заданию, "
               "открой карточку задания в СДО или прикрепи сам файл сюда.")
        return {"content": msg, "html": esc(msg), "reasoning": "", **scope}
    with_text = await get_file_ids_with_text()
    msg = f"📁 {subjects[0]} — " + ("вот файл:" if len(items) == 1 else f"нашёл {len(items)}" +
                                    (", показываю 8:" if len(items) > 8 else ":"))
    files = [{"id": f["id"], "title": f["title"], "subject": f.get("subject") or "",
              "file_name": f.get("file_name") or "", "has_text": f["id"] in with_text,
              "category": category_of(f), "category_label": LABELS[category_of(f)], "can_edit": False}
             for f in items[:8]]
    return {"content": msg, "html": esc(msg), "reasoning": "", "files": files, **scope}


def clean_history(messages: list[ChatMessage]) -> list[dict]:
    """Последние 20 сообщений. Роли — только user/assistant, и первым — вопрос:
    срез [-20:] мог начаться с ответа ИИ, а deepseek-reasoner такое не принимает."""
    history = [{"role": m.role, "content": m.content} for m in messages[-20:]
               if m.role in ("user", "assistant")]
    while history and history[0]["role"] != "user":
        history.pop(0)
    return history


async def _solve(history: list, subject: str, context: str, lectures: str,
                 attachment: ChatAttachment | None) -> dict:
    """Вопрос (и вложение — фото решает Gemini по картинке, у документа текст
    уходит в сообщение) → {"content", "reasoning"} от модели."""
    import base64
    from kapibara.features.ai.solver import solve_image
    from kapibara.features.lectures.extract import SUPPORTED_EXTENSIONS, read_document
    if not attachment:
        return await _chat_with_fallback(history, subject, context, lectures)
    try:
        raw = base64.b64decode(attachment.data, validate=False)
    except (ValueError, TypeError):     # binascii.Error — тоже ValueError
        raise HTTPException(status_code=400, detail="вложение повреждено") from None
    if len(raw) > MAX_ATTACHMENT_BYTES:
        raise HTTPException(status_code=413, detail="файл больше 10 МБ")
    name = attachment.name or "файл"
    if attachment.mime.startswith("image/"):
        question = history[-1]["content"].strip() or "Реши задание на фото с подробным объяснением."
        earlier = "\n".join(f"{'Студент' if m['role'] == 'user' else 'Ты'}: {m['content'][:500]}"
                             for m in history[-7:-1])
        prompt = (f"Предыдущий разговор:\n{earlier}\n\n" if earlier else "") + f"Сообщение студента: {question}"
        prompt += ("\nУчти все части вопроса. Если студент просит прочитать надпись или идентификатор с фото, "
                   "приведи его явно; если не читается, прямо скажи об этом, не угадывай.")
        content = await solve_image(raw, attachment.mime, subject=subject,
                                    lectures=lectures, prompt=prompt + "\n\n" + context)
        return {"content": content, "reasoning": ""}
    if not name.lower().endswith(SUPPORTED_EXTENSIONS):
        raise HTTPException(status_code=415, detail="умею читать PDF, DOCX, PPTX и TXT, а ещё фото")
    text = (await read_document(raw, name)).text.strip()
    if not text:
        raise HTTPException(status_code=422, detail="не смог достать текст из файла (скан без текстового слоя?)")
    note = "\n\n(файл обрезан — слишком длинный)" if len(text) > DOC_TEXT_LIMIT else ""
    history[-1]["content"] = (
        (history[-1]["content"].strip() or "Разбери этот файл.")
        + f"\n\n=== Файл «{name}» ===\n{text[:DOC_TEXT_LIMIT]}{note}"
    )
    result = await _chat_with_fallback(history, subject, context, lectures)
    result["file_text"] = (f"=== Файл «{name}» ===\n{text[:FILE_MEMORY_LIMIT]}"
                           + ("\n(дальше файл обрезан)" if len(text) > FILE_MEMORY_LIMIT else ""))
    return result


async def reply(history: list, subject: str, context: str, lectures: str, sources: list[dict] | None = None,
                attachment: ChatAttachment | None = None, solve=None) -> dict:
    """Контекст + лекции + история → ответ /api/chat (content, html, reasoning,
    sources). Общая часть настоящего чата и демо-входа проверяющих магазинов
    (review_demo.demo_chat). sources — куски с номерами [n] (поиск по смыслу);
    None — целые лекции, источники ищутся по заголовкам. solve — своя модель
    вместо обычной («Подумать»). Сбой модели — 502 BUSY_TEXT."""
    from kapibara.core.utils import md_to_tg_html_chunks
    try:
        result = await (solve() if solve else _solve(history, subject, context, lectures, attachment))
    except HTTPException:
        raise
    except Exception as e:
        # причина (какая модель, код) — в лог для /status; человеку — без
        # названий провайдеров и кодов (Никита 21.10: «причём тут Gemini?»)
        from kapibara.features.ai import gemini as gemini_solver
        from kapibara.features.ai import think
        log_failure(logger, f"webapp chat failed: {_short_reason(e)}", e,
                    expected=(gemini_solver.GeminiError, think.ThinkError))
        raise HTTPException(status_code=502, detail=BUSY_TEXT) from e
    if lectures and sources:
        result["content"], sources = merge_same_sources(result.get("content", ""), sources)
    # Тот же вид, что и в боте: жирный, код, x² вместо x^2 (всё экранировано).
    result["html"] = "\n".join(md_to_tg_html_chunks(result.get("content", "")))
    # Под ответом — только материалы, на которые ИИ сослался номером: на
    # болтовню и вопросы не по учёбе плашек нет. Ответ без лекций (запасной
    # путь _chat_with_fallback) — источников нет.
    if lectures and not result.pop("no_lectures", False):
        used = cited(result.get("content", ""))
        if sources is None:     # целые лекции: номер не нужен фронту (страницы нет)
            sources = [{k: v for k, v in s.items() if k != "n"}
                       for s in await _lecture_sources(lectures, subject) if s["n"] in used]
        else:
            sources = [s for s in sources if s["n"] in used]
        if sources:
            # чипы по порядку: «Лекция 2, Лекция 3 · стр. 28, Лекция 3 · стр. 37»,
            # а не в порядке релевантности (Никита 21.10: «почему 2, 4?»)
            sources.sort(key=lambda s: (_natural(str(s.get("title") or "")), s.get("page") or 0))
            result["sources"] = sources
    return result


async def _answered(uid: int, result: dict) -> dict:
    from database import ai_usage
    from webapp.routes.ai_connect import excluded_accounts, offer_hint

    with aside(logger, "счётчик ответов и подсказка о личном ИИ"):
        if str(uid) not in excluded_accounts():
            await ai_usage.chat_answer()
        if await offer_hint(uid):
            result["agent_hint"] = True
    return result


@router.post("/api/chat")
async def api_chat(body: ChatBody, user: dict = CurrentUser, x_app: str = Header(default="")):
    """Чат WebApp: история (последние 20), по желанию предмет (если по нему
    есть лекции — ответ опирается на них) и одно вложение — фото (решает
    Gemini по картинке) или документ PDF/DOCX/PPTX/TXT (его текст уходит в
    сообщение). В системный промпт — контекст группы: пары, дедлайны, ДЗ."""
    import asyncio
    from database import get_subject_lecture_context, get_subjects_with_lecture_text
    from kapibara.features.groups.context import build_group_context

    from kapibara.features.ai import quota as ai_quota
    from kapibara.features.ai import think
    deep = body.think or body.think_first
    again = deep and not body.think_first        # «Подумать ещё» под ответом
    if deep:
        if body.attachment or not await think.offer(user["id"], x_app):
            raise HTTPException(status_code=403, detail=think.PLUS_TEXT)
    else:
        why = await ai_quota.gate(user["id"])
        if why:
            raise HTTPException(status_code=429, detail=ai_quota.text(why, app=x_app))
    history = clean_history(body.history)
    if not history:
        raise HTTPException(status_code=400, detail="пустая история")
    from database import get_all_lecture_context
    from kapibara.features.lectures import day as lecture_day
    from kapibara.features.lectures import picker as lecture_picker
    from webapp.routes import chat_schedule
    from kapibara.core.utils import esc
    subject = body.subject.strip()
    with_text = await get_subjects_with_lecture_text()
    last = history[-1]["content"] if history[-1]["role"] == "user" else ""
    if history[-1]["role"] != "user" or (not last.strip() and not body.attachment):
        raise HTTPException(status_code=400, detail="нет вопроса")
    picked_subject = lecture_picker.subject_mentioned(last, with_text) or ""
    if picked_subject:
        subject = picked_subject
    # Точные справочные ответы не требуют вызова модели.
    if not body.attachment and not again:
        found = await _chat_file_request(last, body.subject.strip(), user["id"])
        if found:
            return await _answered(user["id"], found)
        schedule = await chat_schedule.answer(user["id"], history, subject)
        if schedule is not None:
            timetable = {"content": schedule, "html": esc(schedule).replace("\n", "<br>"), "reasoning": ""}
            return await _answered(user["id"], timetable)

    query = lecture_picker.search_query(history)
    lecture_number = lecture_day.requested_number(last)
    if (lecture_number is not None or _NUMBERED_PRACTICE.search(last)) and not picked_subject:
        picked_subject = await _scheduled_subject(last, user["id"]) or ""
        if picked_subject:
            subject = picked_subject
        elif _COURSE_HINT.search(last):
            msg = "Не могу однозначно определить предмет из запроса. Уточни его название, чтобы я не подставлял другой."
            return {"content": msg, "html": esc(msg), "reasoning": ""}
    if lecture_number is not None and subject:
        all_subject = await get_subject_lecture_context(subject) if subject in with_text else ""
        number_blocks = lecture_day.numbered_blocks(all_subject, lecture_number)
        if not number_blocks and not body.attachment:
            msg = f"В материалах по предмету «{subject}» не нашёл лекцию №{lecture_number}."
            return {"content": msg, "html": esc(msg), "reasoning": "",
                    **({"subject": picked_subject} if picked_subject else {})}
    else:
        number_blocks = ""
    lectures, sources = "", None
    practice = None
    if subject and not body.attachment:
        practice = await _practice_material(last, subject)
        if practice and not practice[0]:
            return {"content": practice[1], "html": esc(practice[1]), "reasoning": "",
                    **({"subject": picked_subject} if picked_subject else {})}
    searched = False        # поиск по смыслу отработал: пусто — значит, вопрос не про лекции
    # «что будет на лекции завтра / на первой паре?» с известным предметом —
    # какая это лекция по счёту по расписанию и её файл «Лекция N», а не обзор
    # всего курса и случайные куски (Никита 21.10)
    lecture_note = ""
    if practice:
        lectures, lecture_note = practice
    elif number_blocks:
        lectures = lecture_picker.pick(number_blocks, query)
    elif subject and subject in with_text and not body.attachment and last:
        from kapibara.features.schedule.parser import FETCH_ERRORS
        with aside(logger, "лекция дня", expected=FETCH_ERRORS, level=logging.INFO):
            lectures, lecture_note = await _lecture_of_day(user["id"], subject, last, query)
    # Потом — поиск по смыслу (semantic_search): куски лекций с номером
    # страницы/слайда. «Объясни 3 лекцию» (номер лекции, а не смысл) и пустой
    # индекс (сразу после деплоя) — по-старому, целыми лекциями.
    if lectures or lecture_note:
        pass
    elif not body.attachment and query.strip() and (not subject or subject in with_text) and not lecture_picker.wants_course(query):
        import sqlite3
        from kapibara.features.ai import embedder
        # не вышло — подбираю лекции по словам (всё, что ниже, остаётся пустым)
        with aside(logger, "поиск по смыслу", expected=(embedder.EmbedError, sqlite3.Error)):
            from kapibara.features.ai import semantic_search
            if await semantic_search.ready():
                hits = await semantic_search.search(query, subject)
                if hits:
                    lectures, sources = semantic_search.build_context(hits)
                searched = embedder.rel_min(embedder.provider()) is not None   # у модели есть порог
    if lectures or searched or lecture_note or body.attachment:
        # нашлось — или поиск решил, что вопрос не про лекции («Буря мглою»,
        # «тебя обижают?»): целые лекции по словам тогда не подмешиваем
        pass
    elif subject and subject in with_text:
        lectures = lecture_picker.pick(await get_subject_lecture_context(subject), query)
    elif not subject and query.strip():
        all_lectures = await get_all_lecture_context()
        if not body.attachment and not again and lecture_picker.wants_course(last):
            # «объясни 3 лекцию» без предмета: вопрос явно про лекции, а предмет
            # не угадывается — не отвечаем наугад, а даём выбрать (фронт
            # переключит предмет и задаст тот же вопрос)
            ranked = await asyncio.to_thread(lecture_picker.subject_scores, all_lectures, query)
            if not ranked or (len(ranked) > 1 and ranked[1][1] * 4 >= ranked[0][1] * 3):
                options = [s for s, _ in ranked[:4]] or (await get_subjects_with_lecture_text())[:8]
                if options:
                    msg = "🤔 По какому предмету? Выбери — и я отвечу по его лекциям."
                    return {"content": msg, "html": msg, "reasoning": "", "choose": options}
        lectures = await asyncio.to_thread(lecture_picker.pick, all_lectures, query,
                                           lecture_picker.AUTO_BUDGET, lecture_picker.AUTO_MIN_SCORE, True)
    lectures = _number_lectures(lectures)
    context = await build_group_context(user["id"])
    if lecture_note:
        context += "\n" + lecture_note
    context += ("\nТы встроенный учебный помощник Капибары. Ты не сдаёшь работы в СДО, "
                "не меняешь оценки и не видишь журнал баллов без явных данных в контексте. "
                "Не выдумывай личные данные или ссылки; укажи, где их проверить.")

    solve = None
    if deep:
        async def solve():
            try:
                return {"content": await think.solve(user["id"], history, subject, lectures, context,
                                                     first=body.think_first),
                        "reasoning": ""}
            except think.ThinkError as e:
                raise HTTPException(status_code=502, detail=str(e)) from e
    if not body.attachment:
        earlier = [m.image_name for m in body.history[-20:-1] if m.role == "user" and m.image_name]
        if earlier:
            context += ("\nРанее в этом чате было приложено фото. Его исходные пиксели сейчас недоступны; "
                        "если вопрос о фото, опирайся на видимые в истории описания и ответы. "
                        "Если нужно заново рассмотреть деталь, попроси прикрепить фото ещё раз. "
                        "Не утверждай, что фото не присылали.")
    result = await reply(history, subject, context, lectures, sources, body.attachment, solve)
    # кнопка «Подумать ещё» под ответом (подписчикам, не на iPhone); к фото и
    # файлу — нет: модель второго уровня читает только текст
    offer = None if body.attachment else await think.offer(user["id"], x_app)
    if offer:
        result["think"] = offer
    if picked_subject:
        result["subject"] = picked_subject
    return await _answered(user["id"], result)
