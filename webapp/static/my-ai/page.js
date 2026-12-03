"use strict";
Theme.apply();
// Экран OAuth может оказаться первым визитом в этом браузере.
Api.get("/meta").then(meta => {
  if (!meta.features) return;
  Theme.design2 = meta.features.design2 !== false;
  if (meta.features.design3) Theme.design3 = meta.features.design3;
  Theme.apply();
}).catch(() => {}); // без сети остаётся оформление устройства
matchMedia("(prefers-color-scheme: dark)").addEventListener("change", () => Theme.apply());
let overviewToken;
async function aiApi(path, method = "GET", body) {
  const token = Api.token;
  if (method === "GET") {
    overviewToken = token;
  } else if (token !== overviewToken) {
    const error = new Error("Аккаунт изменился");
    error.sessionChanged = true;
    throw error;
  }
  // Запрос использует именно проверенную сессию, даже если другая вкладка сменит её сейчас.
  const sessionApi = Object.create(Api, { token: { value: token } });
  return sessionApi._req(method, path, body);
}
const consentParams = Object.fromEntries(new URLSearchParams(location.hash.slice(1)));
if (!consentParams.client_id) {
  const nav = document.getElementById("my-ai-back");
  nav.innerHTML = backRow();
  nav.hidden = false;
  nav.querySelector("button").onclick = () => {
    const ref = document.referrer && new URL(document.referrer);
    if (ref && ref.origin === location.origin && /^\/app\/?$/.test(ref.pathname) && history.length > 1) history.back();
    else location.assign("/app?tab=more");
  };
}
window.showMyAI(document.getElementById("panel"),aiApi,consentParams.client_id ? consentParams : null);
