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
    const claude = data.clients.find(client => client.id === "claude");
    const mcpUrl = data.mcp_url?.trim();
    if (chatgpt?.url?.trim() || (mcpUrl && (chatgpt?.manual === true || claude?.manual_ready === true))) {
      setLabel("Подключить AI-агента");
    }
  };
}
