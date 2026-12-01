"use strict";
Theme.apply();
const aiApi = (path, method = "GET", body) => Api._req(method, path, body);
const consentParams = Object.fromEntries(new URLSearchParams(location.hash.slice(1)));
window.showMyAI(document.getElementById("panel"),aiApi,consentParams.client_id ? consentParams : null);
