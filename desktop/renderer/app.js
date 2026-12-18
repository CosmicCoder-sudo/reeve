// Reeve desktop renderer: tabs Диалог / Сессии / История + Настройки.
// All network goes through window.reeve.rpc (main process fetch).

const $ = (id) => document.getElementById(id);

const state = {
  sessionId: null,
  sending: false,
};

async function call(method, params) {
  const outcome = await window.reeve.rpc(method, params);
  if (!outcome.ok) throw new Error(outcome.error);
  return outcome.result;
}

function escapeHtml(text) {
  const div = document.createElement("div");
  div.textContent = text;
  return div.innerHTML;
}

// ------------------------------------------------------------------ tabs

document.querySelectorAll("nav .tab").forEach((button) => {
  button.addEventListener("click", () => showTab(button.dataset.tab));
});

function showTab(name) {
  document.querySelectorAll("nav .tab").forEach((b) =>
    b.classList.toggle("active", b.dataset.tab === name)
  );
  document.querySelectorAll(".tab-page").forEach((page) =>
    page.classList.toggle("active", page.id === `tab-${name}`)
  );
  if (name === "sessions") refreshSessions();
}

// ------------------------------------------------------------------ chat

function addMessage(role, text, meta) {
  const node = document.createElement("div");
  node.className = `msg ${role}`;
  node.innerHTML = escapeHtml(text) + (meta ? `<span class="meta">${escapeHtml(meta)}</span>` : "");
  $("messages").appendChild(node);
  $("messages").scrollTop = $("messages").scrollHeight;
  return node;
}

function setSessionLabel(text) {
  $("session-label").textContent = text;
}

async function sendCurrent() {
  const input = $("input");
  const text = input.value.trim();
  if (!text || state.sending) return;
  state.sending = true;
  input.value = "";
  addMessage("user", text);
  const typing = $("typing");
  typing.classList.remove("hidden");

  try {
    const params = { text };
    if (state.sessionId) params.session_id = state.sessionId;
    const reply = await call("chat.send", params);
    state.sessionId = reply.session_id;
    setSessionLabel(`сессия ${reply.session_id.slice(0, 8)}`);
    const usage = reply.usage || {};
    addMessage("assistant", reply.reply || "(пустой ответ)",
      `токены: ${usage.total_tokens ?? 0} · ${reply.completed ? "" : "не завершено: " + reply.exit_reason}`);
  } catch (error) {
    addMessage("assistant", `Ошибка: ${error.message}`);
  } finally {
    typing.classList.add("hidden");
    state.sending = false;
  }
}

$("send").addEventListener("click", sendCurrent);
$("input").addEventListener("keydown", (event) => {
  if (event.key === "Enter" && !event.shiftKey) {
    event.preventDefault();
    sendCurrent();
  }
});
$("new-chat").addEventListener("click", () => {
  state.sessionId = null;
  $("messages").innerHTML = "";
  setSessionLabel("новый диалог");
});

// --------------------------------------------------------------- sessions

$("sessions-refresh").addEventListener("click", refreshSessions);

async function refreshSessions() {
  const list = $("sessions-list");
  list.innerHTML = "";
  let sessions = [];
  try {
    sessions = await call("sessions.list", { limit: 30 });
  } catch (error) {
    list.innerHTML = `<div class="item"><div class="snippet">Ошибка: ${escapeHtml(error.message)}</div></div>`;
    return;
  }
  if (!sessions.length) {
    list.innerHTML = '<div class="item"><div class="snippet">Сессий пока нет.</div></div>';
    return;
  }
  for (const session of sessions) {
    const node = document.createElement("div");
    node.className = "item";
    node.innerHTML =
      `<div class="title">${escapeHtml(session.id.slice(0, 8))} · ${escapeHtml(session.mode)}</div>` +
      `<div class="snippet">${escapeHtml(session.created_at.replace("T", " "))} · ${escapeHtml(session.model)}</div>`;
    node.addEventListener("click", () => openSession(session.id));
    list.appendChild(node);
  }
}

async function openSession(sessionId) {
  state.sessionId = sessionId;
  setSessionLabel(`сессия ${sessionId.slice(0, 8)}`);
  showTab("chat");
  $("messages").innerHTML = "";
  let messages = [];
  try {
    messages = await call("sessions.messages", { session_id: sessionId, limit: 30 });
  } catch (error) {
    addMessage("assistant", `Ошибка: ${error.message}`);
    return;
  }
  for (const message of messages) {
    if (message.role === "system") continue;
    addMessage(message.role, message.content || "(инструмент)");
  }
  try {
    const usage = await call("usage.summary", { session_id: sessionId });
    $("session-usage") && ($("session-usage").textContent =
      `токены всего: ${usage.total_tokens} · вызовов API: ${usage.api_calls}`);
  } catch {
    /* сводка не критична */
  }
  // Подробности сессии показываем в панели Сессий при возврате.
  const details = $("session-details");
  details.classList.remove("hidden");
  $("session-title").textContent = `Сессия ${sessionId.slice(0, 8)}`;
  const box = $("session-messages");
  box.innerHTML = "";
  for (const message of messages) {
    if (message.role === "system") continue;
    const node = document.createElement("div");
    node.className = `msg ${message.role}`;
    node.innerHTML = escapeHtml((message.content || "").slice(0, 400));
    box.appendChild(node);
  }
}

// ---------------------------------------------------------------- history

$("history-search").addEventListener("click", searchHistory);
$("history-query").addEventListener("keydown", (event) => {
  if (event.key === "Enter") searchHistory();
});

async function searchHistory() {
  const query = $("history-query").value.trim();
  const box = $("history-results");
  box.innerHTML = "";
  if (!query) return;
  let hits = [];
  try {
    hits = await call("sessions.search", { query, limit: 30 });
  } catch (error) {
    box.innerHTML = `<div class="item"><div class="snippet">Ошибка: ${escapeHtml(error.message)}</div></div>`;
    return;
  }
  if (!hits.length) {
    box.innerHTML = '<div class="item"><div class="snippet">Совпадений нет.</div></div>';
    return;
  }
  for (const hit of hits) {
    const highlighted = escapeHtml(hit.snippet)
      .replaceAll("»", "<b>")
      .replaceAll("«", "</b>");
    const node = document.createElement("div");
    node.className = "item";
    node.innerHTML =
      `<div class="title">${escapeHtml(hit.session_id.slice(0, 8))} · ${escapeHtml(hit.role)} · ${escapeHtml(hit.created_at.replace("T", " "))}</div>` +
      `<div class="snippet">${highlighted}</div>`;
    node.addEventListener("click", () => openSession(hit.session_id));
    box.appendChild(node);
  }
}

// --------------------------------------------------------------- settings

$("open-settings").addEventListener("click", async () => {
  const settings = await window.reeve.getSettings();
  $("set-url").value = settings.serverUrl;
  $("set-token").value = settings.token;
  $("ping-result").textContent = "";
  $("settings-modal").classList.remove("hidden");
});

$("settings-cancel").addEventListener("click", () =>
  $("settings-modal").classList.add("hidden")
);

$("settings-save").addEventListener("click", async () => {
  await window.reeve.saveSettings({
    serverUrl: $("set-url").value.trim(),
    token: $("set-token").value.trim(),
  });
  $("settings-modal").classList.add("hidden");
});

$("settings-test").addEventListener("click", async () => {
  await window.reeve.saveSettings({
    serverUrl: $("set-url").value.trim(),
    token: $("set-token").value.trim(),
  });
  $("ping-result").textContent = "Проверяю…";
  try {
    const info = await call("ping");
    $("ping-result").textContent =
      `✓ Reeve ${info.version} · модель ${info.model} · провайдер ${info.provider}`;
  } catch (error) {
    $("ping-result").textContent = `✗ ${error.message}`;
  }
});
