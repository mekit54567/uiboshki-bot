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
const aiApi = (path, method = "GET", body) => Api._req(method, path, body);
const consentParams = Object.fromEntries(new URLSearchParams(location.hash.slice(1)));
window.showMyAI(document.getElementById("panel"),aiApi,consentParams.client_id ? consentParams : null);
