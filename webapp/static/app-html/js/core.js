// Ядро PWA на HTML (Никита 19.10): то же приложение, что на iPhone (app/,
// Flutter), только страницей — быстрее в Safari, без чёрной полосы снизу.
// Здесь: настройки (те же ключи, что у Flutter-версии в localStorage — вход и
// вид переезжают сами), запросы к /api/v1, время, тема и шрифт, экраны и
// переходы, листы снизу, всплывашки, иконки и капибары.
"use strict";

// ── Настройки: shared_preferences в вебе — localStorage «flutter.<имя>» = JSON ──
const Prefs = {
  get(name, fallback = null) {
    try {
      const v = localStorage.getItem("flutter." + name);
      return v === null ? fallback : JSON.parse(v);
    } catch (e) { return fallback; }
  },
  set(name, value) {
    try {
      if (value === null || value === undefined) localStorage.removeItem("flutter." + name);
      else localStorage.setItem("flutter." + name, JSON.stringify(value));
    } catch (e) {}
  },
};

// ── Время: на стенде — ?now=2026-10-08T10:07:00+03:00 (как --dart-define=NOW) ──
const _nowShift = (() => {
  const q = new URLSearchParams(location.search).get("now");
  const t = q ? Date.parse(q) : NaN;
  return isNaN(t) ? 0 : t - Date.now();
})();
function now() { return new Date(Date.now() + _nowShift); }
const MSK = 3 * 3600 * 1000;
/** Дата-время по Москве как «наивный» объект {y,m,d,h,min,wd} — экраны считают по МСК. */
function msk(date = now()) {
  const t = new Date(date.getTime() + MSK);
  return { y: t.getUTCFullYear(), m: t.getUTCMonth() + 1, d: t.getUTCDate(), h: t.getUTCHours(), min: t.getUTCMinutes(),
           wd: (t.getUTCDay() + 6) % 7, iso: t.toISOString().slice(0, 10) };
}
function isoDay(date = now()) { return msk(date).iso; }
function hm(date) { const t = msk(date); return String(t.h).padStart(2, "0") + ":" + String(t.min).padStart(2, "0"); }
const MONTHS = ["января", "февраля", "марта", "апреля", "мая", "июня", "июля", "августа", "сентября", "октября", "ноября", "декабря"];
const MONTHS_SHORT = ["янв", "фев", "мар", "апр", "мая", "июн", "июл", "авг", "сен", "окт", "ноя", "дек"];
const WEEKDAYS = ["понедельник", "вторник", "среда", "четверг", "пятница", "суббота", "воскресенье"];
const WD_SHORT = ["Пн", "Вт", "Ср", "Чт", "Пт", "Сб", "Вс"];

// ── Мелочи ──
function esc(s) {
  return String(s ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
}
function plural(n, one, few, many) {
  const a = Math.abs(n) % 100, b = a % 10;
  if (a > 10 && a < 20) return many;
  if (b > 1 && b < 5) return few;
  if (b === 1) return one;
  return many;
}
function tick() { try { navigator.vibrate && navigator.vibrate(4); } catch (e) {} }
/** Иконка Material: icon("schedule") — Round, icon("school", "o") — Outlined. */
function icon(name, variant = "", style = "") {
  return `<span class="mi ${variant}" aria-hidden="true"${style ? ` style="${style}"` : ""}>${name}</span>`;
}
const CAPY = ["angry", "day", "evening", "joy", "morning", "night", "sad", "splash", "surf"];
/** Капибара-силуэт (CapyImage): цвет — currentColor или color. */
function capy(pose, size, color = "") {
  return `<i class="capy" style="--img:url(/img/capy/${pose}.png);width:${size}px;height:${size}px${color ? ";color:" + color : ""}"></i>`;
}
/** Слово через дефис не рвётся (FitWords.glue). */
function glue(text) { return String(text).replace(/(\S)-(?=\S)/g, "$1-⁠"); }
/** Кегль заголовка по длине (titleSize). */
function titleSize(text, base) {
  const n = String(text).length;
  return n > 60 ? base * 0.62 : n > 40 ? base * 0.72 : n > 26 ? base * 0.86 : base;
}

// ── Цвет предмета (subjectColor / AppStyle.ink) ──
function subjectIndex(title) {
  let h = 0;
  const s = String(title).toLowerCase();
  for (let i = 0; i < s.length; i++) h = (Math.imul(h, 31) + s.charCodeAt(i)) & 0x7fffffff;
  return h % 8;
}
function subjectColor(title) { return `var(--t-subject-${subjectIndex(title)})`; }
/** Цвет предмета для текста и заливок: в светлых темах нового дизайна — темнее. */
function ink(title) {
  return Theme.darkInk ? `var(--t-subject-ink-${subjectIndex(title)})` : subjectColor(title);
}

// ── Запросы к серверу ──
class ApiError extends Error {
  constructor(message, status = 0) { super(message); this.status = status; }
}
const groupCachePath = /^\/(me|today|day|week|schedule|subjects|notes|files|lecture-search|homework|deadlines|sdo|notify|rating|optional)([/?]|$)/;
const Api = {
  get token() { return Prefs.get("uib_token"); },
  set token(v) {
    if (!v || v !== this.token) this.clearCache();
    Prefs.set("uib_token", v);
  },
  onUnauthorized: null,
  /** Без сети — последний удачный ответ GET (как Api.get в app/lib/api/api.dart). */
  offline: false,
  sessionEpoch: 0,
  groupEpoch: 0,
  // Вкладки делят localStorage. Событие storage может прийти уже после ответа.
  get groupStamp() { return Prefs.get("uib_group_stamp", ""); },
  _cacheKey(path, scope) {
    // Поздняя запись по старому ключу не затрёт свежий ответ другой группы.
    const prefix = scope.stamp ? "group:" + scope.stamp + ":" : "";
    return "uib_cache:" + prefix + path;
  },
  _scope(path) {
    const grouped = groupCachePath.test(path);
    return { token: this.token, session: this.sessionEpoch, group: grouped ? this.groupEpoch : null,
      stamp: grouped ? this.groupStamp : null };
  },
  sameScope(scope) {
    // В другой вкладке может смениться сам вход, а в этой — группа или поколение кэша.
    return scope.session === this.sessionEpoch && scope.token === this.token &&
      (scope.group === null || (scope.group === this.groupEpoch && scope.stamp === this.groupStamp));
  },
  _checkScope(scope) {
    if (!this.sameScope(scope)) throw new ApiError("Аккаунт или группа изменились. Обнови экран.", 409);
  },
  async _req(method, path, body, timeout = 8000) {
    const scope = this._scope(path);
    const ctl = new AbortController();
    const timer = setTimeout(() => ctl.abort(), timeout);
    const headers = { "Content-Type": "application/json" };
    if (scope.token) headers.Authorization = "Bearer " + scope.token;
    // с экрана «Домой» — своё хранилище и свой вход: в «Устройствах» — «Ярлык», не Safari
    if (matchMedia("(display-mode: standalone)").matches || navigator.standalone) headers["X-Client"] = "home";
    let r;
    try {
      r = await fetch("/api/v1" + path, { method, headers, body: body === undefined ? undefined : JSON.stringify(body), signal: ctl.signal });
    } catch (e) {
      throw new ApiError(e.name === "AbortError" ? "Сервер не ответил — проверь интернет" : "Нет связи с сервером — проверь интернет");
    } finally { clearTimeout(timer); }
    this._checkScope(scope); // старый 401 не должен завершать новый вход
    if (r.status === 401 && !path.startsWith("/auth/")) {
      if (this.onUnauthorized) this.onUnauthorized();
      throw new ApiError("Вход устарел — войди снова", 401);
    }
    let data = null;
    const text = await r.text();
    this._checkScope(scope);
    if (text) {
      try { data = JSON.parse(text); }
      catch (e) { throw new ApiError("Сервер сейчас не в духе — попробуй чуть позже", r.status); }
    }
    if (r.status >= 400) {
      const d = data && data.detail;
      if (typeof d === "string") throw new ApiError(d, r.status);
      throw new ApiError(r.status >= 500 ? "Сервер сейчас не в духе — попробуй чуть позже" : `Не получилось (ошибка ${r.status}) — попробуй ещё раз.`, r.status);
    }
    return data;
  },
  async get(path, onCached) {
    const scope = this._scope(path);
    try {
      const data = await this._req("GET", path);
      this._checkScope(scope);
      try { localStorage.setItem(this._cacheKey(path, scope), JSON.stringify(data)); } catch (e) {}
      this.offline = false;
      return data;
    } catch (e) {
      if (e.status) throw e;
      this._checkScope(scope); // при обрыве не отдаём прежнему экрану кэш нового входа
      const c = this.cached(path, scope);
      if (c !== undefined) { this.offline = true; if (onCached) onCached(); return c; }
      throw e;
    }
  },
  /** Последний запомненный ответ GET (undefined — нет): экран рисуется сразу. */
  cached(path, scope = this._scope(path)) {
    try {
      const v = localStorage.getItem(this._cacheKey(path, scope));
      this._checkScope(scope);
      return v === null ? undefined : JSON.parse(v);
    } catch (e) { return undefined; }
  },
  // 15 с: на iPhone после возврата из другого приложения запрос может повиснуть
  // на мёртвом соединении — лучше оборвать и повторить (Никита 20.10: вход и VK
  // «не нажимались»). Долгие (ответ ИИ, конспект, сдача файла) передают своё время.
  async post(path, body = {}, timeout = 15000) {
    const data = await this._req("POST", path, body, timeout);
    if (data && ((path === "/me/group" && data.group) || (path === "/sdo/connect" && data.group_changed === true))) {
      this.groupEpoch++;
      this.offline = false;
      const stamp = globalThis.crypto?.randomUUID?.() || Date.now() + "-" + Math.random();
      const previous = this.groupStamp;
      Prefs.set("uib_group_stamp", stamp);
      try {
        for (let i = localStorage.length - 1; i >= 0; i--) {
          const key = localStorage.key(i);
          const match = /^(?:flutter\.)?uib_cache:(.+)$/.exec(key || "");
          if (match && (groupCachePath.test(match[1]) ||
            (previous && match[1].startsWith("group:" + previous + ":")))) localStorage.removeItem(key);
        }
      } catch (e) {}
      // Когда хранилище было заполнено, первое сохранение могло не пройти.
      if (this.groupStamp === previous) Prefs.set("uib_group_stamp", stamp);
    }
    return data;
  },
  put(path, body = {}) { return this._req("PUT", path, body); },
  patch(path, body = {}) { return this._req("PATCH", path, body); },
  del(path) { return this._req("DELETE", path); },
  clearCache() {
    this.sessionEpoch++;
    this.offline = false;
    try {
      for (let i = localStorage.length - 1; i >= 0; i--) {
        const k = localStorage.key(i);
        if (k && (k.startsWith("uib_cache:") || k.startsWith("flutter.uib_cache:"))) localStorage.removeItem(k); // и чаты помощника
      }
    } catch (e) {}
  },
};
function errorText(e) { return e && e.message ? e.message : "Что-то пошло не так — попробуй ещё раз."; }

// ── Тема и шрифт («Оформление», theme/look.dart) ──
const Theme = {
  design2: Prefs.get("uib_design2", true) !== false,
  // дизайн по брендбуку v1 (11.11): off — сервер выключил, opt — по выбору,
  // new — новое основное (шаг 9, DarkVote), on — то же и в сборках до шага 9
  design3: Prefs.get("uib_design3", "opt"),
  // «Новое» включено: «Тетрадь», «Ночная тетрадь», «Книжный» (ставит apply)
  fresh: false,
  dark: false,
  get darkInk() { return this.design2 && !this.dark; },
  pick() {
    const choice = this.design2 ? (Prefs.get("uib_theme") || "system") : ((Prefs.get("uib_theme") === "sunset" ? "system" : Prefs.get("uib_theme")) || "system");
    let dark, dusk = 0;
    if (choice === "light") dark = false;
    else if (choice === "dark") dark = true;
    else if (choice === "sunset") ({ dark, dusk } = sunsetPhase(now()));
    else dark = matchMedia("(prefers-color-scheme: dark)").matches;
    return { choice, dark, dusk };
  },
  apply() {
    const { dark, dusk } = this.pick();
    this.dark = dark;
    if (dark) DarkVote.darkDay();   // опрос о тёмной (шаг 9) считает тёмные дни
    const look = this.design2 ? Look.load() : Look.classic;
    const fresh = this.design2 && this.design3 !== "off" && look.fresh;
    this.fresh = fresh;
    const name = fresh ? (dark ? (look.freshDepth ? "depth" : "night") : "paper")
      : dark ? (look.dark === "library" ? "library" : "depth") : (look.light === "campus" ? "campus" : "notebook");
    const root = document.documentElement;
    root.dataset.appTheme = name;
    root.dataset.dark = dark ? "1" : "0";
    root.dataset.fresh = fresh ? "1" : "0";
    root.dataset.paper = !dark && (fresh || name === "notebook") ? look.paper : "smooth";
    root.dataset.card = look.card;
    root.dataset.tabs = fresh && look.tabLabels ? "labels" : "short";   // меню «С подписями» — только в «Новом»
    root.style.filter = "";
    root.style.setProperty("--dusk", String(dusk));
    let font = Prefs.get("uib_font") || "book";
    if (!this.design2 && (font === "hand" || font === "wide")) font = "book";
    if (fresh) font = "book";   // «Новое» — всегда «Книжный» (брендбук)
    root.dataset.font = font;
    const f = { book: ["SourceSerif", 500, 1, -0.03, "SourceSerif", 500, 1, -0.05],
                strict: ["Onest", 700, 1, -0.03, "Onest", 800, 1, -0.05],
                hand: ["Neucha", 400, 1.08, 0, "Onest", 800, 1, -0.05],
                wide: ["Unbounded", 500, 0.8, 0, "Unbounded", 500, 0.85, -0.02] }[font] || [];
    const vars = ["--f-head", "--head-w", "--head-k", "--head-ls", "--f-num", "--num-w", "--num-k", "--num-ls"];
    vars.forEach((v, i) => root.style.setProperty(v, f[i]));
    // фон под вырезом и строкой состояния — цвет темы
    const bg = getComputedStyle(root).getPropertyValue("--t-bg").trim();
    const meta = document.querySelector('meta[name="theme-color"]');
    if (meta && bg) meta.setAttribute("content", bg);
    if (dusk > 0) document.body.style.setProperty("filter", `brightness(${1 - 0.1 * dusk})`);
    else document.body.style.removeProperty("filter");
  },
};
const Look = {
  classic: { light: "notebook", dark: "depth", paper: "smooth", card: "tint", day: "cards", cheer: "quiet", icon: "classic", fresh: false, freshDepth: false, tabLabels: false },
  load() {
    const c = this.classic;
    return { light: Prefs.get("uib_look_light", c.light), dark: Prefs.get("uib_look_dark", c.dark),
             paper: Prefs.get("uib_look_paper", c.paper), card: Prefs.get("uib_look_card", c.card),
             day: Prefs.get("uib_look_day", c.day), cheer: Prefs.get("uib_look_cheer", c.cheer),
             icon: Prefs.get("uib_look_icon", c.icon),
             // сам не выбирал — как велит сервер (с шага 9 новое — основной вид)
             fresh: Prefs.get("uib_look_fresh", freshByDefault(Theme.design3)) === true,
             freshDepth: Prefs.get("uib_look_fresh_depth", false) === true,
             tabLabels: Prefs.get("uib_look_tab_labels", false) === true };
  },
  save(l) { for (const k of ["light", "dark", "paper", "card", "day", "cheer", "icon"]) Prefs.set("uib_look_" + k, l[k]);
    Prefs.set("uib_look_fresh", !!l.fresh); Prefs.set("uib_look_fresh_depth", !!l.freshDepth);
    Prefs.set("uib_look_tab_labels", !!l.tabLabels); },
};
/** Новый вид по умолчанию: сервер сказал «new» (шаг 9) или «on». */
function freshByDefault(d3) { return d3 === "new" || d3 === "on"; }

// ── Переход на новый дизайн (шаг 9, Никита 18.11, theme/dark_vote.dart) ──
// Сервер говорит «новое — основной вид»: один раз переводим в «Новое» всех из
// «Классики». Светлым ничего; у кого тёмная — экран «Мы обновили дизайн»
// (openDarkIntro), дальше на «Сегодня» по одной карточке (darkAskCard): через
// 3 тёмных дня «Как тебе новая тёмная?», после сравнения ещё 3 дня — «Какая
// тёмная лучше?»; оставил прежнюю — через неделю «Попробуешь новую?». Голос —
// POST /design/vote, счёт — в /stats. Сам поменял тёмную — опрос окончен.
const DarkVote = {
  daysToAsk: 3, daysToRetry: 7,
  stage() { return Prefs.get("uib_dark_stage"); },
  oldName(l) { return l.dark === "library" ? "Библиотека" : "Глубина"; },
  applyNew(l) { return { ...l, fresh: true, freshDepth: false }; },
  applyOld(l) { return l.dark === "library" ? { ...l, fresh: false } : { ...l, fresh: true, freshDepth: true }; },
  /** Один раз, когда сервер сказал «новое по умолчанию»; true — вид поменялся. */
  migrate(d3) {
    if (!freshByDefault(d3) || Prefs.get("uib_fresh_moved") === true) return false;
    Prefs.set("uib_fresh_moved", true);
    if (Prefs.get("uib_look_fresh") === true) return false;   // уже в новом — спрашивать не о чем
    Prefs.set("uib_look_fresh", true);
    if (Prefs.get("uib_toured") === true) Prefs.set("uib_dark_stage", "intro");
    return true;
  },
  /** Что спросить на «Сегодня»: howNew / which / retry или null. */
  ask(today = now()) {
    const days = Prefs.get("uib_dark_days", 0);
    switch (this.stage()) {
      case "new": return days >= this.daysToAsk ? "howNew" : null;
      case "compare": return days >= this.daysToAsk ? "which" : null;
      case "old": {
        const since = Prefs.get("uib_dark_since");
        if (!since) return null;
        const passed = Math.round((Date.parse(isoDay(today) + "T12:00:00+03:00") - Date.parse(since + "T12:00:00+03:00")) / 864e5);
        return passed >= this.daysToRetry ? "retry" : null;
      }
    }
    return null;
  },
  /** Открыто в тёмной: засчитать день (раз в сутки). true — день засчитан. */
  darkDay(today = now()) {
    const s = this.stage();
    if (s !== "new" && s !== "compare") return false;
    const d = isoDay(today);
    if (Prefs.get("uib_dark_last") === d) return false;
    Prefs.set("uib_dark_last", d);
    Prefs.set("uib_dark_days", Prefs.get("uib_dark_days", 0) + 1);
    return true;
  },
  _own: false,
  go(next, { change, vote, today } = {}) {
    Prefs.set("uib_dark_stage", next);
    Prefs.set("uib_dark_days", 0);
    Prefs.set("uib_dark_last", null);
    if (today) Prefs.set("uib_dark_since", isoDay(today));
    if (change) { this._own = true; try { Look.save(change(Look.load())); Theme.apply(); } finally { this._own = false; } }
    if (vote) { Prefs.set("uib_dark_vote", vote); Prefs.set("uib_dark_sent", false); return this.send(); }
    return Promise.resolve();
  },
  /** Голос на сервер; без сети — дошлём при следующем запуске. */
  send() {
    const v = Prefs.get("uib_dark_vote");
    if (!v || Prefs.get("uib_dark_sent") === true || !Api.token) return Promise.resolve();
    return Api.post("/design/vote", { choice: v }).then(() => Prefs.set("uib_dark_sent", true), () => {});
  },
  tryNew() { return this.go("new", { change: (l) => this.applyNew(l) }); },
  keepOld() { return this.go("old", { change: (l) => this.applyOld(l), today: now() }); },
  likeNew() { return this.go("done", { vote: "new" }); },
  compare() { return this.go("compare", { change: (l) => this.applyOld(l) }); },
  pick(fresh) { return this.go("done", { change: (l) => (fresh ? this.applyNew(l) : this.applyOld(l)), vote: fresh ? "new" : "old" }); },
  retry() { return this.go("new", { change: (l) => this.applyNew(l) }); },
  stayOld() { return this.go("done", { vote: "old" }); },
  /** Сам поменял вид или тёмную в «Оформлении»: опрос окончен, голос — выбранное. */
  manual(before, after) {
    const s = this.stage();
    if (this._own || !s || s === "done") return;
    if (before.fresh === after.fresh && before.freshDepth === after.freshDepth) return;
    this.go("done", { vote: s === "intro" ? null : (after.fresh && !after.freshDepth ? "new" : "old") });
  },
};

/** Восход и закат в Москве (moscowSun) и фаза «по закату» (sunsetPhase). */
function moscowSun(d) {
  const lat = 55.7558, lon = 37.6173, t = msk(d);
  const day = Date.UTC(t.y, t.m - 1, t.d);
  const n = Math.round((day - Date.UTC(t.y, 0, 1)) / 864e5) + 1;
  const g = 2 * Math.PI / 365 * (n - 1);
  const eqt = 229.18 * (0.000075 + 0.001868 * Math.cos(g) - 0.032077 * Math.sin(g) - 0.014615 * Math.cos(2 * g) - 0.040849 * Math.sin(2 * g));
  const decl = 0.006918 - 0.399912 * Math.cos(g) + 0.070257 * Math.sin(g) - 0.006758 * Math.cos(2 * g) + 0.000907 * Math.sin(2 * g)
    - 0.002697 * Math.cos(3 * g) + 0.00148 * Math.sin(3 * g);
  const latR = lat * Math.PI / 180;
  const cosH = Math.cos(90.833 * Math.PI / 180) / (Math.cos(latR) * Math.cos(decl)) - Math.tan(latR) * Math.tan(decl);
  const ha = Math.acos(Math.max(-1, Math.min(1, cosH))) * 180 / Math.PI;
  const at = (minUtc) => new Date(day + minUtc * 60000);
  return { rise: at(720 - 4 * (lon + ha) - eqt), set: at(720 - 4 * (lon - ha) - eqt) };
}
function sunsetPhase(t) {
  const sun = moscowSun(t);
  if (t < sun.rise || t >= sun.set) return { dark: true, dusk: 0 };
  const left = (sun.set - t) / 60000;
  return { dark: false, dusk: left >= 60 ? 0 : (60 - left) / 60 };
}

// ── Экраны и переходы (Navigator) ──
// Вкладки — корневые экраны (живут всё время), поверх — стек открытых экранов.
const Nav = {
  stack: [],
  root: null,
  /** Новый экран: render(scrollEl, screen) рисует содержимое; tint — подсветка фона цветом предмета. */
  make({ tint = "", cls = "" } = {}) {
    const s = document.createElement("section");
    s.className = "screen " + cls;
    s.innerHTML = `<div class="bg"${tint ? ` style="--tint:${tint}"` : ""}></div><div class="scroll"><div class="wrap"></div></div>`;
    s.body = s.querySelector(".wrap");
    s.scroller = s.querySelector(".scroll");
    return s;
  },
  /** Открыть экран поверх: render(body, screen) → необязательно cleanup. */
  push(render, opts = {}) {
    tick();
    const s = this.make(opts);
    const app = document.getElementById("app");
    const under = this.top();
    app.appendChild(s);
    this.stack.push(s);
    Tabs.setVisible(false);
    s.classList.add("enter");
    if (under) { under.classList.add("under"); setTimeout(() => under.classList.remove("under"), 340); }
    setTimeout(() => s.classList.remove("enter"), 340);
    try { history.pushState({ depth: this.stack.length }, ""); } catch (e) {}
    s.cleanup = render(s.body, s) || null;
    return s;
  },
  top() { return this.stack[this.stack.length - 1] || Tabs.current(); },
  /** Закрыть верхний экран (кнопка «назад», свайп от края, «назад» браузера). */
  pop(fromHistory = false) {
    const s = this.stack.pop();
    if (!s) return;
    // назад по истории — только если эту запись добавили мы: иначе history.back()
    // уводил со страницы (Никита 20.10: после свайпа — чёрный экран)
    if (!fromHistory && history.state && history.state.depth) { this._skip = true; try { history.back(); } catch (e) {} }
    const under = this.top();
    if (typeof s.cleanup === "function") s.cleanup();
    s.classList.add("leave");
    if (under) { under.classList.add("back"); setTimeout(() => under.classList.remove("back"), 300); }
    setTimeout(() => s.remove(), 290);
    if (!this.stack.length) Tabs.setVisible(true);
    if (under && under.onShow) under.onShow();
  },
  popAll() { while (this.stack.length) this.pop(); },
};
window.addEventListener("popstate", () => {
  if (Nav._skip) { Nav._skip = false; return; }
  if (Sheet.open.length) { Sheet.closeTop(); return; }
  if (Nav.stack.length) Nav.pop(true);
});
// свайп от левого края — «назад», как в приложении на iPhone. Только с экрана
// «Домой»: в Safari у края свой жест «назад» — вместе с нашим экран закрывался
// дважды и уходил со страницы (Никита 20.10)
const STANDALONE = navigator.standalone === true || matchMedia("(display-mode: standalone)").matches;
(() => {
  if (!STANDALONE) return;
  let x0 = null, y0 = 0, s = null;
  document.addEventListener("touchstart", (e) => {
    const t = e.touches[0];
    if (t.clientX < 24 && Nav.stack.length && !Sheet.open.length) { x0 = t.clientX; y0 = t.clientY; s = Nav.top(); }
  }, { passive: true });
  document.addEventListener("touchmove", (e) => {
    if (x0 === null) return;
    const t = e.touches[0], dx = Math.max(0, t.clientX - x0);
    if (Math.abs(t.clientY - y0) > 40 && dx < 30) { x0 = null; s.style.transform = ""; return; }
    s.style.transform = `translateX(${dx}px)`;
  }, { passive: true });
  document.addEventListener("touchend", (e) => {
    if (x0 === null) return;
    const dx = e.changedTouches[0].clientX - x0;
    x0 = null;
    if (dx > innerWidth * 0.3) { s.style.transform = ""; Nav.pop(); }
    else { s.style.transition = "transform .2s"; s.style.transform = ""; setTimeout(() => (s.style.transition = ""), 220); }
  });
})();

/** Кнопка «назад» сверху экрана (BackRow). */
function backRow(extra = "") {
  return `<div class="backrow"><button data-act="back" aria-label="Назад">${icon("arrow_back_ios_new")}</button>${extra}</div>`;
}
/** Заголовок экрана (ScreenTitle): sub — строка под названием, trailing — справа. */
function screenTitle(title, { sub = "", trailing = "", lead = "", size = 34 } = {}) {
  const t = `<div class="row" style="align-items:flex-end"><div class="grow">
    <div class="ttl" style="--sz:${titleSize(title, size)}px">${esc(glue(title))}</div>
    ${sub ? `<div class="bd mut" style="--sz:15px;margin-top:4px">${esc(sub)}</div>` : ""}
    <div class="bar" style="width:34px;height:3px;border-radius:2px;background:var(--accent);margin-top:10px"></div>
  </div>${trailing}</div>`;
  return `<div style="padding:var(--l) var(--xl) var(--m)">${lead ? lead + '<div style="height:6px"></div>' : ""}${t}</div>`;
}
function section(text) { return `<div class="section eyebrow">${esc(text)}</div>`; }
/** Пустой экран и сбой нового вида (FreshEmpty, шаг 8): капибара крупно по центру,
 *  заголовок, что дальше и кнопка act. capy=false — капибара уже есть на экране. */
function freshEmpty(pose, title, text, { action = "", act = "", capy: withCapy = true, id = "" } = {}) {
  const small = innerHeight < 640;
  return `<div class="fe"${id ? ` id="${id}"` : ""}>${withCapy ? capy(pose, small ? 96 : 150) : ""}
    <div class="ttl" style="--sz:26px">${esc(title)}</div>
    <div class="bd mut" style="--sz:15px">${esc(text)}</div>
    ${action && act ? `<button class="fe-btn" data-act="${act}">${esc(action)}</button>` : ""}</div>`;
}
/** Пусто или ошибка (Notice): pose — капибара, retry — data-act кнопки.
 *  В новом виде «не вышло» с кнопкой — крупно по центру (как Loader в приложении). */
function notice(title, text, { pose = "", retry = "", retryLabel = "Ещё раз" } = {}) {
  if (Theme.fresh && pose === "sad" && retry) return freshEmpty("sad", title, text, { action: retryLabel, act: retry });
  // «Пусто, всё хорошо» — капибара выглядывает снизу справа из-за края карточки (CapyPeek)
  if (pose && pose !== "sad") {
    const size = 84, shown = size * 0.8, h = msk(now()).h, night = h >= 23 || h < 5;
    return `<div class="hx"><div class="tile" style="padding:0;position:relative;min-height:${shown + 30}px">
      <div style="padding:var(--l) calc(${size}px + var(--l)) var(--l) var(--l)">
        <div class="bd b6" style="--sz:17px">${esc(title)}</div>
        <div class="bd mut" style="--sz:14px;margin-top:4px">${esc(text)}</div>
        ${retry ? `<button class="btn text" style="width:auto;padding:0;justify-content:flex-start;margin-top:var(--m)" data-act="${retry}">${esc(retryLabel)}</button>` : ""}</div>
      <button class="peek" aria-hidden="true" tabindex="-1" style="width:${size + 18}px;height:${shown + 26}px" onclick="tick();this.classList.toggle('turned')">
        <span class="peek-rise" style="top:26px">${capy(night ? "night" : pose, size, "var(--accent)")}</span>
        ${night ? '<b class="peek-z" style="font-size:11px">z</b><b class="peek-z" style="font-size:14px;animation-delay:-1.2s">z</b>' : ""}</button>
    </div></div>`;
  }
  return `<div class="hx"><div class="tile row" style="align-items:center">
    ${pose ? `<span class="mut">${capy(pose, 72)}</span>` : ""}
    <div class="grow"><div class="bd b6" style="--sz:17px">${esc(title)}</div>
    <div class="bd mut" style="--sz:14px;margin-top:4px">${esc(text)}</div>
    ${retry ? `<button class="btn text" style="width:auto;padding:0;justify-content:flex-start" data-act="${retry}">${esc(retryLabel)}</button>` : ""}</div>
  </div></div>`;
}
/** Первая загрузка экрана — капибара со сценой (CapyLoading, js/capy_scenes.js). */
function spinner() { return typeof capyLoading === "function" ? capyLoading() : smallSpinner(); }
/** Маленькая крутилка — где в приложении CircularProgressIndicator (поиск). */
function smallSpinner() { return '<div class="spinner"></div>'; }
/** Кольцо баллов (ScoreRing). */
function ring(value, color, inner, size = 64, stroke = 6) {
  const r = (size - stroke) / 2, c = 2 * Math.PI * r, v = Math.max(0, Math.min(1, value || 0));
  return `<div class="ring" style="width:${size}px;height:${size}px"><svg width="${size}" height="${size}">
    <circle cx="${size / 2}" cy="${size / 2}" r="${r}" fill="none" stroke="var(--line)" stroke-width="${stroke}"/>
    <circle cx="${size / 2}" cy="${size / 2}" r="${r}" fill="none" stroke="${color}" stroke-width="${stroke}" stroke-linecap="round"
      stroke-dasharray="${c * v} ${c}"/></svg><span style="position:relative">${inner}</span></div>`;
}

/** Действия по data-act внутри элемента: on(el, {back(){…}, open(btn){…}}). */
function on(el, handlers) {
  el.addEventListener("click", (e) => {
    const b = e.target.closest("[data-act]");
    if (!b || !el.contains(b)) return;
    const act = b.dataset.act;
    if (act === "back" && !handlers.back) { Nav.pop(); return; }
    const fn = handlers[act];
    if (fn) { e.preventDefault(); fn(b, e); }
  });
}

// ── Листы снизу (appSheet / confirmSheet / inputSheet) ──
const Sheet = {
  open: [],
  /** show(html, mount) → Promise со значением close(value). mount(body, close) вешает обработчики. */
  show(html, mount) {
    return new Promise((resolve) => {
      const w = document.createElement("div");
      w.className = "sheet-wrap";
      w.innerHTML = `<div class="sheet-dim"></div><div class="sheet" role="dialog"><div class="grip"></div><div class="body">${html}</div></div>`;
      document.body.appendChild(w);
      const close = (value) => {
        if (w.closed) return;
        w.closed = true;
        this.open = this.open.filter((x) => x !== w);
        w.classList.add("out");
        setTimeout(() => w.remove(), 220);
        resolve(value);
      };
      w.close = close;
      w.querySelector(".sheet-dim").addEventListener("click", () => close(undefined));
      // смахнуть вниз за верх листа — закрыть
      const sh = w.querySelector(".sheet");
      let y0 = null;
      sh.addEventListener("touchstart", (e) => { if (sh.scrollTop <= 0) y0 = e.touches[0].clientY; }, { passive: true });
      sh.addEventListener("touchmove", (e) => {
        if (y0 === null) return;
        const dy = e.touches[0].clientY - y0;
        if (dy > 0) sh.style.transform = `translateY(${dy}px)`;
      }, { passive: true });
      sh.addEventListener("touchend", (e) => {
        if (y0 === null) return;
        const dy = e.changedTouches[0].clientY - y0;
        y0 = null;
        sh.style.transform = "";
        if (dy > 110) close(undefined);
      });
      this.open.push(w);
      if (mount) mount(w.querySelector(".body"), close, sh);
    });
  },
  closeTop() { const w = this.open[this.open.length - 1]; if (w) w.close(undefined); },
};
/** «Точно?» — заголовок, пояснение, главная кнопка и «Отмена». → true/false. */
async function confirmSheet({ title, text = "", action, cancel = "Отмена", danger = false }) {
  const v = await Sheet.show(`
    <div class="ttl" style="--sz:24px">${esc(title)}</div>
    ${text ? `<div class="bd mut" style="--sz:15px;margin-top:8px">${esc(text)}</div>` : ""}
    <div style="height:var(--xl)"></div>
    <button class="btn ${danger ? "danger" : "primary"}" data-act="ok">${esc(action)}</button>
    <button class="btn text" data-act="no">${esc(cancel)}</button>`,
  (body, close) => on(body, { ok: () => close(true), no: () => close(false) }));
  return v === true;
}
/** Строка листом снизу. → текст или null. */
async function inputSheet({ title, text = "", hint = "", initial = "", action = "Сохранить", type = "text", multiline = false }) {
  const v = await Sheet.show(`
    <div class="ttl" style="--sz:24px">${esc(title)}</div>
    ${text ? `<div class="bd mut" style="--sz:15px;margin-top:8px">${esc(text)}</div>` : ""}
    <div style="height:var(--l)"></div>
    ${multiline ? `<textarea class="field" placeholder="${esc(hint)}">${esc(initial)}</textarea>`
                : `<input class="field" type="${type}" placeholder="${esc(hint)}" value="${esc(initial)}">`}
    <div style="height:var(--l)"></div>
    <button class="btn primary" data-act="ok">${esc(action)}</button>`,
  (body, close) => {
    const f = body.querySelector(".field");
    setTimeout(() => f.focus(), 300);
    on(body, { ok: () => close(f.value) });
    if (!multiline) f.addEventListener("keydown", (e) => { if (e.key === "Enter") close(f.value); });
  });
  return typeof v === "string" ? v : null;
}

// ── Всплывашка (toast): kind — info | done | error ──
let _toastTimer = 0;
function toast(text, kind = "info") {
  const box = document.getElementById("toast");
  if (!box) return;
  const ic = { error: "error_outline", done: "check_circle", info: "info" }[kind] || "info";
  box.innerHTML = `<div class="toast ${kind}">${icon(ic)}<div class="bd grow" style="--sz:15px">${esc(text)}</div></div>`;
  clearTimeout(_toastTimer);
  _toastTimer = setTimeout(() => {
    const t = box.firstElementChild;
    if (t) { t.classList.add("out"); setTimeout(() => t.remove(), 200); }
  }, kind === "error" ? 4200 : 3000);
}

/** Открыть ссылку: внутри PWA — в браузере, не уходя из приложения. */
function openLink(url) { window.open(url, "_blank", "noopener"); }
