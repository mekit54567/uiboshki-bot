// «Сегодня» (app/lib/screens/today.dart): группа с неделей и погода одной
// строкой, капибара, приветствие по времени суток; ближайшая пара крупно —
// время, название, кабинет плашкой цвета предмета и «через»; во время пары —
// сколько до конца, полоска и где следующая. Ниже пары дня карточками и что
// горит по срокам. Время тикает раз в 30 секунд.
"use strict";

const ORDINAL = ["первая", "вторая", "третья", "четвёртая", "пятая", "шестая", "седьмая", "восьмая"];
function ordinal(i) { return ORDINAL[i] || `${i + 1}-я`; }
function poseAt(h) { return h >= 5 && h < 12 ? "morning" : h >= 12 && h < 17 ? "day" : h >= 17 && h < 23 ? "evening" : "night"; }
function greeting(h) { return { morning: "Доброе утро", day: "Добрый день", evening: "Добрый вечер" }[poseAt(h)] || "Доброй ночи"; }

const CAPY_LINES = {
  morning: ["Сначала кофе, потом пары", "Глаза открыты наполовину. Этого хватит", "Проснулась раньше будильника. Почти",
    "Кофе горячий, дедлайны пока холодные", "Утро начинается с кружки кофе, а не с\u00A0СДО", "Ещё глоток, и можно в метро",
    "Утро доброе, если пары не с девяти", "Капибара и кофе: лучший старт дня", "Сделай вид, что ты жаворонок"],
  day: ["Пишу лабу. Не отвлекай, пожалуйста", "Ctrl+S каждые пять минут", "Капибара в потоке",
    "Ещё одна вкладка, и точно всё пойму", "Обед был? Если нет, иди поешь", "Компилируется… можно моргнуть"],
  evening: ["Вечер. Лампа горит, дела тают", "Ещё одна глава, и спать", "Читаю лекцию, которую проспала",
    "Тёплый свет и ни одного дедлайна. Мечта", "Пары кончились, учёба нет", "Сегодня ты молодец. Даже если нет"],
  night: ["Тсс, капибара спит", "Zzz… дедлайны подождут до утра", "Спит и видит зачёт автоматом",
    "Сон тоже подготовка к экзамену", "Пять минут… ещё пять минут…", "Снится, что СДО не упал", "Мяч мягкий, сон крепкий"],
};
const MOMENT_LINES = { dayOver: "На сегодня всё. Свобода", weekOver: "Неделя закончилась, а капибара нет",
  dayOff: "Выходной. Отдыхаю и тебе советую", rain: "Зонт не забудь" };

/** Погода из /api/today для шапки: температура и коротко небо (weatherBrief). */
function weatherBrief(raw) {
  const full = String(raw || "").replace(/[^\p{L}\p{N}\s°+\-−.,:·]/gu, "").replace(/\s+/g, " ").trim();
  if (!full) return null;
  const parts = full.split(" · ")[0].split(",").map((x) => x.trim()).filter(Boolean);
  if (!parts.length) return null;
  return { temp: parts[0], sky: parts.length > 1 ? shortSky(parts[1]) : "", full };
}
function weatherDetails(raw) {
  const w = weatherBrief(raw);
  if (!w) return null;
  const halves = w.full.split(" · ");
  let desc = "", feels = "";
  for (const x of halves[0].split(",").slice(1)) {
    const v = x.trim();
    if (v.startsWith("ощущается")) feels = v;
    else if (!desc && v) desc = v[0].toUpperCase() + v.slice(1);
  }
  return { temp: w.temp, desc, feels, advice: halves.slice(1).join(" · ").trim() };
}
function shortSky(desc) {
  const x = desc.toLowerCase().trim();
  for (const [k, s] of [["гроза", "гроза"], ["ливень", "ливень"], ["снег", "снег"], ["дожд", "дождь"], ["морось", "морось"],
    ["туман", "туман"], ["пасмурно", "пасмурно"], ["облачн", "облачно"], ["ясно", "ясно"]]) if (x.includes(k)) return s;
  return x.split(" ").pop();
}
// ── Пустой день и сбой нового вида (шаг 8; today.dart: freeDayText, savedScheduleText) ──
const TD_IN = ["в\u00A0понедельник", "во\u00A0вторник", "в\u00A0среду", "в\u00A0четверг", "в\u00A0пятницу", "в\u00A0субботу", "в\u00A0воскресенье"];
/** «Завтра первая пара в 10:40.» / «Завтра тоже свободно. Ближайшая пара во вторник в 10:40.» */
function tdFreeText(today, tf, next) {
  if (tf) return `Завтра первая пара в\u00A0${tf.start}.`;
  if (!next) return "Завтра тоже свободно.";
  const days = Math.round((Date.parse(next.day + "T12:00:00Z") - Date.parse(today + "T12:00:00Z")) / 864e5);
  const wd = (new Date(next.day + "T12:00:00Z").getUTCDay() + 6) % 7;
  const when = days < 7 ? TD_IN[wd] : `${+next.day.slice(8)} ${MONTHS[+next.day.slice(5, 7) - 1]}`;
  return `Завтра тоже свободно. Ближайшая пара ${when} в\u00A0${next.start}.`;
}
/** Плашка сбоя по метке сервера «07:30» / «1 окт, 14:20». */
function tdSavedText(label) {
  const i = label.indexOf(", ");
  const when = i < 0 ? `сегодня в ${label}` : `${label.slice(0, i)} в ${label.slice(i + 2)}`;
  return `Показываю расписание, сохранённое ${when}. Попробую снова через\u00A0минуту.`;
}
/** Ближайший день с парами после завтра: эта неделя, не нашлось — следующая. */
async function tdNextDay(extra, days, today) {
  const after = addDays(today, 1);
  const pick = (ds) => { for (const d of ds || []) if (d && String(d.date) > after && (d.dots || []).length) return String(d.date); return null; };
  let date = pick(days);
  if (!date) {
    const nw = await extra(`/week?start=${addDays(mondayOf(), 7)}`);
    date = pick(nw && Array.isArray(nw.days) ? nw.days : null);
  }
  if (!date) return null;
  const d = await extra(`/day?date=${date}`);
  const ls = d && Array.isArray(d.lessons) ? d.lessons : [];
  return ls.length && ls[0] && ls[0].start ? { day: date, start: String(ls[0].start) } : null;
}

function rainy(raw) { const w = weatherBrief(raw); return !!w && ["дождь", "ливень", "морось", "гроза"].includes(w.sky); }

Screens.today = {
  mount(body, screen) {
    let data = null, lessons = [], wxOpen = false, pastOpen = false, capyN = 0, taps = 0, tapTimer = 0;
    const load = async (fromCache = false) => {
      let cachedToday = fromCache;
      const get = fromCache ? (p) => Promise.resolve(Api.cached(p)) : (p) => Api.get(p, () => {
        if (p === "/today") cachedToday = true;
      });
      const extra = (p) => get(p).catch(() => null);
      const today = isoDay();
      const [summary, me, week, tomorrow] = await Promise.all([get("/today"), extra("/me"), extra(`/week?start=${mondayOf()}`),
        extra(`/day?date=${addDays(today, 1)}`)]);
      if (!summary) return null;
      let j = summary;
      if (cachedToday && j.date && j.date !== today) {
        // После полуночи /today ещё вчерашний. Берём день из запаса «Недели».
        const day = Api.cached(`/day?date=${today}`);
        if (!day || !Array.isArray(day.lessons) || (day.date && day.date !== today)) {
          if (fromCache) return null;
          throw new ApiError("Расписание на сегодня ещё не загружено. Нужен интернет.");
        }
        j = { ...day, deadlines: summary.deadlines, tomorrow_first: tomorrow?.lessons?.[0] };
      }
      const days = week && Array.isArray(week.days) ? week.days : null;
      const tmr = tomorrow && Array.isArray(tomorrow.lessons) ? tomorrow.lessons : [];
      // старый сервер этих полей не знает — расписание считаем живым
      const scheduleOk = j.schedule_ok !== false;
      const next = Theme.fresh && !(j.lessons || []).length && !tmr.length && scheduleOk ? await tdNextDay(extra, days, today) : null;
      return {
        today,
        lessons: (j.lessons || []).map(lessonOf),
        cancelled: (j.cancelled || []).map(lessonOf),
        tf: j.tomorrow_first ? lessonOf(j.tomorrow_first) : null,
        soon: ((j.deadlines && j.deadlines.soon) || []).filter((d) => d.due_date >= today),
        weather: String(j.weather || ""),
        name: String((me && me.first_name) || "").trim(),
        group: me && me.group ? String(me.group.name || "") : "",
        week: week && Number.isInteger(week.week) ? week.week : null,
        more: days && days.length ? days.some((d) => d.date > today && (d.dots || []).length) : null,
        tomorrow: tmr.map(lessonOf),
        scheduleOk,
        savedAt: typeof j.stale === "string" && j.stale ? j.stale : null,
        next,
        inbox: Number.isInteger(j.inbox_unread) ? j.inbox_unread : null,   // старый сервер ленты не знает — без колокольчика
      };
    };

    const draw = () => {
      if (!data) return;
      if (data.today !== isoDay()) { data = null; body.innerHTML = spinner(); refresh(); return; }
      const t = now(), h = msk(t).h, L = data.lessons;
      let current = null, next = null;
      for (const l of L) {
        if (!l.startAt || !l.endAt) continue;
        if (t >= l.startAt && t < l.endAt) current = l;
        if (!next && t < l.startAt) next = l;
      }
      if (Theme.fresh) { drawFresh(t, h, L, current, next); return; }
      const shown = Theme.design2 && data.cancelled.length ? [...L, ...data.cancelled].sort((a, b) => a.start.localeCompare(b.start)) : L;
      const hello = data.name ? `${greeting(h)},\n${data.name}` : greeting(h);
      lessons = [];
      const key = (l) => { lessons.push(l); return lessons.length - 1; };
      let title, focus = "", note = "";
      if (!L.length) {
        title = hello;
        const tf = data.tf;
        note = notice("Сегодня пар нет", !tf ? "Завтра тоже свободно." : !data.tomorrow.length ? `Завтра первая — ${tf.start}, ${tf.title}.` : `Завтра первая — в ${tf.start}.`, { pose: "joy" });
      } else if (current) {
        title = `Идёт ${ordinal(L.indexOf(current))} пара`;
        focus = liveFocus(current, next, t, key);
      } else if (next) {
        const i = L.indexOf(next);
        title = i === 0 ? hello : "Перемена";
        focus = nextFocus(`${ordinal(i)} пара в`, next, i > 0 ? L[i - 1] : null, t, key);
      } else {
        title = hello;
        if (data.tf) focus = nextFocus("завтра первая пара в", data.tf, null, t, key);
        else note = notice("Пары закончились", "Завтра свободно.", { pose: "joy" });
      }
      const free = !L.length || (!current && !next);
      const rest = free ? data.tomorrow : []; // все завтрашние, и первая тоже (Никита 11.11)
      const look = Theme.design2 ? Look.load() : Look.classic;
      let list = "";
      if (L.length) {
        list += section(`сегодня · ${L.length} ${plural(L.length, "пара", "пары", "пар")}`);
        if (look.day === "rows") {
          const base = lessons.length;
          shown.forEach((l) => key(l));
          list += `<div class="hx" style="margin-bottom:var(--s)">${lessonList(shown, t, { keyBase: base })}</div>`;
        } else list += shown.map((l) => `<div class="hx" style="margin-bottom:var(--s)">${lessonCard(l, t, l.cancelled ? undefined : key(l))}</div>`).join("");
      }
      if (rest.length) {
        list += section(`завтра · ${rest.length} ${plural(rest.length, "пара", "пары", "пар")}`);
        list += rest.map((l) => `<div class="hx" style="margin-bottom:var(--s)">${lessonCard(l, t, key(l))}</div>`).join("");
      }
      const active = data.soon.filter((d) => dueOf(d) > t);
      if (active.length) {
        list += section(active.some((d) => dueOf(d) - t < 3 * 864e5) ? "горит" : "сдать");
        list += `<div class="hx">${soonList(active, t)}</div>`;
      } else if (free) {
        list += section("сдать") + `<div class="hx"><div class="tile row" style="gap:var(--s)">${icon("task_alt", "", "font-size:17px;color:var(--ok)")}
          <span class="bd mut grow" style="--sz:14px">Открытых сроков нет</span></div></div>`;
      }
      const moments = [];
      const awake = poseAt(h) !== "night";
      if (!L.length) moments.push("dayOff");
      else if (awake && !current && !next) moments.push(data.more === false ? "weekOver" : "dayOver");
      if (awake && rainy(data.weather)) moments.push("rain");
      screen.capyLines = [...moments.map((m) => MOMENT_LINES[m]), ...CAPY_LINES[poseAt(h)]];
      body.innerHTML = top() + `<div class="td-head"><div class="ttl td-title${title.includes("\n") ? "" : " one"}" style="--sz:30px">${esc(title)}</div>
        <button class="td-capy" data-act="capy" aria-label="Капибара">${capy(poseAt(h), 62)}</button></div>
        ${focus ? `<div class="td-focus">${focus}</div>` : ""}${note ? `<div style="height:var(--m)"></div>${note}` : ""}
        ${list}<div class="pad-bottom"></div>`;
      fitTitle();
    };

    // Новый дизайн (брендбук v1, макет С1, Никита 11.11; today_fresh.dart):
    // заголовок и одна большая цифра, карточка пары с «что дальше», «Важно
    // сегодня» — сроки ближайших суток с кнопкой, остальные пары строками.
    // Пары кончились — цифра до ближайшего срока, завтра раскрыто, прошедшее свёрнуто.
    const drawFresh = (t, h, L, current, next) => {
      lessons = [];
      const key = (l) => { lessons.push(l); return lessons.length - 1; };
      const free = !L.length || (!current && !next);
      const active = data.soon.filter((d) => dueOf(d) > t);
      const hot = active.filter((d) => dueOf(d) - t < 864e5), later = active.filter((d) => !hot.includes(d));
      const focusL = current || next;
      const label = (x) => `<div class="bd mut" style="--sz:13px;margin-bottom:2px">${esc(x)}</div>`;
      const unit = (x) => `<span class="bd b6 mut" style="--sz:18px;margin:0 6px">${x}</span>`;
      const count = (m, color = "var(--text)") => {
        const big = (x) => `<span class="num" style="--sz:52px;color:${color}">${x}</span>`;
        return `<div style="display:flex;align-items:baseline" aria-label="${spanText(m)}">${
          m >= 60 ? big(Math.floor(m / 60)) + unit("ч") + big(String(m % 60).padStart(2, "0")) + unit("мин") : big(m) + unit("мин")}</div>`;
      };
      let title, hero;
      if (current) {
        title = `Идёт ${ordinal(L.indexOf(current))} пара`;
        const live = liveAt(current, t), from = live ? live.start : current.startAt, till = live ? live.end : current.endAt;
        const total = till - from, passed = Math.max(0, Math.min(total, t - from));
        hero = label(!live || live.of === 1 ? "до конца" : live.pause ? `перемена · до ${live.index}-й пары из ${live.of}` : `до конца пары · ${live.index} из ${live.of}`)
          + count(minutesTo(t, till))
          + `<div class="progress" style="height:6px;margin-top:var(--m);--c:var(--ok)"><i style="width:${total ? (passed / total) * 100 : 0}%"></i></div>`;
      } else if (next) {
        const i = L.indexOf(next);
        title = i === 0 ? (data.name ? `${greeting(h)},\n${data.name}` : greeting(h)) : "Перемена";
        hero = label(`${ordinal(i)} пара через`) + count(minutesTo(t, next.startAt));
      } else if (!L.length && !data.scheduleOk) {
        title = "Расписания пока нет";   // пар не видно, потому что сайт молчит, — не «свободно»
        hero = "";
      } else {
        title = L.length ? "Пары закончились" : "Сегодня пар нет";
        if (hot.length) hero = label("до срока") + count(minutesTo(t, dueOf(hot[0])), "var(--accent)");
        else if (data.tf) hero = label("завтра первая пара в") + `<div class="num" style="--sz:52px">${esc(data.tf.start)}</div>`;
        else hero = `<div class="bd mut" style="--sz:15px">Завтра тоже свободно.</div>`;
      }
      // под идущей парой — что дальше; под следующей — переход в другой корпус
      let after = "", warn = false;
      if (current) {
        const n = next;
        if (!n) after = `Последняя на сегодня, конец в ${current.end}`;
        else {
          const fromC = campusOf(current.room), toC = campusOf(n.room), known = fromC && toC, room = splitRoom(n.room).code;
          if (room && room === splitRoom(current.room).code) after = `Дальше в ${n.start} тот же кабинет, никуда не идти`;
          else if (known && fromC !== toC) { after = `Дальше в ${n.start} другой корпус: ${toC}`; warn = true; }
          else after = `Дальше в ${n.start}: ${room || n.title}${known ? ", тот же корпус" : ""}`;
        }
      } else if (next) {
        const i = L.indexOf(next), prev = i > 0 ? L[i - 1] : null;
        const fromC = prev ? campusOf(prev.room) : "", toC = campusOf(next.room);
        if (fromC && toC && fromC !== toC) {
          after = `Другой корпус: ${toC}, на переход ${prev.endAt && next.startAt ? Math.round((next.startAt - prev.endAt) / 60000) : 0} мин`; warn = true;
        }
      }
      const nowCard = (l) => {
        // инициалы не отрываются от фамилии (как today_fresh.dart)
        const sub = [lessonKindLabel(l.kind), (l.teacher || "").replace(/ (?=[А-ЯЁ]\.)/g, "\u00A0")].filter(Boolean).join(" · ");
        const room = l.roomWas ? roomWas(l) : l.room ? roomPill(l.room, ink(l.title), 15, true) : "";
        return `<button class="tile tf-now${current ? " live" : ""}" data-act="lesson" data-k="${key(l)}">
          <div class="row" style="align-items:flex-start;gap:0">
            <div style="width:52px;flex:none"><div class="bd b7" style="--sz:16px">${esc(l.start)}</div><div class="bd mut" style="--sz:12px">${esc(l.end)}</div></div>
            <div class="grow"><div class="nm" style="--sz:16px">${esc(l.title)}</div>${lessonLocal(l)}${sub ? `<div class="bd mut" style="--sz:13px;margin-top:3px">${esc(sub)}</div>` : ""}</div>
            ${room ? `<div style="margin-left:var(--s);flex:none">${room}</div>` : ""}</div>
          ${after ? `<div class="bd" style="--sz:13px;margin-top:var(--s);${warn ? "color:var(--warn);font-weight:700" : "color:var(--muted)"}">${esc(after)}</div>` : ""}</button>`;
      };
      const hotCard = (d) => {
        const due = dueOf(d), today = d.due_date === isoDay(t), time = (d.due_time || "23:59") + campusSuffix(due);
        return `<button class="tile tf-hot row" data-act="dl" style="margin-bottom:var(--s)">
          <div class="grow"><div class="nm clamp2" style="--sz:15px">${esc(d.subject)}</div>
            <div class="bd b6" style="--sz:13px;color:var(--danger);margin-top:3px">${esc(today ? "сдать до " + time : "сдать завтра до " + time)} · <span style="display:inline-block">${esc(leftText(due - t))}</span></div></div>
          <span class="tf-btn">${d.can_submit ? "Сдать" : "Открыть"}</span></button>`;
      };
      const rows = (items) => { const base = lessons.length; items.forEach((l) => key(l)); return `<div class="hx">${lessonList(items, t, { keyBase: base })}</div>`; };
      const ahead = [...L.filter((l) => l !== focusL && l.endAt && t < l.endAt), ...data.cancelled.filter((l) => !l.endAt || t < l.endAt)]
        .sort((a, b) => a.start.localeCompare(b.start));
      const past = L.filter((l) => l.endAt && t >= l.endAt), nAhead = ahead.filter((l) => !l.cancelled).length;
      const rest = free ? data.tomorrow : [];
      const pairs = (n) => `${n} ${plural(n, "пара", "пары", "пар")}`;
      let list = "";
      if (focusL) list += `<div class="hx" style="margin-top:var(--m)">${nowCard(focusL)}</div>`;
      if (hot.length) list += section("важно сегодня") + `<div class="hx">${hot.map(hotCard).join("")}</div>`;
      if (ahead.length) list += section(`${focusL ? "ещё сегодня" : "сегодня"} · ${pairs(nAhead)}`) + rows(ahead);
      if (rest.length) list += section(`завтра · ${pairs(rest.length)}`) + rows(rest);
      if (later.length) list += section("сдать") + `<div class="hx">${soonList(later, t)}</div>`;
      else if (free && !hot.length) list += section("сдать") + `<div class="hx"><div class="tile row" style="gap:var(--s)">${icon("task_alt", "", "font-size:17px;color:var(--ok)")}
          <span class="bd mut grow" style="--sz:14px">Открытых сроков нет</span></div></div>`;
      if (past.length) list += `<div class="hx" style="margin-top:var(--xl)"><button class="tile row tf-past" data-act="past" aria-expanded="${pastOpen}">
          <span class="bd b6 mut grow" style="--sz:14px">Сегодня было · ${pairs(past.length)}</span>${icon(pastOpen ? "expand_less" : "expand_more", "", "font-size:20px;color:var(--muted)")}</button></div>`
        + (pastOpen ? `<div style="height:var(--s)"></div>${rows(past)}` : "");
      const moments = [], awake = poseAt(h) !== "night";
      if (!L.length) moments.push("dayOff");
      else if (awake && !current && !next) moments.push(data.more === false ? "weekOver" : "dayOver");
      if (awake && rainy(data.weather)) moments.push("rain");
      screen.capyLines = [...moments.map((m) => MOMENT_LINES[m]), ...CAPY_LINES[poseAt(h)]];
      // сбой: плашка сверху, капибара грустит в ней — одна на экран
      const down = !data.scheduleOk ? "Расписание сейчас не загрузить, а сохранённого нет. Попробую снова через\u00A0минуту."
        : data.savedAt ? tdSavedText(data.savedAt) : "";
      const banner = down ? `<div class="tile td-down" id="today-down">${capy("sad", 56)}<div class="grow">
          <div class="bd b7" style="--sz:15px">МИРЭА не отвечает</div><div class="bd mut" style="--sz:13px;margin-top:2px">${esc(down)}</div></div></div>` : "";
      // пар нет весь день: капибара крупно, ниже — что ждёт и завтрашние пары
      if (!L.length && data.scheduleOk) {
        let free = top() + banner + freshEmpty("joy", "Сегодня пар нет", tdFreeText(isoDay(t), data.tf, data.next), { capy: !banner, id: "today-free" });
        if (active.length) free += section("но кое-что ждёт") + (hot.length ? `<div class="hx">${hot.map(hotCard).join("")}</div>` : "")
          + (later.length ? `<div class="hx">${soonList(later, t)}</div>` : "");
        if (ahead.length) free += section(`отменили · ${pairs(ahead.length)}`) + rows(ahead);
        if (rest.length) free += section(`завтра · ${pairs(rest.length)}`) + rows(rest);
        body.innerHTML = free + '<div class="pad-bottom"></div>';
        return;
      }
      body.innerHTML = top() + banner + `<div class="td-head" style="align-items:flex-start"><div class="grow" style="min-width:0">
          <div class="ttl td-title${title.includes("\n") ? "" : " one"}" style="--sz:30px">${esc(title)}</div><div style="height:var(--m)"></div>${hero}</div>
        ${banner ? "" : `<button class="td-capy" data-act="capy" aria-label="Капибара">${capy(poseAt(h), 62)}</button>`}</div>
        ${list}<div class="pad-bottom"></div>`;
      fitTitle();
    };

    // «Идёт первая пара», «Перемена» — одной строкой, на узком экране мельче
    const fitTitle = () => {
      const el = body.querySelector(".td-title.one");
      if (!el) return;
      let sz = 30;
      while (el.scrollWidth > el.clientWidth && sz > 18) { sz -= 1; el.style.setProperty("--sz", sz + "px"); }
    };

    const top = () => {
      const w = weatherBrief(data.weather), d = weatherDetails(data.weather);
      const head = [data.group, data.week != null ? `${data.week} неделя` : ""].filter(Boolean).join(" · ");
      let chips = head ? `<span class="td-chip">${esc(head)}</span>` : "";
      if (w) chips += `<button class="td-chip" data-act="wx" aria-label="${esc(wxOpen ? "Свернуть погоду" : "Погода: " + w.full)}">${esc(w.sky ? `${w.temp} ${w.sky}` : w.temp)}</button>`;
      const card = wxOpen && d ? `<button class="td-wx" data-act="wx"><div class="row"><span class="num" style="--sz:40px">${esc(d.temp)}</span>
        <div class="grow">${d.desc ? `<div class="bd b6" style="--sz:15px">${esc(d.desc)}</div>` : ""}${d.feels ? `<div class="bd mut" style="--sz:13px">${esc(d.feels)}</div>` : ""}</div></div>
        ${d.advice ? `<span class="td-advice">${icon("checkroom", "", "font-size:15px")}<span>${esc(d.advice)}</span></span>` : ""}</button>` : "";
      // колокольчик — лента уведомлений (notify_fresh.dart: InboxBell)
      const bell = Theme.fresh && data.inbox != null ? `<button class="td-bell" data-act="inbox" id="today-bell"
        aria-label="${data.inbox > 0 ? `Уведомления, новых: ${data.inbox}` : "Уведомления"}">${icon("notifications_none")}${data.inbox > 0 ? '<i class="td-bell-dot"></i>' : ""}</button>` : "";
      // под шапкой — опрос «какая тёмная лучше» (шаг 9), если пора; и в «Классике»
      return `<div class="td-top">${chips}${bell}${card}</div>${campusClocks()}` + (window.darkAskCard ? darkAskCard() : "");
    };

    const nameRow = (l, key) => {
      const label = assessmentLabel(l.kind);
      return `<button class="nm" style="--sz:18px;display:block;text-align:left" data-act="lesson" data-k="${key(l)}">${esc(l.title)}</button>
        ${label ? `<div class="bd mut" style="--sz:13px;margin-top:4px">${esc(label)}</div>` : ""}`;
    };
    const roomTile = (l, key) => {
      const r = splitRoom(l.room), c = ink(l.title);
      const fg = Theme.darkInk ? "#fff" : `color-mix(in srgb, ${c}, #000 82%)`;
      return `<button class="td-box room" style="background:${c};color:${fg}" data-act="lesson" data-k="${key(l)}">
        <div class="bd" style="--sz:12px;opacity:.75">${r.code.includes(",") ? "кабинеты" : "кабинет"}</div>
        <div class="bd td-fit" style="--sz:21px;font-weight:800;margin-top:2px">${esc(r.code || l.room)}</div>
        ${r.campus ? `<div class="bd b6" style="--sz:12px;margin-top:2px">корпус ${esc(r.campus)}</div>` : ""}</button>`;
    };
    const infoTile = (label, value, { sub = "", subColor = "", fit = true, act = "" } = {}) =>
      `<button class="td-box"${act}><div class="bd mut" style="--sz:12px">${esc(label)}</div>
        <div class="bd ${fit ? "td-fit" : "clamp2"}" style="--sz:${fit ? 21 : 16}px;font-weight:800;margin-top:2px">${esc(value)}</div>
        ${sub ? `<div class="bd clamp2" style="--sz:12px;margin-top:2px;${subColor ? `color:${subColor};font-weight:700` : "color:var(--muted)"}">${esc(sub)}</div>` : ""}</button>`;

    const nextFocus = (label, l, prev, at, key) => {
      const from = prev ? campusOf(prev.room) : "", to = campusOf(l.room);
      const moving = from && to && from !== to;
      const gap = prev && prev.endAt && l.startAt ? Math.round((l.startAt - prev.endAt) / 60000) : 0;
      const tiles = [];
      if (l.room) tiles.push(roomTile(l, key));
      if (l.startAt) tiles.push(infoTile("через", spanText(minutesTo(at, l.startAt)), { sub: l.teacher, act: ` data-act="lesson" data-k="${key(l)}"` }));
      else if (l.teacher) tiles.push(infoTile("ведёт", l.teacher, { fit: false, act: ` data-act="lesson" data-k="${key(l)}"` }));
      return `<div class="bd mut" style="--sz:13px">${esc(label)}</div>
        <div class="num" style="--sz:52px;margin-top:4px">${esc(l.start)}</div>${lessonLocal(l)}
        <div style="height:var(--s)"></div>${nameRow(l, key)}<div style="height:var(--m)"></div>
        <div class="td-tiles">${tiles.join("")}</div>
        ${moving ? `<div class="row" style="gap:4px;margin-top:var(--s);color:var(--warn)">${icon("directions_walk", "", "font-size:16px")}
          <span class="bd b6" style="--sz:13px">Другой корпус — ${esc(to)}, на переход ${gap} мин</span></div>` : ""}`;
    };

    const liveFocus = (l, n, at, key) => {
      const c = ink(l.title), live = liveAt(l, at);
      const from = live ? live.start : l.startAt, till = live ? live.end : l.endAt;
      const total = till - from, passed = Math.max(0, Math.min(total, at - from));
      const label = !live || live.of === 1 ? "до конца" : live.pause ? `перемена · до ${live.index}-й пары из ${live.of}` : `до конца пары · ${live.index} из ${live.of}`;
      let after;
      if (n) {
        const fromC = campusOf(l.room), toC = campusOf(n.room), known = fromC && toC, moving = known && fromC !== toC;
        const room = splitRoom(n.room).code, stay = room && room === splitRoom(l.room).code;
        after = infoTile(`дальше в ${n.start}`, room || n.title, { fit: !!room,
          sub: stay ? "тот же кабинет, никуда не идти" : moving ? `другой корпус, ${toC}` : known ? "тот же корпус" : room ? n.title : n.kind,
          subColor: moving ? "var(--warn)" : "", act: ` data-act="lesson" data-k="${key(n)}"` });
      } else after = infoTile("конец в", l.end, { sub: "последняя на сегодня", act: ` data-act="lesson" data-k="${key(l)}"` });
      const m = minutesTo(at, till);
      const unit = (t) => `<span class="bd b6 mut" style="--sz:18px;margin:0 6px">${t}</span>`;
      const big = (t) => `<span class="num" style="--sz:52px;color:${c}">${t}</span>`;
      const count = m >= 60 ? big(Math.floor(m / 60)) + unit("ч") + big(String(m % 60).padStart(2, "0")) + unit("мин") : big(m) + unit("мин");
      return `<div class="bd mut" style="--sz:13px">${esc(label)}</div>
        <div style="margin-top:4px;display:flex;align-items:baseline" aria-label="до конца ${spanText(m)}">${count}</div>
        <div class="progress" style="height:6px;margin-top:var(--m);--c:${c}"><i style="width:${total ? (passed / total) * 100 : 0}%"></i></div>
        <div style="height:var(--m)"></div>${nameRow(l, key)}<div style="height:var(--m)"></div>
        <div class="td-tiles">${l.room ? roomTile(l, key) : ""}${after}</div>`;
    };

    const soonList = (items, at) => `<div class="tile p0">${items.map((d, i) => {
      const left = dueOf(d) - at, hot = left < 864e5;
      return `${i ? '<div class="divider"></div>' : ""}<div class="row" style="gap:var(--s);padding:11px var(--l)">
        ${icon("local_fire_department", "o", `font-size:17px;color:${hot ? "var(--danger)" : "var(--warn)"}`)}
        <span class="bd b6 grow" style="--sz:14px">${esc(d.subject)}</span>
        <span class="bd b6" style="--sz:12.5px;color:${hot ? "var(--danger)" : "var(--muted)"}">${esc(leftText(left))}</span></div>`;
    }).join("")}</div>`;

    on(body, {
      wx() { tick(); wxOpen = !wxOpen; draw(); },
      inbox() { tick(); window.openInbox(() => refresh()); },   // вернулся — точка гаснет
      dark(b) { window.darkAnswer(b.dataset.v); },              // ответ на опрос о тёмной
      dl() { tick(); Tabs.show(2); },                       // срок из «Важно сегодня» — на вкладку «Сдать»
      past() { tick(); pastOpen = !pastOpen; draw(); },
      lesson(b) { const l = lessons[+b.dataset.k]; if (l && window.openLesson) openLesson(l.raw); },
      capy() {
        tick();
        taps++;
        clearTimeout(tapTimer);
        tapTimer = setTimeout(() => (taps = 0), 12000);
        const lines = screen.capyLines || CAPY_LINES.day;
        // редкие фразы — полночные ачивки (achievements/captions.dart)
        let text = Math.floor(Math.random() * 10000) === 0 ? "Ты нашёл меня. Теперь ты один из нас"
          : Math.floor(Math.random() * 100) === 0 ? "Это секретная фраза. Никому не говори"
          : taps >= 5 ? "Ну хватит щекотать" : lines[capyN++ % lines.length];
        if (taps >= 5) taps = 0;
        if (Ach.capyTouched) Ach.capyTouched(new Date());
        if (text.startsWith("Ты нашёл меня")) Ach.unlock("one_of_us");
        if (text.startsWith("Это секретная")) Ach.unlock("secret");
        // как showCapy в приложении (widgets/capy.dart): выпрыгивает, подпись
        // печатается по буквам с курсором, ненапечатанное — прозрачным (строка
        // не прыгает); закрывается нажатием. Сверхредкая — темнее и медленнее
        const turn = text.startsWith("Ты нашёл меня");
        const ov = document.createElement("div");
        ov.className = "td-cap" + (turn ? " turn" : "");
        ov.innerHTML = `<div class="td-cap-pop">${capy(poseAt(msk().h), 180)}</div><div class="ttl" style="--sz:24px;max-width:320px">` +
          `<span class="td-typed"></span><i class="td-caret"></i><span class="td-rest">${esc(text)}</span></div>`;
        const typed = ov.querySelector(".td-typed"), rest = ov.querySelector(".td-rest");
        let shown = 0, timer = 0;
        const show = (n) => { shown = n; typed.textContent = text.slice(0, n); rest.textContent = text.slice(n); };
        if (matchMedia("(prefers-reduced-motion: reduce)").matches) show(text.length);
        else {
          timer = setTimeout(() => {
            timer = setInterval(() => { show(shown + 1); if (shown >= text.length) clearInterval(timer); }, turn ? 70 : 45);
          }, turn ? 3500 : 270); // печатать — когда капибара уже выпрыгнула (или повернулась)
        }
        ov.addEventListener("click", () => { clearTimeout(timer); clearInterval(timer); ov.remove(); });
        document.body.appendChild(ov);
      },
    });

    const refresh = async () => {
      try { data = await load(); draw(); }
      catch (e) {
        if (!data) body.innerHTML = '<div style="height:60px"></div>' + notice("Не загрузилось", errorText(e), { pose: "sad", retry: "retry" });
      }
    };
    on(body, { retry: () => { body.innerHTML = spinner(); refresh(); } });
    // сразу — из запаса телефона, свежие следом (как Loader.fromCache)
    load(true).then((d) => { if (d && !data) { data = d; draw(); } }).catch(() => {});
    body.innerHTML = spinner();
    refresh();
    document.fonts.ready.then(fitTitle);
    const timer = setInterval(draw, 30000);
    screen.reload = refresh;
    pullRefresh(screen, refresh);
    return () => clearInterval(timer);
  },
  onShow(body, screen) { if (screen.reload) screen.reload(); },
};
