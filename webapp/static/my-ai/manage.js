"use strict";
window.showMyAI = async function (root, api, params = null) {
  const rights = {"study.read":"Расписание, дедлайны и баллы","files.read":"Материалы и файлы работ",
    "settings.write":"Изменение личных целей и напоминаний","submit.write":"Сдача работ в СДО"};
  function add(tag, text, parent = root) {
    const el = document.createElement(tag);
    el.textContent = text;
    parent.append(el);
    return el;
  }
  function link(label, url, parent = root) {
    const el = add("a",label,parent);
    el.href = url;
    el.target = "_blank";
    el.rel = "noopener noreferrer";
  }
  function button(label, action, parent = root) {
    const btn = add("button",label,parent);
    btn.onclick = async () => {
      btn.disabled = true;
      try { await action(); } catch (e) { add("p",e.message,parent); }
      finally { btn.disabled = false; }
    };
  }
  const reload = () => window.showMyAI(root,api,params);
  let data;
  root.replaceChildren();
  add("h1","Мой ИИ").classList.add("ttl");
  try { data = await api("/my-ai"); } catch (e) {
    add("p", e.status === 404
      ? "Раздел пока недоступен на сервере. Попробуй позже." : e.message);
    if (e.status === 401) link("Войти в Капибару в соседней вкладке","/app");
    button(e.status === 401 ? "Я вошёл — продолжить" : "Повторить",reload);
    return;
  }
  add("p","Аккаунт: "+data.account);
  if (!data.eligible) add("p","Подключение для этого аккаунта сейчас недоступно.");
  if (data.promo_end && Date.now() < data.promo_end*1000)
    add("p","Общий период доступа заканчивается "+new Date(data.promo_end*1000).toLocaleDateString("ru-RU")+".");
  if (params) {
    const provider = data.clients.find(p => p.id === params.client_id);
    if (!provider || !data.eligible) return;
    add("h2","Разрешения для "+provider.name);
    add("p","Выбранный сервис сможет запрашивать отмеченные данные. Скачанные копии файлов останутся у получателя.");
    const choices = [];
    for (const scope of (params.scope || Object.keys(rights).join(" ")).split(" ")) {
      if (!rights[scope]) continue;
      const label = add("label","");
      const box = document.createElement("input");
      box.type = "checkbox"; box.value = scope; box.checked = scope === "study.read";
      label.append(box,document.createTextNode(rights[scope]));
      choices.push(box);
    }
    link("Как обрабатываются данные","/privacy");
    button("Разрешить",async () => {
      const scopes = choices.filter(b=>b.checked).map(b=>b.value);
      if (!scopes.length) throw Error("Выбери хотя бы одно разрешение.");
      const result = await api("/my-ai/consent","POST",{params,scopes});
      location.replace(result.redirect);
    });
    button("Отмена",async()=>{
      const result = await api("/my-ai/consent","POST",{params,scopes:[]});
      location.replace(result.redirect);
    });
    return;
  }
  for (const p of data.clients) {
    const row = add("section","");
    add("h2",p.name,row); add("p",p.details,row);
    const grant = data.connections.find(g=>g.client === p.id);
    if (grant) {
      add("p",grant.scopes.split(" ").map(s=>rights[s]).filter(Boolean).join(" · "),row);
      if (grant.last_used) add("p","Последнее обращение: "+new Date(grant.last_used*1000).toLocaleString("ru-RU"),row);
      for (const scope of grant.scopes.split(" ").filter(s=>s.endsWith(".write")))
        button("Отключить: "+rights[scope],async()=>{
          await api("/my-ai/"+p.id+"?remove_scope="+scope,"DELETE"); await reload();
        },row);
      button("Отозвать подключение",async()=>{await api("/my-ai/"+p.id,"DELETE"); await reload();},row);
    }
    if (data.eligible && p.manual) {
      add("p","В настройках удалённого MCP укажи адрес ниже. Если клиент запрашивает Client ID, введи "+p.id+".",row);
      add("code",data.mcp_url,row);
      button("Скопировать адрес",()=>navigator.clipboard.writeText(data.mcp_url),row);
    }
    if (data.eligible && p.url) link(grant ? "Открыть ИИ" : "Подключить",p.url,row);
  }
  if (data.history.length) add("h2","Последние действия");
  for (const item of data.history)
    add("p",new Date(item.created*1000).toLocaleString("ru-RU")+" · "+item.client+" · "+item.tool+" · "+item.state);
};
