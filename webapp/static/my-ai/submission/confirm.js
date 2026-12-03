"use strict";

const inTopWindow = window.top === window;
Theme.apply();
if (inTopWindow) Api._req("GET", "/meta").then(meta => {
  if (!meta?.features) return;
  Theme.design2 = meta.features.design2 !== false;
  if (meta.features.design3) Theme.design3 = meta.features.design3;
  Theme.apply();
}).catch(() => {});
matchMedia("(prefers-color-scheme: dark)").addEventListener("change", () => Theme.apply());

const heading = document.querySelector("main h1");
const status = document.getElementById("status");
const details = document.getElementById("details");
const actions = document.getElementById("actions");
const operation = location.hash.slice(1);
const validOperation = /^[\da-f]{8}(?:-[\da-f]{4}){3}-[\da-f]{12}$/i.test(operation);
const path = "/my-ai/submission/" + operation;
let version = 0;
let snapshot = null;
let locked = false;

function add(parent, tag, text) {
  const element = document.createElement(tag);
  element.textContent = text;
  parent.append(element);
  return element;
}

function action(label, run, primary = false) {
  const button = add(actions, "button", label);
  button.type = "button";
  if (primary) button.className = "my-ai-primary";
  button.addEventListener("click", run);
  return button;
}

function setHeading(text) {
  heading.textContent = text;
  document.title = text + " · Капибара";
}

function clear() {
  setHeading("Сдача работы");
  details.after(status);
  snapshot = null;
  details.replaceChildren();
  actions.replaceChildren();
}

function addFact(list, label, value, tag = "span") {
  if (!["string", "number"].includes(typeof value) || value === "") return;
  add(list, "dt", label);
  add(add(list, "dd", ""), tag, String(value));
}

function listing(data) {
  details.replaceChildren();
  const list = add(details, "dl", "");
  addFact(list, "Аккаунт", data.account);
  addFact(list, "Задание", data.title);
  addFact(list, "Файл", data.name);
  if (Number.isSafeInteger(data.size)) addFact(list, "Размер", new Intl.NumberFormat("ru").format(data.size) + " Б");
  addFact(list, "Курс", data.course ?? data.course_title);

  const technical = add(details, "details", "");
  add(technical, "summary", "Технические детали");
  const identifiers = add(technical, "dl", "");
  addFact(identifiers, "Номер задания (cmid)", data.cmid);
  addFact(identifiers, "SHA-256", data.sha256, "code");
}

function messageFor(state) {
  switch (state) {
    case "submitted": return "СДО подтвердила получение файла.";
    case "draft": return "Файл сохранён как черновик. Открой задание в Капибаре, чтобы проверить его.";
    case "pending": return "Сдача ещё обрабатывается. Проверь состояние позже.";
    case "expired": return "Время подтверждения истекло. Запроси новую отправку.";
    case "revoked": return "Разрешение отозвано. Подтвердить отправку нельзя.";
    case "cancelled": return "Отправка отменена.";
    case "failed": return "Отправка не завершилась. Проверь задание в Капибаре.";
    default: return "Результат отправки не подтверждён. Проверь задание в Капибаре.";
  }
}

function terminal(state, detail) {
  setHeading(state === "submitted" ? "Работа сдана" : "Статус сдачи");
  details.before(status);
  snapshot = null;
  actions.replaceChildren();
  status.textContent = state === "rejected"
    ? ["Файл не отправлен.", detail].filter(Boolean).join(" ")
    : messageFor(state);
  if (state === "pending" || state === "unknown") action("Проверить состояние", () => load());
}

function unavailable(error) {
  clear();
  if (error.status === 401) {
    status.textContent = "Вход устарел. Войди в Капибару и открой ссылку ещё раз.";
  } else if ([403, 404, 410].includes(error.status)) {
    status.textContent = "Отправка недоступна. Возможно, ссылка устарела или доступ отозван.";
  } else {
    status.textContent = "Не удалось проверить отправку. Попробуй ещё раз.";
    action("Проверить состояние", () => load());
  }
}

function session(token) {
  // Как на экране привязки: используем именно сессию, для которой показаны данные.
  return Object.create(Api, { token: { value: token } });
}

function isCurrent(review) {
  return snapshot === review && Api.token === review.token && inTopWindow && location.hash.slice(1) === operation;
}

async function load(notice = "") {
  const current = ++version;
  clear();
  status.textContent = notice || "Загружаю данные файла…";
  const token = Api.token;
  if (!token) {
    unavailable(new ApiError("", 401));
    return;
  }
  try {
    const data = await session(token)._req("GET", path);
    if (current !== version) return;
    if (Api.token !== token) return load("Вход изменился. Проверь аккаунт и файл заново.");
    if (!data || typeof data !== "object") throw new ApiError("");
    listing(data);
    if (notice) {
      details.tabIndex = -1;
      details.focus();
    }
    if (data.state !== "awaiting_confirmation") {
      terminal(data.state, data.detail);
      return;
    }
    const expires = Number.isSafeInteger(data.expires) ? data.expires * 1000 : NaN;
    if (!Number.isFinite(expires) || Date.now() >= expires) {
      terminal("expired");
      return;
    }
    if (![data.account, data.title, data.name].every(value => typeof value === "string" && value.trim()) ||
        !Number.isSafeInteger(data.cmid) || data.cmid <= 0 || !Number.isSafeInteger(data.size) || data.size <= 0 ||
        typeof data.sha256 !== "string" || !/^[\da-f]{64}$/i.test(data.sha256) ||
        typeof data.review_token !== "string" || !data.review_token.trim()) {
      unavailable(new ApiError(""));
      return;
    }
    if (locked) {
      terminal("unknown");
      return;
    }
    const review = { token, data, expires };
    snapshot = review;
    status.textContent = notice || "Проверь файл перед сдачей.";
    add(actions, "p", "Подтвердить до " + new Date(expires).toLocaleString("ru-RU")).className = "my-ai-review-deadline";
    const download = action("Скачать файл для проверки", () => save(review, download));
    action("Сдать этот файл", () => confirm(review), true);
    const cancellation = add(actions, "p", "");
    cancellation.className = "my-ai-privacy";
    add(cancellation, "a", "Отмена").href = "/app";
  } catch (error) {
    if (current === version) unavailable(error);
  }
}

function check(review) {
  if (!isCurrent(review)) {
    if (snapshot === review) load("Вход изменился. Проверь аккаунт и файл заново.");
    return false;
  }
  if (Date.now() >= review.expires) {
    terminal("expired");
    return false;
  }
  return true;
}

async function save(review, button) {
  if (!check(review)) return;
  button.disabled = true;
  try {
    const response = await fetch("/api/v1" + path + "/file", {
      headers: { Authorization: "Bearer " + review.token },
      cache: "no-store",
      redirect: "error",
    });
    if (!check(review)) return;
    if (!response.ok) throw new ApiError("", response.status);
    const bytes = await response.arrayBuffer();
    const hash = new Uint8Array(await crypto.subtle.digest("SHA-256", bytes));
    const hex = Array.from(hash, byte => byte.toString(16).padStart(2, "0")).join("");
    if (!check(review)) return;
    if (bytes.byteLength !== review.data.size || hex !== review.data.sha256.toLowerCase()) {
      clear();
      status.textContent = "Файл не совпал с данными отправки. Проверь его заново.";
      action("Проверить состояние", () => load());
      return;
    }
    // Всегда сохраняем исходник. Загруженный файл не исполняется в Капибаре.
    const url = URL.createObjectURL(new Blob([bytes], { type: "application/octet-stream" }));
    const link = document.createElement("a");
    link.href = url;
    link.download = review.data.name;
    document.body.append(link);
    link.click();
    link.remove();
    setTimeout(() => URL.revokeObjectURL(url), 30_000);
    status.textContent = "Файл проверен и передан на скачивание.";
  } catch (error) {
    if (!isCurrent(review)) return;
    if ([401, 403, 404, 410].includes(error.status)) unavailable(error);
    else status.textContent = "Не удалось скачать файл. Проверь интернет и попробуй ещё раз.";
  } finally {
    button.disabled = false;
  }
}

async function confirm(review) {
  if (!check(review) || locked) return;
  locked = true;
  snapshot = null;
  const current = version;
  actions.replaceChildren();
  status.textContent = "Отправляю файл…";
  try {
    const result = await session(review.token)._req("POST", path + "/confirm", {
      sha256: review.data.sha256,
      review_token: review.data.review_token,
    }, 90_000);
    if (current !== version) return;
    if (Api.token !== review.token) {
      await load("Вход изменился. Проверь состояние под текущим аккаунтом.");
      return;
    }
    terminal(result?.state, result?.detail);
    if (result?.state === "submitted") heading.focus();
  } catch (error) {
    if (current !== version) return;
    if (Api.token !== review.token) {
      await load("Вход изменился. Проверь состояние под текущим аккаунтом.");
      return;
    }
    if ([401, 403, 404, 410].includes(error.status)) unavailable(error);
    else terminal("unknown");
  }
}

if (!inTopWindow) status.textContent = "Открой ссылку подтверждения в отдельной вкладке.";
else if (!validOperation) status.textContent = "Ссылка подтверждения неполная. Открой её ещё раз.";
else {
  window.addEventListener("storage", () => {
    if (snapshot && Api.token !== snapshot.token) load("Вход изменился. Проверь аккаунт и файл заново.");
  });
  window.addEventListener("hashchange", () => location.reload());
  window.addEventListener("pageshow", event => {
    if (event.persisted) load();
  });
  load();
}
