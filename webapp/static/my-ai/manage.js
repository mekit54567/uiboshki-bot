"use strict";
// ChatGPT исключает такие ссылки из Universal Links на iOS.
const CHATGPT_PLUGINS_URL = "https://chatgpt.com/plugins?no_universal_links=1";
// Claude использует фрагмент для исключения из Universal Links.
const CLAUDE_SETTINGS_URL = "https://claude.ai/customize/connectors#no_universal_links";

window.showMyAI = async function (root, api, params = null, focusClient = null) {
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
    return el;
  }
  function button(label, action, parent = root) {
    const btn = add("button",label,parent);
    btn.type = "button";
    btn.onclick = async () => {
      btn.disabled = true;
      try {
        await action();
      } catch (error) {
        if (error.sessionChanged) await reviewAccount();
        else if (error.status === 401) showLogin().focus();
        else add("p", error.message, parent);
      } finally { btn.disabled = false; }
    };
    return btn;
  }
  function copyValue(title, value, label, message, parent) {
    const field = add("div", "", parent);
    field.className = "my-ai-copy-field";
    add("span", title, field).className = "my-ai-copy-label";
    add("code", value, field).className = "my-ai-copy-value";
    const copy = button(label, async () => {
      status.textContent = "";
      try {
        await navigator.clipboard.writeText(value);
        status.textContent = message;
      } catch {
        status.textContent = "Не удалось скопировать. Выдели значение и скопируй вручную.";
      }
    }, field);
    copy.className = "my-ai-secondary-link";
    const status = add("span", "", field);
    status.className = "my-ai-copy-status";
    status.setAttribute("role", "status");
  }

  function setupStep(steps, title, description = "") {
    const step = add("li", "", steps);
    add("strong", title, step).className = "my-ai-step-title";
    if (description) add("p", description, step);
    return step;
  }

  const reload = client => window.showMyAI(root, api, params, client);
  async function reviewAccount() {
    await reload();
    const identity = root.querySelector(".my-ai-account");
    if (!identity) {
      root.querySelector("a, button")?.focus();
      return;
    }
    const note = add("p", "Вход изменился. Проверь аккаунт и выбери действие ещё раз.");
    identity.after(note);
    note.id = "my-ai-account-change";
    identity.setAttribute("aria-describedby", note.id);
    identity.tabIndex = -1;
    identity.focus();
  }
  let data;
  const expanded = new Set(
    Array.from(root.querySelectorAll("details[data-client][open]"), row => row.dataset.client)
  );
  root.replaceChildren();
  const heading = add("h1", params ? "Доступ" : "Подключение ");
  if (!params) add("span", "AI-агента", heading).className = "my-ai-title-word";
  heading.classList.add("ttl");
  if (!params) {
    add("p", "Подключи свой ИИ, чтобы спрашивать про расписание, дедлайны и баллы.").className = "bd my-ai-intro";
    add("p", "При подключении уже отмечено чтение этих данных. Файлы разрешаешь отдельно. Сдачу работ можно разрешить, если её включили для сервиса.").className = "bd mut my-ai-intro my-ai-hint";
  }
  function showLogin() {
    if (params) heading.textContent = "Доступ";
    root.replaceChildren(heading);
    add("p", "Вход устарел — войди снова.");
    const login = link("Войти в Капибару в соседней вкладке", "/app");
    button("Я вошёл — продолжить", reload);
    return login;
  }
  try { data = await api("/my-ai"); } catch (e) {
    if (e.status === 401) {
      showLogin();
      return;
    }
    add("p", e.status === 404
      ? "Раздел пока недоступен на сервере. Попробуй позже." : e.message);
    button("Повторить", reload);
    return;
  }
  add("p","Аккаунт: "+data.account).className = params ? "my-ai-account" : "my-ai-account my-ai-account-summary";
  if (!data.eligible) {
    add("p", params ? "Подключение для этого аккаунта сейчас недоступно."
      : "Для этого аккаунта подключение пока недоступно.");
  }
  if (data.promo_end && Date.now() < data.promo_end * 1000) {
    const end = new Date(data.promo_end * 1000).toLocaleString("ru-RU", {
      dateStyle: "long", timeStyle: "short", timeZone: "Europe/Moscow",
    });
    add("p", `Общий доступ до ${end} МСК.`).className = "bd mut my-ai-hint";
  }
  if (params) {
    const provider = data.clients.find(p => p.id === params.client_id);
    if (!provider) return;
    heading.textContent = provider.name;
    const choices = [];
    const pilot = provider.id === "chatgpt" ? data.submission_pilot : null;
    const confirmedSubmission = provider.id === "chatgpt" && data.submission_confirmation === true;
    let fieldset;
    if (data.eligible) {
      add("p", "Выбери, что разрешить при подключении к Капибаре.");
      const hints = {
        "study.read": "Только чтение. Выбрано по умолчанию.",
        "files.read": "Отметь отдельно, чтобы сервис мог читать файлы и сохранять копии.",
        "submit.write": confirmedSubmission
          ? "ChatGPT подготовит файл. Отправку в СДО ты подтверждаешь в Капибаре."
          : "Работы можно отправлять, только если для сервиса включена сдача.",
      };
      fieldset = add("fieldset", "");
      fieldset.className = "my-ai-rights";
      add("legend", "Разрешения", fieldset);
      const requestedScopes = new Set((params.scope || Object.keys(rights).join(" ")).split(" "));
      if (confirmedSubmission) requestedScopes.add("submit.write");
      for (const scope of requestedScopes) {
        if (!rights[scope]) continue;
        if (scope === "submit.write" && pilot && !pilot.tag) continue;
        const label = add("label", "", fieldset);
        const box = document.createElement("input");
        box.type = "checkbox";
        box.value = scope;
        box.checked = scope === "study.read";
        label.append(box);
        const caption = add("span", rights[scope], label);
        if (hints[scope]) {
          const hint = add("small", hints[scope], caption);
          hint.id = "my-ai-hint-" + choices.length;
          box.setAttribute("aria-label", rights[scope]);
          box.setAttribute("aria-describedby", hint.id);
        }
        choices.push(box);
      }
      add("p", `Права можно отозвать в разделе «Подключение AI-агента». Открой «Ещё» → «Подключить AI-агента», выбери ${provider.name} и нажми «Отозвать подключение». Чтобы добавить права, повтори подключение из сервиса.`);
      if (provider.id === "chatgpt") {
        const note = add("p", "С настройкой «Разрешить чтение данных» ChatGPT читает без вопросов и спрашивает перед изменениями. «Разрешить все действия» убирает эти запросы. Доступ к Капибаре задают флажки выше. ");
        link("О\u00a0разрешениях ChatGPT", "https://help.openai.com/en/articles/20001495-managing-app-permissions-in-chatgpt", note);
      }
      if (pilot?.tag && choices.some(box => box.value === "submit.write")) {
        add("p", "Только для задания №" + pilot.cmid + ". Каждый файл ты подтверждаешь в Капибаре перед сдачей.");
      }
      const privacy = add("p", "");
      privacy.className = "my-ai-privacy";
      link("Как обрабатываются данные", "/privacy", privacy);
      const privacyLink = privacy.firstElementChild;
      privacyLink.setAttribute("aria-describedby", "my-ai-new-tab");
      const newTab = add("span", "Откроется в новой вкладке", privacy);
      newTab.id = "my-ai-new-tab";
    }

    const actions = add("div", "");
    actions.className = "my-ai-actions";
    const approve = data.eligible ? add("button", "Привязать", actions) : null;
    if (approve) {
      approve.className = "my-ai-primary";
      approve.type = "button";
    }
    const cancel = add("button", "Отмена", actions);
    cancel.type = "button";
    const feedback = add("p", "");
    feedback.className = "my-ai-error";
    feedback.setAttribute("role", "alert");

    let pending = false;
    function setDisabled(disabled) {
      cancel.disabled = disabled;
      if (approve) approve.disabled = disabled;
      if (fieldset) fieldset.disabled = disabled;
    }
    async function finish(scopes, trigger) {
      if (pending) return;
      feedback.textContent = "";
      pending = true;
      setDisabled(true);
      try {
        const body = { params, scopes };
        if (scopes.includes("submit.write") && pilot?.tag) body.pilot_tag = pilot.tag;
        const result = await api("/my-ai/consent", "POST", body);
        location.replace(result.redirect);
      } catch (error) {
        if (error.sessionChanged) {
          await reviewAccount();
          return;
        }
        if (error.status === 401) {
          showLogin().focus();
          return;
        }
        pending = false;
        setDisabled(false);
        feedback.textContent = "Не удалось завершить подключение. Попробуй ещё раз.";
        trigger.focus();
      }
    }
    if (approve) {
      approve.onclick = () => {
        const scopes = choices.filter(box => box.checked).map(box => box.value);
        if (scopes.length) return finish(scopes, approve);
        feedback.textContent = "Выбери хотя бы одно разрешение.";
        choices[0]?.focus();
      };
    }
    cancel.onclick = () => finish([], cancel);
    return;
  }
  const publicClients = [{ id: "chatgpt", name: "ChatGPT" }, { id: "claude", name: "Claude" }];
  const byClient = new Map(data.clients.map(client => [client.id, client]));
  const byGrant = new Map(data.connections.map(grant => [grant.client, grant]));
  let focusTarget = heading;

  function renderClient(p, grant, parent = root) {
    const chatgpt = p.id === "chatgpt";
    const address = chatgpt && p.manual === true && data.mcp_url?.trim();
    const listing = chatgpt && p.url?.trim();
    const configured = address || listing;
    const claudeAddress = p.id === "claude" && !grant && data.eligible === true &&
      p.manual_ready === true && data.mcp_url?.trim();
    const pending = p.id === "claude" && !grant && !claudeAddress;
    const details = chatgpt && p.details && p.details !== "Подключение проходит проверку" ? p.details : "";
    const staticCard = pending || (chatgpt && !grant && (!data.eligible || !configured) && !details);
    const status = grant ? "Подключено"
      : (chatgpt || p.id === "claude") && !data.eligible ? "Доступ пока закрыт"
      : pending ? "Проверяем подключение"
      : configured || claudeAddress ? "Можно подключить" : "Подключение готовится";

    const card = add(staticCard ? "div" : "details", "", parent);
    card.classList.add("my-ai-client");
    card.dataset.client = p.id;
    const summary = add(staticCard ? "div" : "summary", "", card);
    summary.className = "my-ai-client-heading";
    add("strong",p.name,summary);
    add("small"," " + status,summary);
    if (p.id === focusClient) {
      if (staticCard) summary.tabIndex = -1;
      focusTarget = summary;
    }
    if (staticCard) return;
    card.open = expanded.has(p.id);

    const row = add("div", "", card);
    row.className = "my-ai-client-body";
    if (details) add("p", details, row);
    if (grant) {
      const connectionPath = "/my-ai/" + encodeURIComponent(p.id);
      add("strong", "Выданные права", row);
      const list = add("ul", "", row);
      list.className = "my-ai-granted";
      for (const scope of grant.scopes.split(" ").filter(Boolean)) add("li", rights[scope] || scope, list);
      if (grant.last_used) add("p","Последнее обращение: "+new Date(grant.last_used*1000).toLocaleString("ru-RU"),row);
      for (const scope of grant.scopes.split(" ").filter(s=>s.endsWith(".write")))
        button("Отключить: " + (rights[scope] || scope), async()=>{
          await api(connectionPath + "?remove_scope=" + scope, "DELETE"); await reload(p.id);
        },row);
      button("Отозвать подключение",async()=>{await api(connectionPath, "DELETE"); await reload(p.id);},row);
    }
    if (data.eligible && address) {
      const guide = grant ? add("details", "", row) : row;
      if (grant) {
        guide.className = "my-ai-reconnect";
        add("summary", "Как подключить ещё раз", guide);
        add("p", "В новом чате того же аккаунта ChatGPT выбери уже подключённый плагин. Повторное подключение заменит предыдущий доступ ChatGPT к Капибаре.", guide);
      }
      const steps = add("ol", "", guide);
      steps.className = "my-ai-setup";
      const first = setupStep(steps, "Настройки в браузере");
      link("Открыть плагины ChatGPT", CHATGPT_PLUGINS_URL, first).className = "my-ai-settings-link";
      const second = setupStep(steps, "Добавь Капибару",
        "Нажми «Добавить» → «Добавить пользовательский сервер MCP». Назови плагин «Капибара». Вставь адрес ниже в поле «URL-адрес сервера» и выбери OAuth.");
      copyValue("URL-адрес сервера MCP", address, "Скопировать адрес MCP", "Адрес скопирован.", second);
      setupStep(steps, "Разреши доступ",
        "Подтверди предупреждение и нажми «Создать как плагин». Войди в Капибару и выбери, что разрешить ChatGPT.");
      link("Справка OpenAI", "https://help.openai.com/en/articles/12584461-connecting-custom-mcp-servers-in-chatgpt",
        guide).className = "my-ai-secondary-link";
      const browserFallback = add("details", "", guide);
      browserFallback.className = "my-ai-reconnect";
      add("summary", "Если открылось приложение", browserFallback);
      add("p", "Открой Safari или другой браузер и вставь эту ссылку в адресную строку.", browserFallback);
      copyValue("Ссылка на плагины ChatGPT", CHATGPT_PLUGINS_URL, "Скопировать ссылку для браузера",
        "Ссылка на плагины скопирована.", browserFallback);
    }
    if (claudeAddress) {
      const steps = add("ol", "", row);
      steps.className = "my-ai-setup";
      const first = setupStep(steps, "Настройки в браузере");
      link("Открыть настройки Claude", CLAUDE_SETTINGS_URL, first).className = "my-ai-settings-link";
      copyValue("Ссылка на настройки", CLAUDE_SETTINGS_URL, "Скопировать ссылку",
        "Ссылка на настройки Claude скопирована.", first);
      const second = setupStep(steps, "Добавь Капибару",
        "Нажми Add → Custom → Web (или Add custom connector). Укажи имя «Капибара» и адрес MCP, затем продолжи с OAuth.");
      copyValue("Адрес MCP", claudeAddress, "Скопировать адрес", "Адрес скопирован.", second);
      add("p", "В OAuth client выбери Automatic registration (DCR). Если регистрация не проходит, выбери Use your own OAuth client и введи Client ID. Client Secret оставь пустым.", second);
      copyValue("Client ID", "claude", "Скопировать Client ID", "Client ID скопирован.", second);
      setupStep(steps, "Разреши доступ", "Нажми Add, затем Connect. В Капибаре выбери, что разрешить Claude.");
    }
    if (data.eligible && listing) link(grant ? "Открыть ИИ" : "Подключить", listing, row);
  }

  for (const client of publicClients) {
    renderClient(byClient.get(client.id) || client, byGrant.get(client.id));
  }
  const legacyGrants = data.connections.filter(grant => !publicClients.some(client => client.id === grant.client));
  if (legacyGrants.length) {
    const issued = add("section", "");
    add("h2", "Выданный доступ", issued);
    for (const grant of legacyGrants) {
      renderClient(byClient.get(grant.client) || { id: grant.client, name: grant.client }, grant, issued);
    }
  }
  if (focusClient) {
    if (focusTarget === heading) heading.tabIndex = -1;
    focusTarget.focus();
  }
  if (data.history.length) add("h2","Последние действия");
  for (const item of data.history)
    add("p", new Date(item.created * 1000).toLocaleString("ru-RU") + " · " +
      (data.clients.find(client => client.id === item.client)?.name || item.client) + " · " + item.tool + " · " + item.state);
};
