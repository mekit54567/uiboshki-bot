"use strict";
async function aiApi(path, method = "GET", body) {
  const session = JSON.parse(localStorage.getItem("flutter.uib_token") || "null");
  const headers = {"Content-Type":"application/json"};
  if (session) headers.Authorization = "Bearer "+session;
  const r = await fetch("/api/v1"+path,{method,headers,cache:"no-store",body:JSON.stringify(body)});
  const data = await r.json();
  if (!r.ok) throw Error(data.detail || "Не удалось выполнить запрос.");
  return data;
}
const consentParams = Object.fromEntries(new URLSearchParams(location.hash.slice(1)));
window.showMyAI(document.getElementById("panel"),aiApi,consentParams.client_id ? consentParams : null);
