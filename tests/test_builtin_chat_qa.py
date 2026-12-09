"""Регрессии встроенного чата: реальные маршруты, синтетические данные, без модели."""
from datetime import datetime

import pytest

from kapibara.core.utils import TZ
from kapibara.features.ai import solver
from kapibara.features.schedule import parser
from tests.test_chat_file_memory import _client
from webapp.routes import chat_schedule

OOP = "Объектно-ориентированный анализ и программирование"
OPD = "Основы предпринимательской деятельности"
NOW = datetime(2026, 12, 6, 12, tzinfo=TZ)
ICS = r"""BEGIN:VCALENDAR
VERSION:2.0
BEGIN:VEVENT
UID:future-exam
SUMMARY:Э Анализ данных
DTSTART;TZID=Europe/Moscow:20270111T180000
DTEND;TZID=Europe/Moscow:20270111T193000
LOCATION:ИВЦ-126 (В-78)
END:VEVENT
BEGIN:VEVENT
UID:accounting-exam
SUMMARY:ЭКЗ Учётная деятельность
DTSTART;TZID=Europe/Moscow:20270115T090000
DTEND;TZID=Europe/Moscow:20270115T103000
LOCATION:А-17 (В-78)
END:VEVENT
BEGIN:VEVENT
UID:session-marker
SUMMARY:Сессия
DTSTART;VALUE=DATE:20270111
DTEND;VALUE=DATE:20270116
END:VEVENT
BEGIN:VEVENT
UID:bpm-credit
SUMMARY:ЗАЧ Моделирование бизнес-процессов
DTSTART;TZID=Europe/Moscow:20261226T124000
DTEND;TZID=Europe/Moscow:20261226T141000
LOCATION:А-18 (В-78)
END:VEVENT
BEGIN:VEVENT
UID:graded-credit
SUMMARY:ЗД Производственная практика
DTSTART;TZID=Europe/Moscow:20261228T090000
DTEND;TZID=Europe/Moscow:20261228T103000
LOCATION:А-19 (В-78)
END:VEVENT
BEGIN:VEVENT
UID:coding-day
SUMMARY:ПР ООАиП
DTSTART;TZID=Europe/Moscow:20261210T124000
DTEND;TZID=Europe/Moscow:20261210T141000
LOCATION:Б-404 (МП-1)
END:VEVENT
BEGIN:VEVENT
UID:economics-day
SUMMARY:ПР Экономика
DTSTART;TZID=Europe/Moscow:20261210T142000
DTEND;TZID=Europe/Moscow:20261210T155000
LOCATION:А-18 (В-78)
END:VEVENT
END:VCALENDAR
""".replace("\n", "\r\n").encode()


def user(content, **k):
    return {"role": "user", "content": content, **k}


def ask(client, headers, question, subject="", history=()):
    r = client.post("/api/v1/chat", headers=headers, json={
        "history": [*history, user(question)], "subject": subject,
    })
    assert r.status_code == 200, r.text
    return r.json()


@pytest.fixture
def no_model(monkeypatch):
    async def fail(*args, **kwargs):
        raise AssertionError("Справка не должна звать модель")
    monkeypatch.setattr(solver, "chat_with_reasoning", fail)


@pytest.fixture
def calendar(monkeypatch):
    async def raw(user_id):
        assert user_id == 222
        return ICS
    monkeypatch.setattr(parser, "raw_for_user", raw)

    real_answer = chat_schedule.answer
    async def frozen(user_id, history, subject):
        return await real_answer(user_id, history, subject, now=NOW)
    monkeypatch.setattr(chat_schedule, "answer", frozen)


@pytest.mark.parametrize(("question", "expected"), [
    ("Когда экзамен по анализу данных?", "11.01.2027, 18:00–19:30 МСК"),
    ("Покажи экзамен по анализу данных 11 января", "ИВЦ-126 (В-78)"),
    ("Когда первый экзамен?", "11.01.2027"),
    ("Когда следующий экзамен после 11 января?", "15.01.2027, 09:00"),
    ("Расписание на 2027-01-11", "Экзамен: Анализ данных"),
    ("Какие пары 10 декабря?", "Б-404 (МП-1)"),
    ("Во сколько зачёт 26.12?", "12:40"),
    ("Пары 12 января?", "пар нет"),
    ("Расписание на следующей неделе", "10.12.2026, 12:40"),
    ("Расписание с 10 по 12 декабря", "10.12.2026, 12:40"),
    ("Расписание на этой неделе", "с 30.11.2026 по 06.12.2026 пар нет"),
    ("Расписание с 12 по 10 декабря", "Проверь порядок дат"),
    ("Какое расписание на 30 февраля?", "Не получилось разобрать дату"),
])
def test_direct_schedule(db, monkeypatch, no_model, calendar, question, expected):
    client, headers = _client(monkeypatch)
    answer = ask(client, headers, question)
    assert expected in answer["content"], answer
    assert "Сессия" not in answer["content"]
    if "первый экзамен" in question:
        assert "15.01" not in answer["content"]
    if "после 11" in question:
        assert "11.01" not in answer["content"]


@pytest.mark.parametrize(("question", "subject", "expected", "forbidden"), [
    ("Когда ближайший зачёт?", "", ("26.12.2026, 12:40",), "28.12.2026"),
    ("Когда ближайший зачёт с оценкой?", "", ("28.12.2026, 09:00", "Зачёт с оценкой"), "26.12.2026"),
    ("Покажи зачёты с 26 по 28 декабря", "", ("26.12.2026, 12:40", "28.12.2026, 09:00"), "Сессия"),
    ("Покажи зачет с оценкой 26 декабря", "", ("нет событий этого типа",), "Моделирование"),
    ("Когда зачёт с оценкой по производственной практике 28 декабря?", "Моделирование бизнес-процессов",
     ("28.12.2026, 09:00", "А-19 (В-78)"), "Моделирование"),
    ("Когда зачёт с оценкой по моделированию бизнес-процессов?", "Производственная практика",
     ("нет событий этого типа (Моделирование бизнес-процессов)",), "28.12.2026, 09:00"),
])
def test_graded_credit_schedule_filters_kind_date_and_subject(db, monkeypatch, no_model, calendar,
                                                             question, subject, expected, forbidden):
    client, headers = _client(monkeypatch)
    content = ask(client, headers, question, subject)["content"]
    assert all(text in content for text in expected), content
    assert forbidden not in content


@pytest.mark.parametrize("subject", ["", "Экономика"])
def test_ordinary_schedule_scopes_explicit_course(db, monkeypatch, no_model, calendar, subject):
    client, headers = _client(monkeypatch)
    answer = ask(client, headers, "Какие пары по ООАиП 10 декабря?", subject)["content"]
    assert "ООАиП" in answer and "12:40" in answer
    assert "Экономика" not in answer and "14:20" not in answer
    unfiltered = ask(client, headers, "Какие пары 10 декабря?", subject)["content"]
    assert "ООАиП" in unfiltered and "Экономика" in unfiltered


def test_ordinary_schedule_when_requested_course_has_no_classes(db, monkeypatch, no_model, calendar):
    client, headers = _client(monkeypatch)
    answer = ask(client, headers, "Какие пары по экономике 26 декабря?", "Экономика")["content"]
    assert "пар нет (Экономика)" in answer
    assert "Моделирование бизнес-процессов" not in answer


def test_schedule_followup_does_not_fall_back_to_old_study_context(db, monkeypatch, no_model, calendar):
    client, headers = _client(monkeypatch)
    hist = [user("Дедлайны в октябре?"), {"role": "assistant", "content": "Были разные."},
            user("Какие пары 10 декабря?"), {"role": "assistant", "content": "Есть две пары."}]
    answer = ask(client, headers, "А где первая?", history=hist)
    assert "Б-404" in answer["content"] and "А-18" not in answer["content"]
    assert "октябр" not in answer["content"]


@pytest.mark.asyncio
async def test_exact_filename_and_missing_requirements_are_course_scoped(db, monkeypatch, no_model):
    from kapibara.core import config
    from kapibara.features.ai import quota
    monkeypatch.setattr(config, "AI_TRIAL_DAILY", 10)
    wrong = await db.add_file("Практика 6", "Производственная практика", "tg-else", "ПР6.pdf", 1,
                              category="practice")
    await db.add_file("Лекция 6", OOP, "tg-l6", "Лекция6.pdf", 1, category="lecture")
    client, headers = _client(monkeypatch)
    for prompt in ("Скинь ПР6.pdf", "Скинь практику 6", "Что нужно сделать в практической работе 6?"):
        answer = ask(client, headers, prompt, OOP)
        assert "files" not in answer, answer
        assert OOP in answer["content"] and "СДО" in answer["content"]
    assert ask(client, headers, "Скинь ПР6.pdf", "Производственная практика")["files"][0]["id"] == wrong
    exact = await db.add_file("Практика 6", OOP, "tg-oop", "ПР6.pdf", 1, category="practice")
    answer = ask(client, headers, "Скинь «ПР6.pdf» по ООАиП", OPD)
    assert answer["subject"] == OOP
    assert [(row["id"], row["file_name"]) for row in answer["files"]] == [(exact, "ПР6.pdf")]
    assert "files" not in ask(client, headers, "Скинь другой-ПР6.pdf", OOP)
    assert (await quota.today())[222] == 6  # действующий дневной учёт не меняем


@pytest.mark.asyncio
async def test_explicit_abbrev_and_full_case_override_old_selector(db, monkeypatch):
    for subject, n, material in [(OOP, 8, "IN_SCOPE: Queue FIFO."), (OOP, 2, "NOT_REQUESTED"),
                                   (OPD, 8, "WRONG_COURSE")]:
        title = f"Лекция {n}. Материал"
        fid = await db.add_file(title, subject, f"tg-{subject}-{n}", f"{n}.pdf", 1)
        await db.save_file_text(fid, material)
    seen = []
    async def fake(history, subject="", extra_system="", lectures=""):
        seen.append((subject, lectures))
        return {"content": "Queue разбирается в лекции [1].", "reasoning": ""}
    monkeypatch.setattr(solver, "chat_with_reasoning", fake)
    client, headers = _client(monkeypatch)
    for prompt in ("Объясни лекцию 8 ООАиП.", "Объясни 8 лекцию по объектно-ориентированному анализу и программированию."):
        answer = ask(client, headers, prompt, OPD)
        assert answer.get("subject") == OOP
        assert len(answer["sources"]) == 1
        subject, lectures = seen[-1]
        assert subject == OOP and "IN_SCOPE" in lectures
        assert "WRONG_COURSE" not in lectures and "NOT_REQUESTED" not in lectures
    answer = ask(client, headers, "Объясни лекцию 99 про капибар по ООАиП.", OOP)
    assert "не нашёл лекцию №99" in answer["content"] and "sources" not in answer
    assert len(seen) == 2


def test_picture_followup_acknowledges_history_without_reupload(db, monkeypatch):
    seen = []
    async def fake(history, subject="", extra_system="", lectures=""):
        seen.append((history, extra_system))
        return {"content": "На прошлом фото идентификатор QA-421.", "reasoning": ""}
    monkeypatch.setattr(solver, "chat_with_reasoning", fake)
    client, headers = _client(monkeypatch)
    hist = [user("Что на фото?", image_name="qa.png"), {"role": "assistant", "content": "QA-421, 17 + 26."}]
    assert "QA-421" in ask(client, headers, "Что за идентификатор?", history=hist)["content"]
    history, context = seen[0]
    assert "QA-421" in history[1]["content"] and "пиксели сейчас недоступны" in context
    assert "qa.png" not in context  # не повторяем имя вложения в системном промпте


def test_code_indices_are_not_sources():
    from webapp.routes.chat import cited
    assert cited("В лекции [2]. Код: `a[3]` и\n```java\nint x = a[5];\n```") == {2}


@pytest.mark.parametrize("question", ["Как устроен экзамен по анализу данных?",
                                     "Как будет проходить экзамен?",
                                     "Какие вопросы будут на экзамене?"])
@pytest.mark.asyncio
async def test_exam_format_question_is_not_a_schedule_lookup(question):
    assert await chat_schedule.answer(222, [user(question)], "", now=NOW) is None


@pytest.mark.asyncio
async def test_tomorrow_at_night_uses_moscow_calendar():
    # Вызов parse на отдельном helper проверяет календарное 00:01, не лекцию после сна.
    midnight = datetime(2026, 12, 9, 0, 1, tzinfo=TZ)
    assert chat_schedule._date_parts("Какие пары завтра?", midnight).isoformat() == "2026-12-10"
    assert chat_schedule._date_parts("Что завтра после сна?", midnight).isoformat() == "2026-12-09"


@pytest.mark.parametrize("question", [
    "Пришли ПР6.pdf по ООАиП",
    "ООАиП: пришли ПР6.pdf",
    "Пришли ПР6.pdf, предмет: ООАиП",
    "Пришли ПР6.pdf по ооаип",
])
@pytest.mark.asyncio
async def test_named_course_without_catalog_never_returns_same_filename_from_selector(db, monkeypatch, no_model, question):
    await db.add_file("Практика 6", OPD, "opd-same", "ПР6.pdf", 1, category="practice")
    async def subjects_from_schedule(**kwargs):
        return [OOP, OPD]
    monkeypatch.setattr(parser, "get_group_subjects", subjects_from_schedule)
    client, headers = _client(monkeypatch)
    answer = ask(client, headers, question, OPD)
    assert answer["subject"] == OOP and OOP in answer["content"] and "files" not in answer


@pytest.mark.parametrize("question", [
    "Пришли ПР6.pdf по ООАиП",
    "ООАиП: пришли ПР6.pdf",
    "Объясни лекцию 8 ООАиП",
])
@pytest.mark.asyncio
async def test_named_course_without_calendar_cannot_leak_another_courses_result(db, monkeypatch, no_model, question):
    await db.add_file("Практика 6", OPD, "opd-same", "ПР6.pdf", 1, category="practice")
    lecture = await db.add_file("Лекция 8. Риски", OPD, "opd-l8", "8.pdf", 1)
    await db.save_file_text(lecture, "НЕ ТОТ КУРС")
    # conftest.py: каталог предметов расписания пуст как при недоступности МИРЭА.
    client, headers = _client(monkeypatch)
    answer = ask(client, headers, question)
    assert "однозначно определить предмет" in answer["content"] and "files" not in answer and "sources" not in answer


@pytest.mark.parametrize("subject", ["", OPD], ids=["all", "old-selector"])
@pytest.mark.parametrize(("question", "filename"), [
    ("Пришли ПР6.pdf по математике", "ПР6.pdf"),
    ("Пришли по математике ПР6.pdf", "ПР6.pdf"),
    ("Анализ данных: пришли ПР6.pdf", "ПР6.pdf"),
    ("МБП: пришли ПР6.pdf", "ПР6.pdf"),
    ("Пришли ОПД.pdf по математике", "ОПД.pdf"),
])
@pytest.mark.asyncio
async def test_unresolved_file_qualifier_never_uses_selector_or_filename_to_guess(
    db, monkeypatch, no_model, question, filename, subject,
):
    file_id = await db.add_file("Материал", OPD, "opd-only", filename, 1, category="practice")
    await db.save_file_text(file_id, "Файл известен, но относится к другому курсу.")
    client, headers = _client(monkeypatch)
    answer = ask(client, headers, question, subject)
    assert "однозначно определить предмет" in answer["content"]
    assert not {"files", "sources", "subject", "choose"} & answer.keys()


@pytest.mark.parametrize(("question", "filename"), [
    ("Пришли ПР6.pdf", "ПР6.pdf"),
    ("Пришли, пожалуйста, PDF «Файл по математике.pdf» сюда", "Файл по математике.pdf"),
    ("Пришли материалы ПР6.pdf", "материалы ПР6.pdf"),
])
@pytest.mark.asyncio
async def test_unqualified_exact_filename_with_unique_match(db, monkeypatch, no_model, question, filename):
    item = await db.add_file("Материал", OPD, "opd-only", filename, 1, category="practice")
    if filename == "материалы ПР6.pdf":
        # Короткий суффикс — другой файл, а не повод переспросить о предмете.
        await db.add_file("Практика 6", OOP, "oop-short", "ПР6.pdf", 1, category="practice")
    async def no_calendar_needed(**kwargs):
        raise AssertionError("Точное имя без указания курса не требует запроса расписания")
    monkeypatch.setattr(parser, "get_group_subjects", no_calendar_needed)
    client, headers = _client(monkeypatch)
    assert [row["id"] for row in ask(client, headers, question)["files"]] == [item]


@pytest.mark.asyncio
async def test_unqualified_filename_preserves_ambiguity_selector_and_no_match(db, monkeypatch, no_model):
    for i, subject in enumerate([OPD, OOP]):
        await db.add_file("Практика 6", subject, f"same-{i}", "ПР6.pdf", 1, category="practice")
    client, headers = _client(monkeypatch)
    answer = ask(client, headers, "Пришли ПР6.pdf")
    assert set(answer["choose"]) == {OPD, OOP} and "files" not in answer
    assert {row["subject"] for row in ask(client, headers, "Пришли ПР6.pdf", OOP)["files"]} == {OOP}
    missing = ask(client, headers, "Пришли несуществующий.pdf")
    assert "Не нашёл этот файл" in missing["content"] and "files" not in missing and "choose" not in missing


def test_next_week_lists_both_classes(db, monkeypatch, no_model, calendar):
    client, headers = _client(monkeypatch)
    answer = ask(client, headers, "Расписание на следующей неделе")["content"]
    assert "12:40" in answer and "Б-404" in answer
    assert "14:20" in answer and "А-18" in answer
    next_lesson = ask(client, headers, "Когда следующая пара на следующей неделе?")["content"]
    assert "Б-404" in next_lesson and "А-18" not in next_lesson


@pytest.mark.parametrize("subject", ["", "Учётная деятельность"])
def test_named_exam_absent_on_requested_date(db, monkeypatch, no_model, calendar, subject):
    client, headers = _client(monkeypatch)
    missing = ask(client, headers, "Когда экзамен по анализу данных 15 января?", subject)["content"]
    assert "нет событий этого типа (Анализ данных)" in missing
    assert "Учётная деятельность" not in missing and "09:00" not in missing
    assert "Учётная деятельность" in ask(client, headers, "Когда экзамен 15 января?")["content"]
    assert "ИВЦ-126" in ask(client, headers, "Когда экзамен по анализу данных 11 января?", subject)["content"]
