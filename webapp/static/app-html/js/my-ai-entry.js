"use strict";

// Обе веб-оболочки показывают приглашение только после свежего ответа для текущего входа.
function makeMyAiEntryRefresh(readOverview, setLabel) {
  let latest = 0;
  return async function refresh() {
    const request = ++latest;
    setLabel("ИИ-помощники");
    const data = await readOverview().catch(() => null);
    if (request !== latest || data?.eligible !== true || !Array.isArray(data.connections) || data.connections.length) return;
    if (!Array.isArray(data.clients)) return;
    const chatgpt = data.clients.find(client => client.id === "chatgpt");
    if (chatgpt?.url?.trim() || (chatgpt?.manual === true && data.mcp_url?.trim())) {
      setLabel("Подключить AI-агента");
    }
  };
}
