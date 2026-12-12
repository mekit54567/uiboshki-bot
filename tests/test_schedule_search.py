"""
Поиск расписания преподавателя/группы/аудитории. Официальный поиск МИРЭА из-за
рубежа не отвечает (в проде /teacher Морозов ~40 с висел и отвечал «не
нашёл»), поэтому свой справочник (schedule_index) собирается с зеркала
english.mirea.ru по заголовку X-WR-CALNAME каждого ical. HTTP здесь —
httpx.MockTransport, база — настоящая SQLite (фикстура db).
"""
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import httpx
import pytest
from fastapi.testclient import TestClient

from kapibara.features.schedule import index as schedule_index
from tests.test_webapp_auth import _make_init_data

TZ = ZoneInfo("Europe/Moscow")

NAMES = {
    (2, 1): "Морозов А. В.", (2, 2): "Морозова Е. С.", (2, 3): "Шморозов И. И.",
    (2, 5): "Ёлкин П. П.", (1, 1): "УИБО-03-24", (1, 2): "УИБО-02-24", (3, 1): "А-18 (В-78)",
}


def _mirror(names=NAMES, fail_ids=()):
    calls = []

    def handler(request: httpx.Request):
        _, _, _, _, t, i = request.url.path.split("/")[-6:]
        key = (int(t), int(i))
        calls.append(key)
        if key in fail_ids:
            raise httpx.ConnectError("boom")
        if key not in names:
            return httpx.Response(404, text="<html>not found</html>")
        body = f"BEGIN:VCALENDAR\r\nVERSION:2.0\r\nX-WR-CALNAME:{names[key]}\r\nBEGIN:VTIMEZONE\r\n" + "X" * 3000
        return httpx.Response(200, content=body.encode())

    return httpx.AsyncClient(transport=httpx.MockTransport(handler)), calls


@pytest.mark.asyncio
async def test_fetch_title_reads_calname_and_404_is_none(db):
    client, _ = _mirror()
    async with client:
        assert await schedule_index.fetch_title(client, 2, 1) == "Морозов А. В."
        assert await schedule_index.fetch_title(client, 2, 999) is None


@pytest.mark.asyncio
async def test_build_index_stops_after_misses_and_search_works(db, monkeypatch):
    monkeypatch.setattr(schedule_index, "STOP_AFTER_MISSES", 20)
    client, calls = _mirror()
    async with client:
        await schedule_index.build_index(client)
    assert await schedule_index.is_ready()
    assert await schedule_index.count() == len(NAMES)
    # по каждому типу — не дальше «последний найденный + серия промахов + пачка»
    assert max(i for t, i in calls if t == 2) < 5 + 20 + schedule_index.CONCURRENCY * 5

    found = await schedule_index.search("морозов", (2,))
    assert [f["title"] for f in found] == ["Морозов А. В.", "Морозова Е. С.", "Шморозов И. И."]
    assert [f["title"] for f in await schedule_index.search("елкин")] == ["Ёлкин П. П."]  # ё = е
    assert [f["id"] for f in await schedule_index.search("уибо-03", (1,))] == [1]
    assert await schedule_index.search("100%_") == []  # спецсимволы LIKE не ломают запрос


@pytest.mark.asyncio
async def test_official_group_refresh_enables_search_and_selection(db, monkeypatch):
    import webapp.server as server

    year = datetime.now(TZ).year
    suffix = f"-{year % 100:02d}"
    name = f"БСБО-22{suffix}"
    group_id = 7689443
    group = {"scheduleTarget": 1, "id": group_id, "fullTitle": name}
    requests = []

    def handler(request):
        match = request.url.params["match"]
        token = request.url.params.get("pageToken")
        requests.append((match, token))
        assert request.url.params["limit"] == "100"
        if match != suffix:
            return httpx.Response(200, json={"data": []})
        if token is None:
            unrelated = [
                {"scheduleTarget": 3, "id": group_id, "fullTitle": name},
                {"scheduleTarget": 1, "id": 800001, "fullTitle": "БСБО-22-99"},
            ]
            return httpx.Response(200, json={"data": unrelated, "nextPageToken": "second"})
        assert token == "second"
        return httpx.Response(200, json={"data": [group], "nextPageToken": None})

    await schedule_index._set_state("built_at", str(int(datetime.now().timestamp())))
    await schedule_index._save([(2, 100, "Блеко В. В."), (1, 4928, "УИБО-03-24")])
    official = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    monkeypatch.setattr(schedule_index.httpx, "AsyncClient", lambda **kw: official)
    monkeypatch.setattr(schedule_index, "GROUP_PAGE_PAUSE", 0)
    await schedule_index.ensure_fresh()
    await schedule_index.ensure_fresh()

    assert requests == [(f"-{y % 100:02d}", None) for y in range(year - 6, year + 1)] + [(suffix, "second")]
    assert await schedule_index._get_state("official_groups_at")
    assert await schedule_index.get_title(3, group_id) is None
    assert await schedule_index.get_title(1, 800001) is None
    assert await schedule_index.get_title(1, 4928) == "УИБО-03-24"
    assert await schedule_index.get_title(2, 100) == "Блеко В. В."

    client = TestClient(server.app)
    headers = {"X-Telegram-Init-Data": _make_init_data()}
    picked = {"id": group_id, "name": name}
    assert client.get("/api/v1/groups/search", params={"q": "БСБО-22"}, headers=headers).json() == {"items": [picked]}
    assert client.get("/api/guest/search", params={"q": name, "type": 1}).json()["items"] == [
        {"id": group_id, "title": name, "type": 1}
    ]
    selected = client.post("/api/v1/me/group", json={"id": group_id}, headers=headers)
    assert selected.json() == {"group": {**picked, "own": False}}
    assert client.get("/api/v1/me", headers=headers).json()["group"] == selected.json()["group"]


@pytest.mark.parametrize("broken_page", ["repeat", "timeout"])
@pytest.mark.asyncio
async def test_unfinished_official_group_refresh_keeps_catalog(db, monkeypatch, broken_page):
    def handler(request):
        if request.url.params.get("pageToken") and broken_page == "timeout":
            raise httpx.ReadTimeout("страница недоступна")
        return httpx.Response(200, json={"data": [{"scheduleTarget": 1, "id": 7689443,
                                                   "fullTitle": f"БСБО-22{request.url.params['match']}"}],
                                         "nextPageToken": "second"})

    await schedule_index._set_state("built_at", str(int(datetime.now().timestamp())))
    await schedule_index._save([(1, 4928, "УИБО-03-24")], official_groups_at="1")
    official = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    monkeypatch.setattr(schedule_index.httpx, "AsyncClient", lambda **kw: official)
    monkeypatch.setattr(schedule_index, "GROUP_PAGE_PAUSE", 0)
    await schedule_index.ensure_fresh()

    assert await schedule_index.get_title(1, 4928) == "УИБО-03-24"
    assert await schedule_index.get_title(1, 7689443) is None
    assert await schedule_index._get_state("official_groups_at") == "1"


@pytest.mark.asyncio
async def test_interrupted_scan_resumes_where_it_stopped(db, monkeypatch):
    monkeypatch.setattr(schedule_index, "STOP_AFTER_MISSES", 20)
    monkeypatch.setattr(schedule_index.asyncio, "sleep", _no_sleep)
    client, _ = _mirror(fail_ids={(2, 30)})
    async with client:
        with pytest.raises(httpx.ConnectError):
            await schedule_index.build_index(client)
    assert not await schedule_index.is_ready()
    assert int(await schedule_index._get_state("next_id_1")) > 1  # группы уже пройдены

    client, calls = _mirror()
    async with client:
        await schedule_index.build_index(client)
    assert await schedule_index.is_ready()
    assert (1, 1) not in calls  # группы заново не обходились


async def _no_sleep(*_):
    return None


@pytest.mark.asyncio
async def test_search_targets_uses_index_and_reports_unavailable(db, monkeypatch):
    from kapibara.features.schedule import mirea_api as api

    async def official_down(*_):
        raise httpx.ConnectError("schedule-of.mirea.ru не отвечает")

    monkeypatch.setattr(api, "_official_search", official_down)
    with pytest.raises(api.SearchUnavailable):  # справочника ещё нет — не «не нашёл»
        await api.search_targets("Морозов", api.TARGET_TEACHER)

    await schedule_index._save([(2, 7, "Морозов А. В.")])
    assert await api.search_targets("Морозов", api.TARGET_TEACHER) == [
        {"id": 7, "fullTitle": "Морозов А. В.", "scheduleTarget": 2}
    ]
    await schedule_index._set_state("built_at", "1")
    assert await api.search_targets("Сидоров", api.TARGET_TEACHER) == []  # собран — честное «нет»


def _teacher_ical() -> bytes:
    day = (datetime.now(TZ) + timedelta(days=1)).strftime("%Y%m%d")
    return (
        "BEGIN:VCALENDAR\r\nVERSION:2.0\r\nX-WR-CALNAME:Блеко В. В.\r\n"
        "BEGIN:VEVENT\r\n"
        f"DTSTART;TZID=Europe/Moscow:{day}T124000\r\n"
        f"DTEND;TZID=Europe/Moscow:{day}T141000\r\n"
        "SUMMARY:ЛАБ Физика 1 п/г\r\nLOCATION:В-328 (В-78)\r\n"
        "DESCRIPTION:КСБО-11-26 1 п/г\\n\r\nUID:x1\r\n"
        "END:VEVENT\r\nEND:VCALENDAR\r\n"
    ).encode()


def test_teacher_schedule_shows_groups_and_real_pair_number():
    from kapibara.features.schedule.parser import format_target_schedule
    text = format_target_schedule(_teacher_ical(), 2)
    # 12:40 — это 3-я пара, хоть она у преподавателя в этот день и первая
    assert "3️⃣ 12:40–14:10 · Физика 1 п/г (лаб) · В-328 (В-78) · 👥 КСБО-11-26 1 п/г" in text
    assert format_target_schedule(b"BEGIN:VCALENDAR\r\nVERSION:2.0\r\nEND:VCALENDAR\r\n", 2) \
        == "Пар в ближайшие 14 дней нет."


@pytest.mark.asyncio
async def test_webapp_search_and_target_endpoints(db, monkeypatch):
    from kapibara.features.schedule import mirea_api as api
    import webapp.server as server

    await schedule_index._save([(2, 100, "Блеко В. В."), (1, 4928, "УИБО-03-24")])
    await schedule_index._set_state("built_at", "1")

    async def fake_ical(target_id, target_type):
        return _teacher_ical()

    monkeypatch.setattr(api, "fetch_ical", fake_ical)
    client = TestClient(server.app)
    headers = {"X-Telegram-Init-Data": _make_init_data()}

    resp = client.get("/api/search", params={"q": "блек"}, headers=headers)
    assert resp.json() == {"items": [{"type": 2, "id": 100, "title": "Блеко В. В."}], "ready": True}
    assert client.get("/api/search", params={"q": "блек", "type": 1}, headers=headers).json()["items"] == []
    assert client.get("/api/search", params={"q": "блек"}).status_code == 401

    resp = client.get("/api/target/2/100", headers=headers)
    data = resp.json()
    assert data["title"] == "Блеко В. В." and data["pinned"] is False
    assert len(data["weeks"]) == server.schedule.TARGET_WEEKS
    lessons = [l for w in data["weeks"] for d in w["days"] for l in d["lessons"]]
    # как на главной — карточкой: 3-я пара по звонку, лаба, у преподавателя — группа
    assert [(l["num"], l["start"], l["title"], l["kind"], l["room"], l["groups"]) for l in lessons] == [
        (3, "12:40", "Физика 1 п/г", "лабораторная", "В-328 (В-78)", "КСБО-11-26 1 п/г")]


@pytest.mark.asyncio
async def test_pins_are_per_user_and_limited(db):
    import webapp.server as server
    client = TestClient(server.app)
    me = {"X-Telegram-Init-Data": _make_init_data()}
    other = {"X-Telegram-Init-Data": _make_init_data(user={"id": 333, "first_name": "Bob"})}

    assert client.put("/api/pins/2/100", json={"title": "Блеко В. В."}, headers=me).json() == {"ok": True}
    assert client.put("/api/pins/1/4928", json={"title": "УИБО-03-24"}, headers=me).json() == {"ok": True}
    assert client.put("/api/pins/2/100", json={"title": "Блеко В. В."}, headers=me).json() == {"ok": True}  # повтор — не дубль
    assert client.get("/api/pins", headers=me).json()["items"] == [
        {"type": 1, "id": 4928, "title": "УИБО-03-24"}, {"type": 2, "id": 100, "title": "Блеко В. В."}]
    assert client.get("/api/pins", headers=other).json()["items"] == []        # у каждого свои
    assert client.put("/api/pins/9/1", json={"title": "x"}, headers=me).status_code == 400
    assert client.get("/api/pins").status_code == 401

    assert client.delete("/api/pins/1/4928", headers=me).json() == {"ok": True}
    assert [p["id"] for p in client.get("/api/pins", headers=me).json()["items"]] == [100]

    for i in range(db.MAX_PINS - 1):
        assert client.put(f"/api/pins/3/{i}", json={"title": f"А-{i}"}, headers=me).status_code == 200
    assert client.put("/api/pins/3/999", json={"title": "лишняя"}, headers=me).status_code == 400


@pytest.mark.asyncio
async def test_graduated_groups_hidden_and_newest_first(db, monkeypatch):
    # живой тест: по «БАСО» весь верх выдачи занимали БАСО-01-12…-17
    yy = datetime.now(TZ).year % 100
    await schedule_index._save([
        (1, 1, f"БАСО-01-{yy - 14:02d}"),
        (1, 2, f"БАСО-01-{yy - 5:02d}"),
        (1, 3, f"БАСО-01-{yy:02d}"),
        (1, 4, f"БАСО-02-{yy - 1:02d}"),
        (2, 5, "Басов И. И."),
    ])
    titles = [f["title"] for f in await schedule_index.search("басо")]
    assert titles[:3] == [f"БАСО-01-{yy:02d}", f"БАСО-02-{yy - 1:02d}", f"БАСО-01-{yy - 5:02d}"]
    assert f"БАСО-01-{yy - 14:02d}" not in titles
    assert "Басов И. И." in titles


@pytest.mark.asyncio
async def test_namesakes_get_hints_and_busy_one_first(monkeypatch):
    # Прод: «/teacher Морозов» — «Морозов В. А.» ×3, «Морозов Д. В.» ×3,
    # в справочнике только инициалы, выбрать нужного невозможно.
    from kapibara.features.schedule import mirea_api as api
    icals = {5: None, 6: _teacher_ical(), 7: b"BEGIN:VCALENDAR\r\nVERSION:2.0\r\nEND:VCALENDAR\r\n"}

    async def fake_ical(target_id, target_type):
        return icals.get(target_id)

    monkeypatch.setattr(api, "fetch_ical", fake_ical)
    res = await api.add_hints_for_namesakes([
        {"id": 1, "fullTitle": "Морозов А. А.", "scheduleTarget": 2},
        {"id": 7, "fullTitle": "Морозов В. А.", "scheduleTarget": 2},
        {"id": 6, "fullTitle": "Морозов В. А.", "scheduleTarget": 2},
        {"id": 5, "fullTitle": "Морозов В. А.", "scheduleTarget": 2},
        {"id": 9, "fullTitle": "Моро Б. Б.", "scheduleTarget": 2},
    ])
    assert [r["id"] for r in res] == [1, 6, 7, 5, 9]      # порядок выдачи сохранён, внутри — с парами первым
    assert res[1]["hint"] == "Физика 1 п/г"
    assert res[2]["hint"] == "нет пар в ближайшие 2 недели"
    assert "hint" not in res[0] and "hint" not in res[3]  # уникальное имя / ical недоступен


@pytest.mark.asyncio
async def test_target_own_group_falls_back_to_saved_copy(db, monkeypatch):
    """МИРЭА лежит: своя группа открывается из сохранённой копии с пометкой,
    чужая — 502 (экран с «Повторить»). Дизайн-ревью, п. 6."""
    from kapibara.core import config
    from kapibara.features.schedule import mirea_api as api
    from kapibara.features.schedule import parser as schedule_parser
    import webapp.server as server

    async def down(target_id, target_type):
        return None

    async def saved(force=False):
        return _teacher_ical()

    monkeypatch.setattr(api, "fetch_ical", down)
    monkeypatch.setattr(schedule_parser, "fetch_schedule_raw", saved)
    monkeypatch.setattr(schedule_parser, "stale_label", lambda: "1 окт, 14:20")
    monkeypatch.setattr(config, "ICAL_URL", "https://english.mirea.ru/schedule/api/ical/1/4928")
    client = TestClient(server.app)
    headers = {"X-Telegram-Init-Data": _make_init_data()}

    data = client.get("/api/target/1/4928", headers=headers).json()
    assert data["stale"] == "1 окт, 14:20" and len(data["weeks"]) == server.schedule.TARGET_WEEKS
    assert client.get("/api/target/1/4929", headers=headers).status_code == 502
    assert client.get("/api/target/2/4928", headers=headers).status_code == 502
