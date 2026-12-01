// Запуск — последним, когда все части уже загружены — часть WebApp (раньше всё жило в одном index.html на 1945 строк).
// Файлы подключаются по порядку и делят глобальную область видимости.

if (NEED_LOGIN) showLogin();       // вне Telegram и без входа — сначала «Войти через Telegram»
else {
  renderSdoTile(readSdoTile());     // плитка «Баллы СДО»: сразу последнее сохранённое,
  loadToday().then(loadSdoTile);    // а свежее — после главной, не задерживая её
  initHomeAdd();
  initPwaHint();                    // PWA: экран «Домой» и уведомления (5.81)
  initOptional();
  renderChat();
  loadChatSubjects();
}

(function () {
  const q = new URLSearchParams(location.search).get("file");
  const sp = (tg && tg.initDataUnsafe && tg.initDataUnsafe.start_param) || "";
  const id = parseInt(q || (sp.startsWith("file_") ? sp.slice(5) : ""), 10);
  if (id) openFileFromLink(id);
})();

// Кнопка из уведомления бота открывает приложение сразу на нужном экране:
// ?tab=deadlines / files / chat / sdo / search / notify («Корнилов», keyboards.app_button).
(function () {
  const tab = new URLSearchParams(location.search).get("tab");
  const deepLink = tab || new URLSearchParams(location.search).get("file");
  if (NEED_LOGIN) return;
  if (!deepLink) maybeOnboard();      // из уведомления — сразу к делу, знакомство потом
  if (tab === "my-ai") window.addEventListener("DOMContentLoaded", openMyAi, {once:true});
  else if (tab === "sdo") openSdo();
  else if (tab === "notify") openNotify();
  else if (["deadlines", "files", "chat", "search"].includes(tab)) switchTab(tab);
})();

// Системная «Назад» Telegram и листы снизу: пока открыт лист (или меню
// «Ещё»), «Назад» закрывает его, а не уводит с экрана под ним. Свои
// обработчики экранов (папка, предмет СДО, расписание из поиска) на это
// время снимаются и потом возвращаются — Telegram вызывает все сразу.
(function () {
  if (!tg || !tg.BackButton) return;
  const NESTED = () => [closeFolder, sdoBack, closeTarget];
  let sheetBack = false;

  function closeTopSheet() {
    haptic();
    const more = document.getElementById("more-menu");
    if (more.classList.contains("open")) { toggleMore(false); return; }
    const open = document.querySelectorAll(".sheet-backdrop.open");
    if (open.length) open[open.length - 1].classList.remove("open");
  }

  // те же экраны с «Назад», что в switchTab/showSdoView (посещения — тоже экран СДО);
  // offClick перед onClick — чтобы один обработчик не встал дважды
  function restoreBack() {
    const active = (document.querySelector(".view.active") || {}).id || "";
    if (["view-subject", "view-tk", "view-pos", "view-task"].includes(active)) {
      tg.BackButton.offClick(sdoBack); tg.BackButton.onClick(sdoBack); tg.BackButton.show();
    } else if (active === "view-search" && document.getElementById("target-view").style.display === "block") {
      tg.BackButton.offClick(closeTarget); tg.BackButton.onClick(closeTarget); tg.BackButton.show();
    } else if (active === "view-files") syncFileBack();
    else tg.BackButton.hide();
  }

  function sync() {
    const anyOpen = !!document.querySelector(".sheet-backdrop.open, #more-menu.open");
    if (anyOpen && !sheetBack) {
      sheetBack = true;
      NESTED().forEach(fn => tg.BackButton.offClick(fn));
      tg.BackButton.onClick(closeTopSheet);
      tg.BackButton.show();
    } else if (!anyOpen && sheetBack) {
      sheetBack = false;
      tg.BackButton.offClick(closeTopSheet);
      restoreBack();
    }
  }

  const obs = new MutationObserver(sync);
  document.querySelectorAll(".sheet-backdrop, #more-menu").forEach(el => obs.observe(el, { attributes: true, attributeFilter: ["class"] }));
})();
