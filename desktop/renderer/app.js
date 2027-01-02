// Reeve desktop renderer: сайдбар с сессиями, диалог, история, настройки.
// Вся сеть — через window.reeve.rpc (fetch в главном процессе).

const $ = (id) => document.getElementById(id);

const state = {
  sessionId: null,
  sending: false,
  sessionTitles: {},  // session id → owner-set title (for the topbar)
  sessions: [],       // the last rendered listing — source for menu actions
  projects: [],       // named folders (workdir) the owner works in
  pendingWorkdir: null,  // a fresh dialog bound to a project folder
  showArchived: false,   // the task list shows archived sessions
  modelName: "",         // the model of the current dialog
  dialogEpoch: 0,        // bumped by every dialog switch; a turn checks it
  turnId: null,          // the running turn (the send button stops it)
  pendingImages: [],     // data-URLs attached to the next message (vision)
  eventWatermark: new Map(), // session key → {epoch, seq} for the replay
  guardMode: "strict",       // the guard chip label follows the UI language
};

const MAX_PENDING_IMAGES = 4;

// ------------------------------------------------------------- изображения

function renderPendingImages() {
  const box = $("composer-images");
  if (!state.pendingImages.length) {
    box.classList.add("hidden");
    box.innerHTML = "";
    return;
  }
  box.classList.remove("hidden");
  box.innerHTML = state.pendingImages
    .map((url, index) => `
      <span class="composer__thumb">
        <img src="${url}" alt="прикреплённая картинка ${index + 1}" />
        <button type="button" class="composer__thumb-remove" data-index="${index}"
                title=tr("composer.removeImage")>×</button>
      </span>`)
    .join("");
}

function addPendingImages(files) {
  for (const file of files) {
    if (state.pendingImages.length >= MAX_PENDING_IMAGES) break;
    if (!file.type || !file.type.startsWith("image/")) continue;
    const reader = new FileReader();
    reader.onload = () => {
      if (state.pendingImages.length >= MAX_PENDING_IMAGES) return;
      state.pendingImages.push(String(reader.result));
      renderPendingImages();
    };
    reader.readAsDataURL(file);
  }
}

$("composer-images").addEventListener("click", (event) => {
  const button = event.target.closest(".composer__thumb-remove");
  if (!button) return;
  state.pendingImages.splice(Number(button.dataset.index), 1);
  renderPendingImages();
});

$("attach-btn").addEventListener("click", () => $("image-file").click());
$("image-file").addEventListener("change", (event) => {
  addPendingImages([...event.target.files]);
  event.target.value = "";  // the same file can be attached twice
});

$("prompt").addEventListener("paste", (event) => {
  // Скриншот из буфера вставляется как картинка, не как текст пути.
  const files = [...(event.clipboardData?.files || [])].filter((f) => f.type.startsWith("image/"));
  if (!files.length) return;
  event.preventDefault();
  addPendingImages(files);
});

async function call(method, params) {
  const outcome = await window.reeve.rpc(method, params);
  if (!outcome.ok) throw new Error(outcome.error);
  return outcome.result;
}

function escapeHtml(text) {
  const div = document.createElement("div");
  div.textContent = text == null ? "" : String(text);
  return div.innerHTML;
}

// --------------------------------------------------------- соединение

function setConnection(ok, text) {
  const dot = $("conn-dot");
  dot.className = "dot " + (ok ? "dot--green" : "dot--orange");
  $("conn-text").textContent = text;
}

async function ping() {
  try {
    const info = await call("ping");
    setConnection(true, `${info.provider} · ${info.model}`);
    $("model-name").textContent = info.model;
    state.modelName = info.model;
    $("menu-version").textContent = `v${info.version}`;
    $("menu-model").textContent = tr("menu.modelLine", { model: info.model, provider: info.provider });
    // The reeve-cloud gate: the login overlay appears while the engine
    // refuses gated calls and disappears the moment the device passes.
    if (info.authRequired) {
      showAuthOverlay(info.cloudUrl);
    } else {
      hideAuthOverlay();
    }
    if (info.workdir) {
      const name = String(info.workdir).split("/").pop() || String(info.workdir);
      $("ctx-workdir-name").textContent = name;
      $("ctx-workdir").title = String(info.workdir);
      setPanelWorkdir(String(info.workdir));
    }
    // Open-request replay: a guard question that was pending while this
    // window (re)loaded is offered again — the card never dies with the
    // renderer.
    try {
      const open = await call("chat.open_requests");
      if (Array.isArray(open) && open.length) {
        showGuardQuestion({ id: open[0].id, question: open[0].question });
      }
    } catch (_) { /* older server without replay — fine */ }
    return true;
  } catch (error) {
    setConnection(false, error.message);
    return false;
  }
}

// --------------------------------------------------------- навигация

function showSessionsMode() {
  $("list-title").textContent = "Список задач";
  $("search-row").classList.add("hidden");
  renderSessions();
}

$("nav-new").addEventListener("click", (event) => {
  event.preventDefault();
  newChat();
});
$("topbar-new").addEventListener("click", newChat);

$("nav-sessions").addEventListener("click", (event) => {
  event.preventDefault();
  showSessionsMode();
});

$("nav-history").addEventListener("click", (event) => {
  event.preventDefault();
  $("list-title").textContent = "Поиск по истории";
  closeProjectsBody();
  $("search-row").classList.remove("hidden");
  $("search-input").focus();
});

$("nav-settings").addEventListener("click", (event) => {
  event.preventDefault();
  openSettings();
});
$("topbar-settings").addEventListener("click", openSettings);
$("menu-settings").addEventListener("click", () => {
  setMenu(false);
  openSettings();
});
$("menu-ping").addEventListener("click", () => {
  setMenu(false);
  ping();
});
$("menu-usage").addEventListener("click", async () => {
  setMenu(false);
  if (!state.sessionId) {
    $("conn-text").textContent = "Текущая сессия пуста";
    return;
  }
  try {
    const usage = await call("usage.summary", { session_id: state.sessionId });
    $("conn-text").textContent =
      `токены: ${usage.total_tokens} · вызовов: ${usage.api_calls}`;
  } catch (error) {
    $("conn-text").textContent = error.message;
  }
});
$("ping-btn").addEventListener("click", ping);

// --------------------------------------------------------- вид: старт/диалог

function setView(view) {
  document.querySelector(".main").dataset.view = view;
}

async function newChat() {
  state.sessionId = null;
  state.pendingWorkdir = null;
  state.dialogEpoch += 1;
  localStorage.removeItem("reeve.lastSession");  // reload остаётся в новом диалоге
  clearMessageQueue();  // очередь сообщений принадлежит конкретному диалогу
  // Настоящее новое окружение: сервер строит чистый цикл, а не возвращает
  // в общий диалог с его длинным контекстом.
  try {
    const created = await call("chat.new");
    state.sessionId = created.session_key;
  } catch {
    // сервер без chat.new (старый) — обычный путь, история продолжится
  }
  $("ctx-workdir-name").textContent = "Reeve";
  $("topbar-title").textContent = "Новый диалог";
  $("stream-inner").innerHTML = "";
  $("turn-chip").classList.add("hidden");
  refreshEmptyChatState();
  scheduleRailRebuild();
  setView("start");
}

// ------------------------------------------- пустое состояние диалога

// Подсказки пустого диалога: клик наполняет композер, отправка за вами.
// Пул больше витрины: каждый пустой диалог показывает свою тройку.
const EMPTY_CHAT_IDEAS = [
  "Что ты умеешь? Покажи инструменты и как работает страж подтверждений.",
  "Найди в истории диалогов всё о моих проектах и сделай выжимку.",
  "Посчитай расход токенов за неделю и скажи, где я трачу больше всего.",
  "Прочитай config.toml в рабочей папке и объясни, что я могу настроить.",
  "Составь список файлов рабочей папки и кратко опиши, зачем каждый.",
  "Объясни разницу между режимами стража: строгий, с подтверждением, свободный.",
  "Что происходит с моими диалогами: где они хранятся и как их чистить?",
  "Проверь здоровье системы: doctor кратко, только проблемы.",
];

function pickIdeas(pool, count) {
  const copy = [...pool];
  for (let i = copy.length - 1; i > 0; i -= 1) {
    const j = Math.floor(Math.random() * (i + 1));
    [copy[i], copy[j]] = [copy[j], copy[i]];
  }
  return copy.slice(0, count);
}

function refreshEmptyChatState() {
  const stream = $("stream-inner");
  if (!stream || stream.children.length) {
    removeEmptyChatState();
    return;
  }
  const block = document.createElement("div");
  block.className = "chat-empty";
  block.id = "chat-empty-state";
  const title = document.createElement("div");
  title.className = "chat-empty__title";
  title.textContent = $("greeting")?.textContent || tr("empty.title");
  const hint = document.createElement("div");
  hint.className = "chat-empty__hint";
  hint.textContent = tr("empty.hint");
  const ideas = document.createElement("div");
  ideas.className = "chat-empty__ideas";
  for (const prompt of pickIdeas(EMPTY_CHAT_IDEAS, 3)) {
    const button = document.createElement("button");
    button.type = "button";
    button.className = "chat-empty__idea";
    button.textContent = prompt;
    button.addEventListener("click", () => {
      const field = $("prompt");
      field.value = prompt;
      field.dispatchEvent(new Event("input", { bubbles: true }));
      field.focus({ preventScroll: true });
    });
    ideas.append(button);
  }
  const commands = document.createElement("div");
  commands.className = "chat-empty__commands";
  commands.innerHTML =
    `<code>/usage</code> — расход токенов · <code>/compact</code> — сжать контекст · ` +
    tr("empty.images");
  block.append(title, hint, ideas, commands);
  stream.append(block);
  scrollStreamToBottom(true);
}

function removeEmptyChatState() {
  document.getElementById("chat-empty-state")?.remove();
}

// --------------------------------------- мини-карта диалога (рельса вопросов)

const railState = { scheduled: false };

// Засечка на каждый вопрос владельца: пропорционально позиции в ленте.
// Наведение — начало вопроса, клик — плавный переход к нему.
function scheduleRailRebuild() {
  if (railState.scheduled) return;
  railState.scheduled = true;
  // setTimeout, не rAF: перекрытое окно останавливает кадры, и рельса
  // замирала невидимой до первой перерисовки.
  setTimeout(() => {
    railState.scheduled = false;
    rebuildMsgRail();
  }, 60);
}

function rebuildMsgRail() {
  const rail = $("msg-rail");
  const stream = $("stream");
  if (!rail || !stream) return;
  // Рельса соседствует с контентом, когда места заведомо хватает:
  // широкое окно — можно и с открытой панелью; узкое — только со
  // свёрнутой, иначе линейка ложится на текст.
  const innerMax = parseFloat(getComputedStyle($("stream-inner")).maxWidth) || 0;
  const roomy = stream.clientWidth >= innerMax + 80;  // рельса + зазор
  const sidebarOpen = document.querySelector("#app").dataset.sidebar !== "hidden";
  if (sidebarOpen && !roomy) {
    rail.classList.add("hidden");
    stream.classList.remove("stream--railed");
    hideRailTip();
    return;
  }
  const messages = [...$("stream-inner").querySelectorAll(".msg")];
  // Пары «вопрос + ответ к нему»: одна засечка на вопрос, ответ — её
  // содержание. Тултип показывает оба текста, клик ведёт к вопросу.
  const pairs = [];
  let current = null;
  for (const msg of messages) {
    if (msg.classList.contains("msg--user")) {
      current = { question: msg, answer: null };
      pairs.push(current);
    } else if (current && !current.answer && msg.classList.contains("msg--agent")) {
      current.answer = msg;
    }
  }
  if (pairs.length < 2) {
    rail.classList.add("hidden");
    stream.classList.remove("stream--railed");
    hideRailTip();
    return;
  }
  rail.classList.remove("hidden");
  stream.classList.add("stream--railed");
  // Плотная сетка 10px: каждая засечка несёт свою пару «вопрос+ответ» —
  // пары распределяются по сетке равномерно, чтобы соседние засечки
  // не повторяли одну и ту же пару (кроме случая, когда пар меньше,
  // чем шагов: тогда пара честно повторяется).
  const travel = Math.max(60, stream.clientHeight - 20);
  rail.style.height = `${travel}px`;
  const RAIL_STEP = 10;
  const count = Math.max(2, Math.floor((travel - 8) / RAIL_STEP));
  rail.innerHTML = "";
  for (let i = 0; i < count; i += 1) {
    const pair = pairs[Math.min(Math.floor((i * pairs.length) / count), pairs.length - 1)];
    const snapped = 4 + i * RAIL_STEP;
    const tick = document.createElement("button");
    tick.type = "button";
    tick.className = "msg-rail__tick";
    tick.style.top = `${snapped}px`;
    const q = squash(pair.question.textContent).slice(0, 110);
    const a = pair.answer ? squash(pair.answer.textContent).slice(0, 110) : "";
    const preview = a ? `В: ${q}\nО: ${a}` : `В: ${q}`;
    tick.setAttribute("aria-label", preview);
    tick._msg = pair.question;  // белая отметка — вопрос на экране
    tick.addEventListener("mouseenter", () => showRailTip(tick, preview));
    tick.addEventListener("mouseleave", hideRailTip);
    tick.addEventListener("click", () => {
      hideRailTip();
      pair.question.scrollIntoView({ behavior: "smooth", block: "start" });
    });
    rail.append(tick);
  }
  updateRailVisibility();
}

function squash(text) {
  return String(text || "").replace(/\s+/g, " ").trim();
}

function showRailTip(tick, text) {
  const tip = $("msg-rail-tip");
  if (!tip || !text) return;
  tip.textContent = text;
  tip.classList.remove("hidden");
  const rect = tick.getBoundingClientRect();
  const tipRect = tip.getBoundingClientRect();
  const left = Math.min(window.innerWidth - tipRect.width - 12, rect.right + 10);
  const top = Math.max(8, Math.min(window.innerHeight - tipRect.height - 8, rect.top - 6));
  tip.style.left = `${left}px`;
  tip.style.top = `${top}px`;
}

function hideRailTip() {
  $("msg-rail-tip")?.classList.add("hidden");
}

window.addEventListener("resize", () => scheduleRailRebuild());
new ResizeObserver(() => scheduleRailRebuild()).observe($("stream"));

// Белая подсветка видимого диапазона: пересчёт на скролле (троттлинг setTimeout —
// rAF в перекрытом окне не тикает).
let railVisScheduled = false;
function updateRailVisibility() {
  const stream = $("stream");
  if (!stream) return;
  const top = stream.scrollTop;
  const bottom = top + stream.clientHeight;
  for (const tick of $("msg-rail").querySelectorAll(".msg-rail__tick")) {
    const msg = tick._msg;
    if (!msg) continue;
    const pos = msg.offsetTop;
    const visible = pos >= top - 40 && pos <= bottom + 40;
    tick.classList.toggle("is-visible", visible);
  }
}
$("stream").addEventListener("scroll", () => {
  hideRailTip();  // прокрутка уводит засечку из-под курсора — тултип за ней
  if (railVisScheduled) return;
  railVisScheduled = true;
  setTimeout(() => {
    railVisScheduled = false;
    updateRailVisibility();
  }, 80);
}, { passive: true });

// --------------------------------------------------------- диалог

const ICONS = {
  copy: '<svg class="icon" viewBox="0 0 16 16" aria-hidden="true"><rect x="5.5" y="5.5" width="8" height="8" rx="1.2"/><path d="M10.5 3.5h-6A1 1 0 0 0 3.5 4.5v6"/></svg>',
  like: '<svg class="icon" viewBox="0 0 16 16" aria-hidden="true"><path d="M2.5 7.5h2.4V14H2.5zM4.9 13.9V7.6l2.6-4.4a1.3 1.3 0 0 1 2.3 1L9.2 6.6h3.4a1.3 1.3 0 0 1 1.3 1.6l-1 4.3a1.3 1.3 0 0 1-1.3 1.1z"/></svg>',
  dislike: '<svg class="icon" viewBox="0 0 16 16" aria-hidden="true" style="transform:rotate(180deg)"><path d="M2.5 7.5h2.4V14H2.5zM4.9 13.9V7.6l2.6-4.4a1.3 1.3 0 0 1 2.3 1L9.2 6.6h3.4a1.3 1.3 0 0 1 1.3 1.6l-1 4.3a1.3 1.3 0 0 1-1.3 1.1z"/></svg>',
  fork: '<svg class="icon" viewBox="0 0 16 16" aria-hidden="true"><circle cx="4.5" cy="3.5" r="1.8"/><circle cx="4.5" cy="12.5" r="1.8"/><circle cx="11.5" cy="6" r="1.8"/><path d="M4.5 5.3v5.4M11.5 7.8c0 2.7-3.5 2-5.5 3.4"/></svg>',
  check: '<svg class="icon" viewBox="0 0 16 16" aria-hidden="true"><path d="M3.5 8.5 6.8 11.8 12.5 4.8"/></svg>',
  edit: '<svg class="icon" viewBox="0 0 16 16" aria-hidden="true"><path d="M11.3 2.2a1.3 1.3 0 0 1 1.9 1.8L5.2 12l-2.7.8.8-2.7z"/><path d="M9.8 3.7l2.5 2.5"/></svg>',
};

async function copyText(text) {
  try {
    await navigator.clipboard.writeText(text);
    return true;
  } catch {
    const ta = document.createElement("textarea");
    ta.value = text;
    document.body.appendChild(ta);
    ta.select();
    const ok = document.execCommand("copy");
    ta.remove();
    return ok;
  }
}

// Hover actions under an agent answer: copy / like / dislike / branch.
function addMessageActions(article, text, branch) {
  const bar = document.createElement("div");
  bar.className = "msg__actions";

  const copy = document.createElement("button");
  copy.className = "msg__act";
  copy.title = tr("msg.copy");
  copy.innerHTML = ICONS.copy;
  copy.addEventListener("click", async () => {
    const ok = await copyText(text);
    copy.innerHTML = ICONS.check;
    copy.classList.toggle("msg__act--fail", !ok);
    setTimeout(() => {
      copy.innerHTML = ICONS.copy;
      copy.classList.remove("msg__act--fail");
    }, 1200);
  });

  const like = document.createElement("button");
  like.className = "msg__act";
  like.title = tr("msg.like");
  like.innerHTML = ICONS.like;
  const dislike = document.createElement("button");
  dislike.className = "msg__act";
  dislike.title = tr("msg.dislike");
  dislike.innerHTML = ICONS.dislike;
  for (const [on, off] of [[like, dislike], [dislike, like]]) {
    on.addEventListener("click", () => {
      on.classList.toggle("active");
      off.classList.remove("active");
    });
  }

  const fork = document.createElement("button");
  fork.className = "msg__act";
  fork.title = tr("msg.fork");
  fork.innerHTML = ICONS.fork;
  fork.addEventListener("click", async () => {
    if (!branch || fork.disabled) return;
    fork.disabled = true;
    try {
      const params = { session_id: branch.sessionId };
      if (branch.seq != null) params.message_seq = branch.seq;
      const result = await call("sessions.fork", params);
      await openSession(result.session_id);
    } catch (error) {
      fork.title = `Ошибка: ${error.message}`;
    } finally {
      fork.disabled = false;
    }
  });

  bar.append(copy, like, dislike, fork);
  article.appendChild(bar);
}

function addAgentMessage(text, meta, branch, { returnNode = false } = {}) {
  const article = document.createElement("article");
  article.className = "msg msg--agent";
  article.innerHTML = renderMarkdown(String(text));
  if (meta) {
    const metaNode = document.createElement("span");
    metaNode.className = "meta";
    metaNode.textContent = meta;
    article.appendChild(metaNode);
  }
  addMessageActions(article, String(text || ""), branch);
  if (returnNode) return article;  // история вставляет узел сама (insertBefore)
  $("stream-inner").appendChild(article);
}

function addUserMessage(text, images = [], { returnNode = false } = {}) {
  removeEmptyChatState();
  scheduleRailRebuild();
  const article = document.createElement("article");
  article.className = "msg msg--user";
  const bubble = document.createElement("div");
  bubble.className = "bubble";
  if (text) bubble.textContent = text;
  if (images.length) {
    // The owner must see what they attached — a counter alone tells them
    // nothing. Click a thumbnail to expand it in place.
    const row = document.createElement("div");
    row.className = "msg-images";
    for (const url of images) {
      const img = document.createElement("img");
      img.src = url;
      img.alt = "прикреплённое изображение";
      img.loading = "lazy";
      img.addEventListener("click", () => img.classList.toggle("msg-image--full"));
      row.appendChild(img);
    }
    bubble.appendChild(row);
  }
  article.appendChild(bubble);
  // Те же hover-действия, что у ответов: копировать и изменить
  // (текст и картинки возвращаются в композер — правь и отправляй).
  const bar = document.createElement("div");
  bar.className = "msg__actions";
  const copy = document.createElement("button");
  copy.type = "button";
  copy.className = "msg__act";
  copy.title = tr("msg.copy");
  copy.innerHTML = ICONS.copy;
  copy.addEventListener("click", async () => {
    const ok = await copyText(text);
    copy.innerHTML = ICONS.check;
    copy.classList.toggle("msg__act--fail", !ok);
    setTimeout(() => {
      copy.innerHTML = ICONS.copy;
      copy.classList.remove("msg__act--fail");
    }, 1200);
  });
  const edit = document.createElement("button");
  edit.type = "button";
  edit.className = "msg__act";
  edit.title = tr("msg.edit");
  edit.innerHTML = ICONS.edit;
  edit.addEventListener("click", () => {
    if (state.sending) return;  // ход идёт — текст ушёл бы в руль, не в редактор
    const field = $("prompt");
    field.value = text;
    field.dispatchEvent(new Event("input", { bubbles: true }));
    state.pendingImages = [...images];
    renderPendingImages();
    field.focus({ preventScroll: true });
  });
  bar.append(copy, edit);
  article.appendChild(bar);  // снаружи, под баблом, прижаты вправо
  if (returnNode) return article;  // история вставляет узел сама (insertBefore)
  $("stream-inner").appendChild(article);
}

function scrollStreamToBottom(force = false) {
  const stream = $("stream");
  // Читающий владелец важнее автопрокрутки: тянем вниз только когда он
  // и так у дна (или это явная навигация — force).
  const distance = stream.scrollHeight - stream.scrollTop - stream.clientHeight;
  if (force || distance < 140) stream.scrollTop = stream.scrollHeight;
}

// The «Рив печатает…» chip carries the looping brand-mark video; playing
// is toggled with the chip so a hidden chip costs no CPU.
// Карточка задач над чипом: те же строки, что в ленте. Закрытие —
// клик вне карточки, Escape или повторный клик по чипу.
let planChipData = null;

// Чип «Изменено файлов»: сводка хода по событиям + git воркдиры.
let filesChipData = null;

async function updateFilesChip() {
  const sid = state.sessionId;
  if (!sid) return;
  let res;
  try {
    res = await call("changes.summary", { session_id: sid });
  } catch (_) {
    return;  // старый сервер — тихо
  }
  const totals = res.totals || {};
  const chip = $("files-chip");
  if (!totals.files) {
    // Сервер сказал «изменений нет»: сводка последнего хода могла
    // исчезнуть из кольца — тогда показываем сохранённую в sessionStorage.
    const savedRaw = sessionStorage.getItem("reeve.filesChip");
    if (savedRaw) {
      filesChipData = JSON.parse(savedRaw);
      const savedTotals = filesChipData.totals || {};
      const gitPart = filesChipData.git ? ` · ${filesChipData.git.branch}` : "";
      chip.textContent = `${tr("files.chip")} ${savedTotals.files} +${savedTotals.added} −${savedTotals.removed}${gitPart}`;
      chip.classList.remove("hidden");
      chip.title = tr("files.chipTitle");
      return;
    }
    chip.classList.add("hidden");
    filesChipData = null;
    return;
  }
  // Живая сводка свежее сохранённой — обновляем sessionStorage (чип
  // переживает перезагрузку окна).
  sessionStorage.setItem("reeve.filesChip", JSON.stringify(res));
  filesChipData = res;
  const gitPart = res.git ? ` · ${res.git.branch}${res.git.dirty ? ` ·${res.git.dirty}` : ""}` : "";
  chip.textContent = `${tr("files.chip")} ${totals.files} +${totals.added} −${totals.removed}${gitPart}`;
  chip.classList.remove("hidden");
  chip.title = tr("files.chipTitle");
}

function toggleFilesPop() {
  const pop = $("files-pop");
  const chip = $("files-chip");
  if (!pop || !chip || chip.classList.contains("hidden") || !filesChipData) return;
  if (!pop.classList.contains("hidden")) {
    pop.classList.add("hidden");
    return;
  }
  pop.innerHTML = "";
  for (const item of filesChipData.changes || []) {
    const row = document.createElement("button");
    row.type = "button";
    row.className = "files-pop__row";
    const name = document.createElement("span");
    name.className = "files-pop__path";
    name.textContent = item.path;
    name.title = item.path;
    const stat = document.createElement("span");
    stat.className = "files-pop__stat";
    stat.innerHTML = `<span class="files-pop__add">+${item.added}</span> <span class="files-pop__del">−${item.removed}</span>`;
    row.append(name, stat);
    row.addEventListener("click", () => {
      pop.classList.add("hidden");
      setPanel(true);  // превью живёт в панели — без неё диф рендерится вникуда
      activatePanelTab("files");
      openDiffView(item.path);
    });
    pop.append(row);
  }
  // Шапка карточки: слева — метка, справа — «все изменения» одним дифом.
  const head = document.createElement("div");
  head.className = "files-pop__head";
  const headLabel = document.createElement("span");
  headLabel.className = "files-pop__head-label";
  headLabel.textContent = tr("files.recent");
  const allBtn = document.createElement("button");
  allBtn.type = "button";
  allBtn.className = "files-pop__all";
  allBtn.textContent = tr("files.viewAll") + " ›";
  allBtn.addEventListener("click", () => {
    pop.classList.add("hidden");
    setPanel(true);
    activatePanelTab("files");
    openAllDiffs();
  });
  head.append(headLabel, allBtn);
  pop.append(head);

  const git = filesChipData.git;
  if (git) {
    // Секция Git: заголовок с путём, ветка, несинхронизированные, кнопка.
    const gitHead = document.createElement("div");
    gitHead.className = "files-pop__git-head";
    const workdir = panelWorkdir() || "";
    gitHead.innerHTML =
      `<span class="files-pop__git-title">${tr("files.gitSection")}</span>` +
      `<span class="files-pop__git-path">${escapeHtml(workdir.split("/").pop())}</span>`;
    const pathRow = document.createElement("div");
    pathRow.className = "files-pop__git-path-full";
    pathRow.textContent = workdir ? `~${workdir.startsWith("/") ? "" : ""}${workdir}` : "";
    const branchRow = document.createElement("div");
    branchRow.className = "files-pop__branch";
    branchRow.innerHTML = `<span class="files-pop__branch-name">⑂ ${escapeHtml(git.branch)}</span>`;
    const pending = document.createElement("div");
    pending.className = "files-pop__pending";
    const totals = filesChipData.totals || {};
    pending.innerHTML = `<span>${tr("files.pending")}</span>` +
      `<span class="files-pop__stat"><span class="files-pop__add">+${totals.added || 0}</span> <span class="files-pop__del">−${totals.removed || 0}</span></span>`;
    const push = document.createElement("button");
    push.type = "button";
    push.className = "files-pop__push";
    push.innerHTML = `<span class="files-pop__push-icon">⬆</span> ${tr("files.commitPush")}`;
    push.addEventListener("click", async () => {
      push.disabled = true;
      push.textContent = "…";
      try {
        const res = await call("git.commit_push", { workdir: workdir || undefined });
        pending.innerHTML = `<span>${escapeHtml(res.detail || "")}</span>`;
        updateFilesChip().catch(() => {});
      } catch (error) {
        pending.innerHTML = `<span class="files-pop__error">${escapeHtml(error.message)}</span>`;
        push.disabled = false;
      }
    });
    pop.append(gitHead, pathRow, branchRow, pending, push);
  }
  const rect = chip.getBoundingClientRect();
  pop.style.left = `${Math.max(8, rect.left - 4)}px`;
  pop.style.bottom = `${window.innerHeight - rect.top + 8}px`;
  pop.classList.remove("hidden");
}

$("files-chip").addEventListener("click", toggleFilesPop);
document.addEventListener("click", (event) => {
  const pop = $("files-pop");
  if (!pop || pop.classList.contains("hidden")) return;
  if (event.target.closest("#files-pop") || event.target.closest("#files-chip")) return;
  pop.classList.add("hidden");
});
document.addEventListener("keydown", (event) => {
  if (event.key === "Escape") $("files-pop")?.classList.add("hidden");
});

function renderPlanPop() {
  const pop = $("plan-pop");
  if (!pop || !planChipData) return;
  pop.innerHTML = "";
  for (const line of String(planChipData.text).split("\n")) {
    const match = /^\s*(\d+)\.\s+\[([·→✓])\]\s+(.*)$/.exec(line);
    if (!match) continue;
    const status = match[2];
    const row = document.createElement("div");
    row.className = "todo-row todo-" + ({ "✓": "done", "→": "progress", "·": "pending" })[status];
    const mark = document.createElement("span");
    mark.className = "todo-row__mark";
    mark.textContent = status === "✓" ? "✓" : status === "→" ? "→" : "○";
    const label = document.createElement("span");
    label.className = "todo-row__text";
    label.textContent = match[3];
    row.append(mark, label);
    pop.append(row);
  }
}

function togglePlanPop() {
  const pop = $("plan-pop");
  const chip = $("plan-chip");
  if (!pop || !chip || chip.classList.contains("hidden")) return;
  if (pop.classList.contains("hidden")) {
    renderPlanPop();
    if (!pop.children.length) return;
    const rect = chip.getBoundingClientRect();
    pop.style.left = `${Math.max(8, rect.left - 4)}px`;
    pop.style.bottom = `${window.innerHeight - rect.top + 8}px`;
    pop.classList.remove("hidden");
  } else {
    pop.classList.add("hidden");
  }
}

document.addEventListener("click", (event) => {
  const pop = $("plan-pop");
  if (!pop || pop.classList.contains("hidden")) return;
  if (event.target.closest("#plan-pop") || event.target.closest("#plan-chip")) return;
  pop.classList.add("hidden");
});
document.addEventListener("keydown", (event) => {
  if (event.key === "Escape") $("plan-pop")?.classList.add("hidden");
});
$("plan-chip").addEventListener("click", togglePlanPop);

// Диф изменённого файла: номер строки «до/после» + цвет строки
// (зелёная — добавлено, красная — удалено, серые — контекст).
function renderDiffIntoView(body, diffText) {
  const grid = document.createElement("div");
  grid.className = "diff-view";
  let oldNo = 0;
  let newNo = 0;
  for (const line of String(diffText).split("\n")) {
    const row = document.createElement("div");
    row.className = "diff-view__row";
    const noOld = document.createElement("span");
    noOld.className = "diff-view__no";
    const noNew = document.createElement("span");
    noNew.className = "diff-view__no";
    const content = document.createElement("span");
    content.className = "diff-view__code";
    if (line.startsWith("@@")) {
      const m = /@@ -(\d+)(?:,\d+)? \+(\d+)(?:,\d+)? @@/.exec(line);
      if (m) { oldNo = parseInt(m[1], 10); newNo = parseInt(m[2], 10); }
      row.classList.add("diff-view__hunk");
      content.textContent = line;
    } else if (line.startsWith("+++") || line.startsWith("---")) {
      continue;  // шапки файла не нужны — имя уже в заголовке превью
    } else if (line.startsWith("+")) {
      row.classList.add("diff-view__row--add");
      noNew.textContent = newNo; newNo += 1;
      content.textContent = line.slice(1);
    } else if (line.startsWith("-")) {
      row.classList.add("diff-view__row--del");
      noOld.textContent = oldNo; oldNo += 1;
      content.textContent = line.slice(1);
    } else {
      noOld.textContent = oldNo; oldNo += 1;
      noNew.textContent = newNo; newNo += 1;
      content.textContent = line.slice(1);
    }
    row.append(noOld, noNew, content);
    grid.append(row);
  }
  body.append(grid);
}

// «Просмотреть все изменения»: дифы всех файлов хода одной лентой.
async function openAllDiffs() {
  const workdir = panelWorkdir();
  if (!filesChipData) return;
  const body = $("files-preview-body");
  body.innerHTML = "";
  $("files-preview").classList.remove("hidden");
  $("files-list").classList.add("hidden");
  const nameLabel = $("files-preview-name");
  nameLabel.textContent = tr("files.allDiff");
  let any = false;
  for (const item of filesChipData.changes || []) {
    let diff = "";
    try {
      const res = await call("file.diff", { workdir, path: item.path });
      diff = res.diff || "";
    } catch (_) { /* файл мог уйти — пропускаем честно */ }
    const header = document.createElement("div");
    header.className = "diff-all__path";
    header.textContent = item.path;
    body.append(header);
    if (diff) {
      renderDiffIntoView(body, diff);
      any = true;
    } else {
      const empty = document.createElement("div");
      empty.className = "diff-all__empty";
      empty.textContent = tr("files.noChanges");
      body.append(empty);
    }
  }
  if (!any) {
    const empty = document.createElement("div");
    empty.className = "panel-empty";
    empty.textContent = tr("files.noChanges");
    body.append(empty);
  }
  scrollStreamToBottom();
}

async function openDiffView(path) {
  const workdir = panelWorkdir();
  let result;
  try {
    result = await call("file.diff", { workdir, path });
  } catch (error) {
    addAgentMessage(`Ошибка: ${error.message}`);
    return;
  }
  const body = $("files-preview-body");
  body.innerHTML = "";
  const nameLabel = $("files-preview-name");
  nameLabel.textContent = `${String(path).split("/").pop()} · диф`;
  $("files-preview").classList.remove("hidden");
  $("files-list").classList.add("hidden");
  if (!result.diff) {
    const empty = document.createElement("div");
    empty.className = "panel-empty";
    empty.textContent = result.has_base ? "Изменений относительно снимка нет." : "Файл новый — снимка до него нет.";
    body.appendChild(empty);
    return;
  }
  renderDiffIntoView(body, result.diff);
}

function setTypingChip(visible) {
  const chip = $("typing-chip");
  chip.classList.toggle("hidden", !visible);
  const video = chip.querySelector("video");
  if (!video) return;
  if (visible) video.play().catch(() => {});
  else video.pause();
}

function setSendAsStop(on) {
  const send = $("send");
  send.classList.toggle("composer__send--stop", on);
  send.setAttribute("aria-label", on ? tr("composer.stop") : tr("composer.send"));
  send.disabled = false;
  // Подсказка: во время хода ввод не блокируется, а ставится в очередь.
  const prompt = $("prompt");
  if (!prompt.dataset.hint) prompt.dataset.hint = prompt.placeholder;
  prompt.placeholder = on ? tr("composer.queueNote") : prompt.dataset.hint;
}

function interruptTurn(turnId) {
  state.turnId = null;
  setSendAsStop(false);
  $("send").disabled = true;
  call("chat.interrupt", { turn_id: turnId })
    .catch((error) => { $("conn-text").textContent = error.message; })
    .finally(() => { $("send").disabled = false; });
}

// Стоп по клику на кнопку отправки во время хода (как в референсе):
// Enter в поле ход не убивает — он просто игнорируется до конца хода.
$("send").addEventListener("click", (event) => {
  if (!state.sending || !state.turnId) return;  // обычная отправка
  event.preventDefault();
  interruptTurn(state.turnId);
});

// Очередь сообщений: во время хода ввод не блокируется — текст встаёт
// в очередь (как в референсе) и уходит следом после завершения хода.
state.msgQueue = [];

function renderMessageQueue() {
  const strip = $("msg-queue");
  if (!strip) return;
  strip.innerHTML = "";
  strip.classList.toggle("hidden", !state.msgQueue.length);
  state.msgQueue.forEach((text, index) => {
    const item = document.createElement("span");
    item.className = "msg-queue__item";
    item.innerHTML = `<span class="msg-queue__text">${escapeHtml(text)}</span>`;
    const drop = document.createElement("button");
    drop.type = "button";
    drop.className = "msg-queue__drop";
    drop.textContent = "✕";
    drop.title = tr("composer.unqueue");
    drop.addEventListener("click", (clickEvent) => {
      clickEvent.stopPropagation();
      state.msgQueue.splice(index, 1);
      renderMessageQueue();
    });
    item.appendChild(drop);
    strip.appendChild(item);
  });
}

function clearMessageQueue() {
  state.msgQueue = [];
  renderMessageQueue();
}

function maybeSendQueued() {
  if (!state.msgQueue.length) return;
  const next = state.msgQueue.shift();
  renderMessageQueue();
  sendTurn(next);
}

// --------------------------------------------------- слэш-команды композера
// Локальные команды интерфейса: выполняются сразу, в очередь не встают и
// к модели не уходят (как у больших движков: слэш — это UI, не диалог).

async function applyGuardMode(mode) {
  setGuardChip(mode);
  try {
    const params = { mode };
    if (state.sessionId) params.session_id = state.sessionId;
    await call("chat.mode", params);
  } catch (error) {
    $("conn-text").textContent = error.message;
  }
}

async function slashImg(arg) {
  if (!arg) throw new Error("Укажите путь: /img путь/к/картинке.png");
  const res = await window.reeve.readImage(arg);
  if (!res.ok) throw new Error(res.error);
  state.pendingImages.push(res.dataUrl);
  renderPendingImages();
  addAgentMessage(`Картинка прикреплена (${arg}). Напишите текст и отправьте.`);
}

async function slashUsage(arg) {
  const days = parseInt(arg, 10) || 7;
  const res = await call("stats.summary", { days });
  const fmt = (n) => Number(n || 0).toLocaleString("ru-RU");
  const lines = [`Токены за ${res.days} дн.:`];
  for (const row of res.days_rows) {
    lines.push(`${row.date} · ходов ${row.turns} · вх ${fmt(row.input)} · вых ${fmt(row.output)} · всего ${fmt(row.total)}`);
  }
  const t = res.totals || {};
  let total = `Итого: ходов ${fmt(t.turns)} · вх ${fmt(t.input)} · вых ${fmt(t.output)} · всего ${fmt(t.total)}`;
  if (res.cost_per_mtokens) {
    const [inp, outp] = res.cost_per_mtokens;
    const cost = (t.input / 1e6) * inp + (t.output / 1e6) * outp;
    total += ` · ≈$${cost.toFixed(2)} (оценка)`;
  }
  lines.push(total);
  addAgentMessage(lines.join("\n"));
}

async function slashCompact() {
  const res = await call("chat.compact", { session_id: state.sessionId });
  if (!res || !res.ok) throw new Error((res && res.error) || "сжатие не удалось");
  addAgentMessage(tr("compact.done", { before: res.before, after: res.after, calls: res.calls }));
}

function slashHelp() {
  const lines = SLASH_COMMANDS().map((c) => `${c.usage} — ${c.hint}`);
  addAgentMessage(`Команды композера (локальные, к модели не уходят):\n${lines.join("\n")}`);
}

function SLASH_COMMANDS() {
  return [
    { name: "img", usage: "/img путь", hint: tr("slash.img"), run: slashImg },
    { name: "clear", usage: "/clear", hint: tr("slash.clear"), run: () => newChat() },
    { name: "strict", usage: "/strict", hint: tr("slash.strict"), run: () => applyGuardMode("strict") },
    { name: "ask", usage: "/ask", hint: tr("slash.ask"), run: () => applyGuardMode("ask") },
    { name: "allow", usage: "/allow", hint: tr("slash.allow"), run: () => applyGuardMode("allow") },
    { name: "compact", usage: "/compact", hint: tr("slash.compact"), run: slashCompact },
    { name: "usage", usage: "/usage [дней]", hint: tr("slash.usage"), run: slashUsage },
    { name: "help", usage: "/help", hint: tr("slash.helpCmd"), run: slashHelp },
  ];
}

/** Dispatch a composer slash command; true — command consumed the text. */
function isSlashCommand(text) {
  return text.startsWith("/") && !text.startsWith("//");
}

async function dispatchSlash(text) {
  const [rawName] = text.slice(1).split(/\s+/);
  const arg = text.slice(1 + rawName.length).trim();
  const command = SLASH_COMMANDS().find((c) => c.name === rawName.toLowerCase());
  if (!command) {
    const names = SLASH_COMMANDS().map((c) => `/${c.name}`).join(", ");
    addAgentMessage(`Неизвестная команда «/${rawName}». Доступны: ${names}.`);
    return;
  }
  try {
    await command.run(arg);
  } catch (error) {
    addAgentMessage(`Ошибка: ${error.message}`);
  }
}

$("composer").addEventListener("submit", (event) => {
  event.preventDefault();
  const input = $("prompt");
  const text = input.value.trim();
  if (!text && !state.pendingImages.length) return;
  if (isSlashCommand(text)) {
    input.value = "";
    dispatchSlash(text);
    return;
  }
  input.value = "";
  const images = state.pendingImages;
  state.pendingImages = [];
  renderPendingImages();
  if (!text && images.length) return; // картинка без текста — не отправляем пустоту
  if (state.sending && state.turnId) {
    // Ход идёт — текст становится рулем: уходит в работающий ход без
    // остановки (доставится после свежайшего результата инструментов).
    call("chat.steer", { turn_id: state.turnId, text })
      .then((res) => {
        if (res && res.steered) {
          addSteerNote(text);
        } else {
          state.msgQueue.push(images.length ? `${text} [картинок: ${images.length}]` : text);
          renderMessageQueue();
        }
      })
      .catch(() => {
        state.msgQueue.push(text);
        renderMessageQueue();
      });
    return;
  }
  if (state.sending) {
    // Ход есть, идентификатора ещё нет (старт в полёте) — в очередь.
    state.msgQueue.push(images.length ? `${text} [картинок: ${images.length}]` : text);
    renderMessageQueue();
    return;
  }
  sendTurn(text, images);
});

function addSteerNote(text) {
  const note = document.createElement("div");
  note.className = "steer-note";
  note.textContent = tr("steer.note", { text });
  const stream = $("stream-inner");
  if (stream) stream.appendChild(note);
  scrollStreamToBottom();
}

async function sendTurn(text, images = []) {
  state.sending = true;
  setSendAsStop(true);
  setView("chat");
  // Новый ход — новый план: чип прошлого хода уступает место до
  // первого todo_write этого хода.
  planChipData = null;
  $("plan-chip")?.classList.add("hidden");
  addUserMessage(text, images);
  setTypingChip(true);
  scrollStreamToBottom(true);
  // Эпоха диалога: если посреди хода владелец ушёл в другой диалог, ответ
  // не втискивается в чужой вид и не перебивает его сессию.
  const epoch = state.dialogEpoch;

  try {
    const params = { text, stream: true, language: I18N_LANG };
    if (images.length) params.images = images;
    if (state.sessionId) params.session_id = state.sessionId;
    if (!state.sessionId && state.pendingWorkdir) params.workdir = state.pendingWorkdir;

    // Только СТАРТ хода может упасть на старом сервере без поддержки
    // потоков (тогда синхронный ход). Ошибки ПОСЛЕ старта — честная
    // ошибка в диалоге, никогда тихий повтор всего хода заново.
    let start;
    try {
      start = await call("chat.send", params);
    } catch (error) {
      if (!params.stream) throw error;
      if (!String(error.message || "").includes("Неверные параметры")) throw error;
      const syncParams = { text };
      if (state.sessionId) syncParams.session_id = state.sessionId;
      if (!state.sessionId && state.pendingWorkdir) syncParams.workdir = state.pendingWorkdir;
      start = await call("chat.send", syncParams);
    }
    const activity = addActivityPanel();
    state.turnId = start.turn_id || null;
    if (window.reeve.turnActive) window.reeve.turnActive(true);
    const reply = start.turn_id ? await watchTurn(start.turn_id, activity) : start;

    if (epoch !== state.dialogEpoch) {
      $("conn-text").textContent = tr("turn.otherDialog");
      await renderSessions();
      return;
    }
    // Нативное уведомление — только когда окно не на виду: сидя за столом
    // тосты лишь шумят.
    if (document.hidden && window.reeve.notify) {
      window.reeve.notify({
        title: tr("turn.done"),
        body: (reply.reply || "").slice(0, 120) || tr("turn.replyReady"),
        sessionId: reply.session_id,
      });
    }
    state.sessionId = reply.session_id;
    localStorage.setItem("reeve.lastSession", reply.session_id);
    state.pendingWorkdir = null;
    // The server names a new session after the first message — refresh the
    // list (running spinner + the new title) and the topbar.
    await renderSessions();
    $("topbar-title").textContent =
      state.sessionTitles[reply.session_id] || `Диалог · ${String(reply.session_id).slice(0, 8)}`;
    const usage = reply.usage || {};
    addAgentMessage(
      reply.reply || reply.text || tr("turn.empty"),
      tr("tokens.line", { total: usage.total_tokens ?? 0, inp: usage.input_tokens ?? 0, out: usage.output_tokens ?? 0 }) +
      (reply.completed ? "" : tr("tokens.unfinished", { reason: reply.exit_reason })),
      { sessionId: reply.session_id, seq: reply.last_seq ?? null },
    );
    // Примечания хода (диагностика): сброс кэша промпта, лимиты провайдера,
    // находки скана инъекций, выселение старых картинок.
    const notes = reply.diagnostics || [];
    if (notes.length) {
      const notesNode = document.createElement("article");
      notesNode.className = "msg msg--notes";
      notesNode.textContent = "Примечания хода:\n" + notes.map((n) => "· " + n).join("\n");
      $("stream-inner").appendChild(notesNode);
      scrollStreamToBottom();
    }
    const turnChip = $("turn-chip");
    turnChip.classList.remove("hidden");
    turnChip.textContent = tr("turnChip.last", { n: usage.total_tokens ?? 0 });
    await renderSessions();  // спиннер «исполняется» гаснет
  } catch (error) {
    const article = document.createElement("article");
    article.className = "msg msg--agent msg--error";
    article.innerHTML = `<p>Ошибка: ${escapeHtml(error.message)}</p>`;
    $("stream-inner").appendChild(article);
  } finally {
    setTypingChip(false);
    state.sending = false;
    state.turnId = null;
    setSendAsStop(false);
    if (window.reeve.turnActive) window.reeve.turnActive(false);
    renderPending().catch(() => {});  // ход мог отложить запись памяти
    renderSessions().catch(() => {});  // спиннер задачи гаснет сразу, не по тику
    updateFilesChip().catch(() => {});  // «Изменено файлов: N +X −Y»
    scrollStreamToBottom();
  }
  // Ход завершён — из очереди уходит следующее сообщение (в этом диалоге).
  maybeSendQueued();
}

// Live turn: polls the server while the model answers, shows the growing text.
function sleep(ms) {
  return new Promise((resolve) => setTimeout(resolve, ms));
}

function formatElapsed(seconds) {
  const total = Math.max(0, Math.floor(seconds));
  return total < 60 ? tr("units.sec", { n: total }) : tr("units.min", { m: Math.floor(total / 60), s: total % 60 });
}

// Compact relative age for the task list: «2 мин», «5 ч», «2 дн.».
function formatAge(iso) {
  const stamp = new Date(iso).getTime();
  if (Number.isNaN(stamp)) return "";
  const minutes = Math.floor((Date.now() - stamp) / 60000);
  if (minutes < 1) return tr("time.justNow");
  if (minutes < 60) return tr("time.min", { n: minutes });
  const hours = Math.floor(minutes / 60);
  if (hours < 24) return tr("time.hours", { n: hours });
  return tr("time.days", { n: Math.floor(hours / 24) });
}

// The live activity feed inside the dialog: «Работаю… N с» with the animated
// brand mark, one row per tool event — as the turn unfolds.
function pluralRu(n, one, few, many) {
  const mod10 = n % 10;
  const mod100 = n % 100;
  if (mod10 === 1 && mod100 !== 11) return one;
  if (mod10 >= 2 && mod10 <= 4 && (mod100 < 10 || mod100 >= 20)) return few;
  return many;
}

// Markdown → HTML (escape-first): заголовки, таблицы, списки, блоки кода,
// жирный и inline-код. Без зависимостей; всё экранируется ДО тегов.
function renderInline(text) {
  return text
    .replaceAll(/`([^`]+)`/g, (_m, code) => `<code>${code}</code>`)
    .replaceAll(/\*\*([^*]+)\*\*/g, (_m, strong) => `<strong>${strong}</strong>`);
}

function _isTableSeparator(line) {
  // Строка-разделитель таблицы: | --- | :---: | — все ячейки из дефисов.
  const cells = line.trim().replace(/^\|/, "").replace(/\|$/, "").split("|").map((c) => c.trim());
  return cells.length > 0 && cells.every((c) => /^:?-+:?$/.test(c));
}

function renderMarkdown(text) {
  const source = escapeHtml(text);
  const lines = source.split("\n");
  const blocks = [];
  let i = 0;
  while (i < lines.length) {
    const line = lines[i];
    if (line.startsWith("```")) {
      const body = [];
      i += 1;
      while (i < lines.length && !lines[i].startsWith("```")) {
        body.push(lines[i]);
        i += 1;
      }
      i += 1; // закрывающая ```
      blocks.push(`<pre class="msg__codeblock">${body.join("\n")}</pre>`);
      continue;
    }
    if (line.startsWith("|") && i + 1 < lines.length && _isTableSeparator(lines[i + 1])) {
      const rows = [];
      while (i < lines.length && lines[i].startsWith("|")) {
        if (!_isTableSeparator(lines[i])) {
          rows.push(lines[i].split("|").slice(1, -1).map((c) => c.trim()));
        }
        i += 1;
      }
      if (rows.length) {
        const [head, ...body2] = rows;
        const th = head.map((c) => `<th>${renderInline(c)}</th>`).join("");
        const tb = body2.map((cells) => `<tr>${cells.map((c) => `<td>${renderInline(c)}</td>`).join("")}</tr>`).join("");
        blocks.push(`<table class="msg__table"><thead><tr>${th}</tr></thead><tbody>${tb}</tbody></table>`);
      }
      continue;
    }
    const heading = /^#{1,4}\s+(.*)$/.exec(line);
    if (heading) {
      blocks.push(`<h3 class="msg__heading">${renderInline(heading[1])}</h3>`);
      i += 1;
      continue;
    }
    if (/^\s*[-*]\s+/.test(line) || /^\s*\d+\.\s+/.test(line)) {
      const items = [];
      while (i < lines.length && (/^\s*[-*]\s+/.test(lines[i]) || /^\s*\d+\.\s+/.test(lines[i]))) {
        items.push(`<li>${renderInline(lines[i].replace(/^\s*[-*]\s+|^\s*\d+\.\s+/, ""))}</li>`);
        i += 1;
      }
      blocks.push(`<ul class="msg__list">${items.join("")}</ul>`);
      continue;
    }
    if (line.trim() === "") {
      i += 1;
      continue;
    }
    // абзац: строка + следующие простые строки до пустой/структурной
    const para = [line];
    i += 1;
    while (
      i < lines.length && lines[i].trim() !== "" &&
      !lines[i].startsWith("```") && !lines[i].startsWith("|") &&
      !/^#{1,4}\s/.test(lines[i]) && !/^\s*[-*]\s+/.test(lines[i]) && !/^\s*\d+\.\s+/.test(lines[i])
    ) {
      para.push(lines[i]);
      i += 1;
    }
    blocks.push(`<p>${renderInline(para.join(" "))}</p>`);
  }
  return blocks.join("");
}

// Rich text: escape + inline `code` pills — как в ответах агента.
function renderRich(text) {
  return escapeHtml(text).replaceAll(/`([^`]+)`/g, (_m, code) => `<code>${code}</code>`);
}

// Категория события для иконки строки: команды, файлы, чтение/сеть.
function eventCategory(name) {
  if (name === "run_command" || name === "start_process" || name === "kill_process") return "shell";
  if (name === "write_file" || name === "edit_file") return "file";
  return "read";
}

// Подписи инструментов без своего заголовка; у остальных — brief.
const TOOL_LABELS = () => ({
  read_file: tr("panel.readDone"),
  list_files: tr("panel.files"),
  search_files: tr("menu.filesSearch"),
  web_search: tr("menu.webSearch"),
  web_fetch: tr("status.loading"),
  memory_read: tr("menu.memoryRead"),
  memory_write: tr("menu.memoryWrite"),
  undo_edit: tr("menu.undoEdit"),
});

const EVENT_ICONS = { shell: "⚙", file: "✎", read: "⊕" };

const SHELL_WORD = (n) => {
  const [one, few, many] = I18N_LANG === "en"
    ? ["command", "commands", "commands"]
    : ["команда", "команды", "команд"];
  return tr("shell.done", { n, word: pluralRu(n, one, few, many) });
};

function addActivityPanel() {
  const panel = document.createElement("div");
  panel.className = "activity";

  const BRAIN_SVG = '<svg class="icon" viewBox="0 0 24 24" aria-hidden="true"><path d="M12 5a3 3 0 1 0-5.997.125 4 4 0 0 0-2.526 5.37 4 4 0 0 0 .829 5.725A4 4 0 0 0 9 20c.577 0 1.127-.159 1.6-.437"/><path d="M12 5a3 3 0 1 1 5.997.125 4 4 0 0 1 2.526 5.37 4 4 0 0 1-.829 5.725A4 4 0 0 1 15 20c-.577 0-1.127-.159-1.6-.437"/><path d="M8 8h4"/><path d="M8 12h8"/><path d="M12 16h4"/></svg>';
  // Фаза «Думаю…»: мозг + чем занят, одной строкой; живёт весь ход
  // в статус-блоке и прячется в финале.
  const phase = document.createElement("div");
  phase.className = "activity__row activity__phase";
  const brain = document.createElement("span");
  brain.className = "activity__brain";
  brain.innerHTML = BRAIN_SVG;
  const phaseLabel = document.createElement("span");
  phaseLabel.className = "activity__label";
  phaseLabel.textContent = tr("status.thinking");
  const doing = document.createElement("span");
  doing.className = "activity__doing";
  phase.append(brain, phaseLabel, doing);

  // Главная строка: видео-логотип + «Работаю…» с переливом и таймером —
  // живёт весь ход; в финале сворачивается в «Время работы … ›».
  const main = document.createElement("div");
  main.className = "activity__row activity__row--main";
  const video = document.createElement("video");
  video.className = "chip__logo";
  video.src = "assets/logo.mp4";
  video.muted = true;
  video.loop = true;
  video.playsInline = true;
  video.setAttribute("aria-hidden", "true");
  const label = document.createElement("span");
  label.className = "activity__label shimmer-text";
  label.textContent = "Работаю…";
  const time = document.createElement("span");
  time.className = "activity__time";
  time.textContent = tr("units.sec", { n: 0 });
  main.append(video, label, time);
  const plan = document.createElement("pre");
  plan.className = "activity__plan";
  plan.hidden = true;
  const feed = document.createElement("div");
  feed.className = "activity__feed";
  // Тело операций обёрнуто в grid: сворачивание в финале анимируется
  // переходом grid-template-rows 1fr → 0fr, без рывков.
  const bodyInner = document.createElement("div");
  bodyInner.className = "activity__body-inner";
  bodyInner.append(plan, feed);
  const body = document.createElement("div");
  body.className = "activity__body";
  body.appendChild(bodyInner);
  // Статус-блок — последним: «Думаю…» + «Работаю…» прижаты к низу чата,
  // над композером; чат растёт вверх.
  const status = document.createElement("div");
  status.className = "activity__status";
  status.append(phase, main);
  panel.append(body, status);
  panel.classList.add("activity--live");
  $("stream-inner").appendChild(panel);
  scrollStreamToBottom(true);
  video.play().catch(() => {});

  // Клик по строке: детали/мысли разворачиваются плавно, сворачиваются сразу.
  const toggleDetails = (row, details) => {
    details.hidden = !details.hidden;
    row.classList.toggle("activity__row--expanded", !details.hidden);
    details.classList.remove("activity__in");
    if (!details.hidden) {
      void details.offsetWidth;  // restart the reveal animation
      details.classList.add("activity__in");
    }
  };

  // Строка «Думаю…» — тикер: один фрагмент текста, который перебирается
  // с читаемым темпом (не чаще ~раз в секунду), новая порция подъезжает
  // мягким подъёмом, без дёрганой смены на каждом опросе.
  let lastSnippetAt = 0;
  const applySnippet = (text, immediate) => {
    const now = Date.now();
    if (!immediate && now - lastSnippetAt < 900) return;
    lastSnippetAt = now;
    doing.textContent = text;
    doing.classList.remove("activity__cycle");
    void doing.offsetWidth;  // restart the cycling animation
    doing.classList.add("activity__cycle");
  };

  // Очередь показа ленты: сегменты выходят по одному с шагом, который глаз
  // успевает прочитать, — ход разворачивается постепенно, как в референсе.
  const REVEAL_STEP = 900;
  const revealQueue = [];
  let revealTimer = null;
  let lastRevealAt = 0;
  const enqueueReveal = (reveal) => {
    revealQueue.push(reveal);
    pumpReveals();
  };
  const pumpReveals = () => {
    if (revealTimer !== null) return;
    const wait = Math.max(0, lastRevealAt + REVEAL_STEP - Date.now());
    revealTimer = setTimeout(() => {
      revealTimer = null;
      if (!revealQueue.length) return;
      lastRevealAt = Date.now();
      revealQueue.shift()();
      maybeOpenPendingBurst();  // операции показали — можно открывать мысли
      if (revealQueue.length) pumpReveals();
    }, wait);
  };
  // Финал хода: показать оставшееся сразу, чтобы ничего не потерялось.
  const drainReveals = () => {
    if (revealTimer !== null) { clearTimeout(revealTimer); revealTimer = null; }
    while (revealQueue.length) revealQueue.shift()();
  };

  // Сводка этапа: подряд идущие операции этапа (≥3) сворачиваются в одну
  // строку со счётчиками по типам; клик разворачивает исходные строки.
  let runRows = [];
  const RUN_LABELS = {
    read: (n) => `Прочитано: ${n}`,
    shell: (n) => `Выполнено: ${n}`,
    file: (n) => `Записано: ${n}`,
    other: (n) => `Действий: ${n}`,
  };
  const foldRun = () => {
    if (runRows.length >= 3) {
      const order = [];
      const counts = new Map();
      for (const { cat } of runRows) {
        if (!counts.has(cat)) { counts.set(cat, 0); order.push(cat); }
        counts.set(cat, counts.get(cat) + 1);
      }
      const label = order.map((cat) => RUN_LABELS[cat](counts.get(cat))).join(", ");
      const summary = document.createElement("div");
      summary.className = "activity__row activity__row--clickable activity__in";
      summary.innerHTML =
        `<span class="activity__icon">⊞</span>` +
        `<span class="activity__label">${label}</span>` +
        `<span class="activity__chev">›</span>`;
      const wrap = document.createElement("div");
      wrap.className = "activity__run";
      wrap.hidden = true;
      const first = runRows[0].row;
      feed.insertBefore(summary, first);
      feed.insertBefore(wrap, first);
      for (const { row, details } of runRows) wrap.append(row, details);
      summary.addEventListener("click", () => {
        wrap.hidden = !wrap.hidden;
        summary.classList.toggle("activity__row--expanded", !wrap.hidden);
      });
    }
    runRows = [];
  };

  // Строгая очерёдность ленты: размышление → операции → размышление.
  // Операции замирают текущую строку размышления; мысли, пришедшие вместе
  // с ними, копятся и открываются новой строкой, когда очередь показа
  // опустела — фазы чередуются без голодания при плотном потоке событий.
  let pendingBurstText = null;
  let pendingBurstStart = 0;
  let lastSeenThoughts = null;        // последний полный текст мыслей
  let closedReasoningSnapshot = null; // каким был текст на закрытии фазы

  // Всплеск размышлений «Размышление N с»: открывается потоком мыслей и
  // закрывается следующим событием или текстовым сегментом; длительность
  // тикает живьём, клик разворачивает сырой текст всплеска.
  let burst = null;
  let partsShown = 0;
  const burstSeconds = (b) => Math.max(1, Math.round(((b.end || Date.now()) - b.start) / 1000));
  const openBurst = (startAt) => {
    const row = document.createElement("div");
    row.className = "activity__row activity__reasoning activity__row--clickable activity__in";
    row.innerHTML =
      `<span class="activity__brain">${BRAIN_SVG}</span>` +
      `<span class="activity__label">Размышление 1 с</span>` +
      `<span class="activity__chev">›</span>`;
    const details = document.createElement("pre");
    details.className = "activity__details";
    details.hidden = true;
    row.addEventListener("click", (clickEvent) => {
      clickEvent.stopPropagation();
      toggleDetails(row, details);
    });
      burst = { start: startAt ?? Date.now(), end: 0, label: row.querySelector(".activity__label"), details };
      // Строка всплеска встаёт в общую очередь показа — порядок сегментов
      // ленты сохраняется, длительность тикает и до показа.
      enqueueReveal(() => {
        foldRun();  // граница этапа: свернуть предыдущую серию операций
        feed.append(row, details);
        scrollStreamToBottom();
      });
  };
  // Мысли накапливаются, пока показываются операции; строка открывается,
  // когда очередь опустела и прошёл отсрочка после последнего события.
  const maybeOpenPendingBurst = () => {
    if (pendingBurstText === null || burst) return;
    if (revealQueue.length) return;
    openBurst(pendingBurstStart || undefined);
    burst.details.textContent = pendingBurstText.slice(-1600);
    pendingBurstText = null;
    pendingBurstStart = 0;
  };
  const closeBurst = () => {
    if (!burst) return;
    burst.end = Date.now();
    burst.label.textContent = `Размышление ${burstSeconds(burst)} с`;
    burst = null;
    // Фиксируем текст закрытой фазы: опросы продолжают присылать
    // накопленные мысли, и неизменённый хвост не должен открывать
    // «новую» строку — это хвост уже показанной фазы.
    closedReasoningSnapshot = lastSeenThoughts;
  };

  const started = Date.now();
  let longHintShown = false;
  // Таймер ведёт и шапку «Работаю…», и открытый всплеск размышлений.
  const timer = setInterval(() => {
    const seconds = (Date.now() - started) / 1000;
    time.textContent = formatElapsed(seconds);
    // Ход затянулся: честная подсказка вместо выдуманной оценки «осталось».
    if (!longHintShown && seconds >= 90) {
      longHintShown = true;
      const hint = document.createElement("span");
      hint.className = "activity__longhint";
      hint.textContent = tr("turn.longHint");
      label.append(hint);
    }
    if (burst) burst.label.textContent = `Размышление ${burstSeconds(burst)} с`;
  }, 500);

  const fileBadge = (path) => {
    const ext = (String(path).split(".").pop() || "").slice(0, 4).toLowerCase();
    // Only a plausible ascii extension earns the badge (no bare words).
    if (!/^[a-z0-9]{1,4}$/.test(ext) || !String(path).includes(".")) return "";
    return `<span class="activity__filebadge">${escapeHtml(ext)}</span>`;
  };

  // Краткое описание из brief: без префикса инструмента и хвоста «path: …»
  // (путь — лишний шум в строке; для чтения он достаётся отдельно).
  const stripBrief = (event) =>
    String(event.brief || "")
      .replace(/^\w+:\s*/, "")
      .replace(/,?\s*path:\s*[^,]+$/, "")
      .trim().slice(0, 80);

  // Путь из brief: сервер кладёт «path: …» в краткое описание событий,
  // у которых в самом событии поля path нет (чтение, поиск).
  const briefPath = (event) => {
    const m = /(?:^|, )path: (.+)$/.exec(String(event.brief || ""));
    return m ? m[1].trim() : "";
  };

  // Подпись строки операции: одна операция — одна строка (reference-style).
  const eventRowLabel = (event) => {
    if (event.tool === "read_file") {
      const path = event.path || briefPath(event) || "файл";
      const name = String(path).split("/").pop();
      return `Прочитано ${fileBadge(path)} <code>${escapeHtml(name)}</code>`;
    }
    if (eventCategory(event.tool) === "shell") {
      const brief = stripBrief(event);
      return `Выполнено ${escapeHtml(brief) || SHELL_WORD(1)}`;
    }
    if (eventCategory(event.tool) === "file") return fileRowLabel(event);
    const head = (TOOL_LABELS()[event.tool] || '') || escapeHtml(event.tool);
    const brief = stripBrief(event);
    return head + (brief ? ` <span class="activity__brief">${escapeHtml(brief)}</span>` : "");
  };

  const fileRowLabel = (event) => {
    const path = event.path || briefPath(event) || "файл";
    const name = String(path).split("/").pop();
    const badge = fileBadge(path);
    if (event.tool === "write_file") {
      return `Записано ${badge} <code>${escapeHtml(name)}</code> <span class="diff-add">+${event.added ?? 0}</span>`;
    }
    const parts = [`Изменено ${badge} <code>${escapeHtml(name)}</code>`];
    if (event.added) parts.push(`<span class="diff-add">+${event.added}</span>`);
    if (event.removed) parts.push(`<span class="diff-del">-${event.removed}</span>`);
    return parts.join(" ");
  };

  // Строка операции + сворачиваемые детали результата (клик по строке).
  const buildRow = (icon, labelHtml, detailsText) => {
    const row = document.createElement("div");
    row.className = "activity__row activity__row--clickable activity__in";
    row.innerHTML =
      `<span class="activity__icon">${icon}</span>` +
      `<span class="activity__label">${labelHtml}</span>`;
    const details = document.createElement("pre");
    details.className = "activity__details";
    details.hidden = true;
    details.textContent = detailsText;
    row.addEventListener("click", (clickEvent) => {
      clickEvent.stopPropagation();
      toggleDetails(row, details);
    });
    return { row, details };
  };

  const rowCount = () => feed.querySelectorAll(".activity__row").length;
  return {
    // Операция — отдельная строка, появляется плавно; старые строки не
    // пересоздаются, анимации не проигрываются заново.
    addEvent(event) {
      // Обновления плана не показываем строками — план живёт своей панелью
      // (setPlan), а строки todo_write только захламляют ленту.
      if (event.tool === "todo_write" || event.tool === "todo_read") return;
      // Промежуточный статус батча делегатов («запущена/готово N/M») —
      // приглушённая строка без деталей результата: ничего исполняется.
      // Делегатский батч: кнопки открывают сессии детей (продолжение,
      // чтение полного диалога) — openSession загружает историю и вид.
      if (event.tool === "delegate_task" && Array.isArray(event.child_sessions)) {
        const { row } = buildRow(
          "⎇",
          eventRowLabel(event),
          String(event.result || ""),
        );
        enqueueReveal(() => {
          feed.append(row);
          for (const sid of event.child_sessions) {
            const btn = document.createElement("button");
            btn.className = "activity__childsession";
            btn.textContent = `Открыть сессию ${String(sid).slice(0, 8)}`;
            btn.addEventListener("click", (clickEvent) => {
              clickEvent.stopPropagation();
              openSession(sid);
            });
            row.append(btn);
          }
          scrollStreamToBottom();
        });
        return;
      }
      if (event.status === "progress") {
        const { row } = buildRow(
          "⏳",
          `<span class="activity__brief">${escapeHtml(String(event.brief || ""))}</span>`,
          "",
        );
        enqueueReveal(() => {
          feed.append(row);
          scrollStreamToBottom();
        });
        return;
      }
      // Операции замораживают текущую фазу размышления: следующие мысли
      // откроются новой строкой, когда очередь показа опустеет.
      closeBurst();
      const icon = EVENT_ICONS[eventCategory(event.tool)] || "⊕";
      const { row, details } = buildRow(
        icon,
        eventRowLabel(event),
        `$ ${event.tool}\n${(event.result || "").slice(0, 400)}`,
      );
      enqueueReveal(() => {
        feed.append(row, details);
        runRows.push({ row, details, cat: eventCategory(event.tool) });
        applySnippet(event.tool + (event.brief ? ` — ${event.brief}` : ""), true);
        scrollStreamToBottom();
      });
    },
    // Поток мыслей: ведёт строку «Размышление N с» (одна строка, клик
    // разворачивает сырой текст); отдельного блока мыслей больше нет.
    setThoughts(full) {
      if (!full) return;
      lastSeenThoughts = full;
      if (!burst) {
        // Хвост совпадает с закрытой фазой — это тот же накопленный текст
        // из опросов, а не новое размышление: не открываем строку.
        if (full === closedReasoningSnapshot) return;
        // Мысли пришли вместе с операциями — не открываем строку посреди
        // их показа: копим и откроем после (maybeOpenPendingBurst).
        if (revealQueue.length) {
          if (pendingBurstStart === 0) pendingBurstStart = Date.now();
          pendingBurstText = full;
          applySnippet("…" + full.slice(-44).replace(/\n/g, " "));
          return;
        }
        openBurst();
      }
      burst.end = Date.now();
      burst.label.textContent = `Размышление ${burstSeconds(burst)} с`;
      burst.details.textContent = full.slice(-1600);
      applySnippet("…" + full.slice(-44).replace(/\n/g, " "));
      scrollStreamToBottom();
    },
    // Живой план (todo): приходит из poll.todos — ревизия и пункты.
    setPlan(text) {
      // Чек-лист вместо сырого текста: ✓ сделано (зачёркнуто), → в работе,
      // · ждёт. Рядом с композером — чип прогресса «Задачи N/M».
      if (!text) return;
      plan.hidden = false;
      plan.innerHTML = "";
      let done = 0;
      let total = 0;
      for (const line of String(text).split("\n")) {
        const match = /^\s*(\d+)\.\s+\[([·→✓])\]\s+(.*)$/.exec(line);
        if (!match) continue;
        total += 1;
        const status = match[2];
        if (status === "✓") done += 1;
        const row = document.createElement("div");
        row.className = "todo-row todo-" + ({ "✓": "done", "→": "progress", "·": "pending" })[status];
        const mark = document.createElement("span");
        mark.className = "todo-row__mark";
        mark.textContent = status === "✓" ? "✓" : status === "→" ? "→" : "○";
        const label = document.createElement("span");
        label.className = "todo-row__text";
        label.textContent = match[3];
        row.append(mark, label);
        plan.append(row);
      }
      if (total) {
        const chip = $("plan-chip");
        chip.textContent = `${tr("plan.chip")} ${done}/${total}`;
        chip.classList.remove("hidden");
        chip.classList.toggle("plan-chip--all-done", done === total);
        chip.style.cursor = "pointer";
        chip.title = tr("plan.chipTitle");
        // Карточка по клику: запоминаем строки, рендерим при открытии.
        planChipData = { done, total, text };
        if (!document.querySelector("#plan-pop").classList.contains("hidden")) renderPlanPop();
      }
      scrollStreamToBottom();
    },
    // Текстовые сегменты хода: список на сервере растёт монотонно,
    // дописываем только новые блоки, каждый появляется плавно.
    setParts(parts) {
      const list = (Array.isArray(parts) ? parts : []).filter((p) => (p.text || "").trim());
      while (partsShown < list.length) {
        // Вставки текста посреди размышления («ответы во время мыслей»)
        // не показываем и фазу не рвём — рассуждение доигрывает целиком.
        if (burst || pendingBurstText !== null) {
          partsShown += 1;
          continue;
        }
        const block = document.createElement("div");
        block.className = "activity__text activity__in";
        block.innerHTML = renderMarkdown(list[partsShown].text);
        partsShown += 1;
        enqueueReveal(() => {
          foldRun();  // граница этапа: свернуть серию операций перед текстом
          feed.appendChild(block);
          scrollStreamToBottom();
        });
      }
    },
    // The turn is over: the operations body folds smoothly under the
    // «Время работы: … ›» header; a click unfolds it back.
    finalize(secondsOverride) {
      clearInterval(timer);
      // Накопленные мысли фазы — строкой, чтобы ход не потерял их.
      if (pendingBurstText !== null) {
        openBurst(pendingBurstStart || undefined);
        burst.details.textContent = pendingBurstText.slice(-1600);
        pendingBurstText = null;
        pendingBurstStart = 0;
      }
      closeBurst();
      drainReveals();  // ход закончен — дос показать оставшееся сразу
      foldRun();       // и свернуть финальную серию операций
      panel.classList.remove("activity--live");  // статус возвращается в поток
      phase.hidden = true;
      video.pause();
      video.remove();
      time.remove();
      // Стоп живёт в композере: кнопка отправки вернётся после хода.
      // Для восстановленной ленты длительность приходит снаружи — таймер
      // панели при reload всегда показал бы ~0.
      const total = secondsOverride ?? (Date.now() - started) / 1000;
      label.classList.remove("shimmer-text");
      label.textContent = tr("time.elapsed", { elapsed: formatElapsed(total) });
      // Свёрнутая строка — только «Время работы»; «что делал» видно при развороте.
      doing.textContent = "";
      panel.classList.add("activity--done");
      // «Время работы» — шапкой блока: наверх; тело операций плавно
      // сворачивается (grid-rows transition), шеврон разворачивает обратно.
      panel.classList.add("collapsed");
      panel.insertBefore(status, panel.firstChild);
      if (rowCount() > 0) {
        const chev = document.createElement("span");
        chev.className = "activity__chev";
        chev.textContent = "›";
        main.appendChild(chev);
        main.addEventListener("click", () => panel.classList.toggle("collapsed"));
        main.classList.add("activity__row--clickable");
        main.title = "Показать/свернуть операции";
      }
      scrollStreamToBottom();
    },
  };
}

async function watchTurn(turnId, activity, alreadyRendered = 0) {
  let rendered = alreadyRendered;
  let lastPlanRevision = "";
  // Полный ответ не стримится по ходу: владелец видит ленту работы
  // (операции, размышления, заметки), а ответ целиком — после финала.

  try {
    setTypingChip(false);
    let pollFails = 0;
    let listRefreshed = false;
    for (;;) {
      await sleep(300);
      let poll;
      try {
        poll = await call("chat.poll", { turn_id: turnId });
        pollFails = 0;
      } catch (error) {
        // Транспортная осечка (рестарт сервера, сетевой сбой) не должна
        // убивать живой вид: несколько повторов, потом честная ошибка.
        pollFails += 1;
        console.error(`[turn] poll не прошёл (${pollFails}/6): ${error.message}`);
        if (pollFails >= 6) throw error;
        continue;
      }
      if (Array.isArray(poll.events)) {
        while (rendered < poll.events.length) {
          activity.addEvent(poll.events[rendered]);
          rendered += 1;
        }
      }
      // Replay: server-side events carry a per-session seq. If our
      // watermark lags behind the ring (a dropped poll, a reloaded
      // window), the missed frames come from chat.events_since — the
      // feed never silently loses a row.
      if (poll.latest_seq !== undefined) {
        const key = poll.session_key || String(poll.session_id || "");
        const mark = state.eventWatermark.get(key) || { epoch: poll.epoch, seq: 0 };
        if (poll.epoch && mark.epoch && mark.epoch !== poll.epoch) {
          mark.seq = 0; // server restarted: seqs are not comparable
        }
        if (poll.latest_seq > mark.seq + poll.events.length) {
          try {
            const missed = await call("chat.events_since", { session_key: key, last_seen: mark.seq });
            for (const frame of missed.events || []) {
              if ((frame.seq || 0) > mark.seq) activity.addEvent(frame);
            }
            mark.seq = missed.latest_seq ?? mark.seq;
          } catch (error) {
            console.warn(`[turn] replay не удался: ${error.message}`);
          }
        } else {
          mark.seq = Math.max(mark.seq, poll.latest_seq);
        }
        mark.epoch = poll.epoch || mark.epoch;
        state.eventWatermark.set(key, mark);
      }
      if (!listRefreshed && poll.status === "running") {
        // Сессия уже materialized — список задач перерисовывается, чтобы
        // спиннер «исполняется» появился у текущей задачи.
        listRefreshed = true;
        renderSessions();
      }
      if (Array.isArray(poll.reasoning_parts) && poll.reasoning_parts.length) {
        activity.setThoughts(poll.reasoning_parts.join(""));
      }
      if (Array.isArray(poll.text_parts)) {
        activity.setParts(poll.text_parts);
      }
      const pending = poll.approval_sink && poll.approval_sink.pending;
      if (pending && !answeredApprovals.has(pending.id) && shownApprovalId !== pending.id) {
        $("typing-chip").classList.add("hidden");
        showGuardQuestion(pending);
      } else if (!pending) {
        // Вопрос исчез — окно больше не нужно.
        $("guard-modal").classList.add("hidden");
        $("guard-modal").hidden = true;
        shownApprovalId = null;
        answeredApprovals.clear();
      }
      if (typeof poll.todos === "string" && poll.todos) {
        const revision = poll.todos.split("\n")[0] || "";
        if (revision !== lastPlanRevision) {
          lastPlanRevision = revision;
          activity.setPlan(poll.todos);
        }
      }
      // Индикатор контекста: диалог сжат — показываем бейдж с оценкой
      // и живой калибровкой (token_ratio: во сколько раз реальный промпт
      // больше символьной догадки).
      if (poll.context && typeof poll.context.compacted === "boolean") {
        const chip = $("ctx-chip");
        chip.classList.toggle("hidden", !poll.context.compacted);
        if (poll.context.compacted) {
          const ratio = poll.context.token_ratio;
          const scale = ratio && Math.abs(ratio - 1) > 0.05 ? ` · шкала ×${ratio.toFixed(1)}` : "";
          chip.textContent = `Контекст сжат · ~${poll.context.estimate_tokens} ток.${scale}`;
        }
      }
      if (poll.status === "done") return poll;
      if (poll.status === "error") throw new Error(poll.error || "ошибка поворота");
    }
  } finally {
    // Лента остаётся в диалоге, свёрнутая в «Время работы: … ›»;
    // полный ответ рендерится ниже одним блоком (addAgentMessage).
    activity.finalize();
  }
}

// --------------------------------------------------------------- сессии

$("tasks-search").addEventListener("click", () => {
  $("list-title").textContent = "Поиск по истории";
  closeProjectsBody();
  $("search-row").classList.remove("hidden");
  $("search-input").focus();
});

$("tasks-archive").addEventListener("click", () => {
  state.showArchived = !state.showArchived;
  $("tasks-archive").classList.toggle("is-active", state.showArchived);
  $("tasks-archive").title = state.showArchived ? "Скрыть архив" : "Показать архив";
  renderSessions();
});

$("list-refresh").addEventListener("click", () => {
  const searching = !$("search-row").classList.contains("hidden");
  if (searching) searchHistory();
  else renderSessions();
});

function buildTaskItem(session) {
  state.sessionTitles[session.id] = session.title || "";
  const item = document.createElement("a");
  const busyHere = session.running || (session.id === state.sessionId && state.sending);
  item.className = "task" + (session.id === state.sessionId ? " active" : "") + (busyHere ? " task--running" : "");
  if (session.pinned) item.classList.add("task--pinned");
  item.href = "#";
  const name = session.title || tr("session.plain", { id: session.id.slice(0, 8) });
  item.title = `${name} · ${session.mode} · ${session.created_at.replace("T", " ")}` + (busyHere ? " · исполняется" : "");
  const pinSvg = '<svg class="icon" viewBox="0 0 16 16" aria-hidden="true"><path d="M6.2 2h3.6l.3 4 1.9 2.4H8.9v4.2l-.9 1.1-.9-1.1V8.4H4l1.9-2.4z"/></svg>';
  const archiveSvg = '<svg class="icon" viewBox="0 0 16 16" aria-hidden="true"><rect x="2.5" y="2.5" width="11" height="3" rx="0.8"/><path d="M3.5 5.5v7a1 1 0 0 0 1 1h7a1 1 0 0 0 1-1v-7"/><path d="M6.5 8h3"/></svg>';
  const unarchiveSvg = '<svg class="icon" viewBox="0 0 16 16" aria-hidden="true"><rect x="2.5" y="2.5" width="11" height="3" rx="0.8"/><path d="M3.5 5.5v7a1 1 0 0 0 1 1h7a1 1 0 0 0 1-1v-7"/><path d="M6.3 10.6 8 12.3l1.7-1.7M8 8.2v4"/></svg>';
  // Строка целиком: «закрепить» СЛЕВА от названия, время и «в архив» справа.
  // (Нельзя innerHTML += после append — пересборка убивает обработчики.)
  item.innerHTML =
    (busyHere ? `<span class="task__spinner" aria-hidden="true"></span>` : "") +
    `<button class="task__pin" type="button" title="${session.pinned ? tr("task.unpinTitle") : tr("task.pinTitle")}">${pinSvg}</button>` +
    `<span class="task__title">${escapeHtml(name)}</span>` +
    `<span class="task__time">${busyHere ? tr("time.now") : formatAge(session.created_at)}</span>` +
    `<button class="task__archive" type="button" title="${session.archived ? tr("task.restoreTitle") : tr("task.archiveTitle")}">${session.archived ? unarchiveSvg : archiveSvg}</button>`;
  const pin = item.querySelector(".task__pin");
  const archive = item.querySelector(".task__archive");
  if (session.pinned) pin.classList.add("is-active");
  if (session.archived) item.classList.add("task--archived");
  pin.addEventListener("click", (event) => {
    event.preventDefault();
    event.stopPropagation();
    call("sessions.pin", { session_id: session.id, pinned: !session.pinned })
      .then(() => renderSessions())
      .catch((error) => { $("conn-text").textContent = error.message; });
  });
  archive.addEventListener("click", (event) => {
    event.preventDefault();
    event.stopPropagation();
    call("sessions.archive", { session_id: session.id, archived: !session.archived })
      .then(() => renderSessions())
      .catch((error) => { $("conn-text").textContent = error.message; });
  });
  item.addEventListener("click", (event) => {
    event.preventDefault();
    openSession(session.id);
  });
  // Правая кнопка — меню задачи (как «⋯» в шапке).
  item.addEventListener("contextmenu", (event) => {
    event.preventDefault();
    event.stopPropagation();
    openSessionMenu(session, item);
  });
  // Если название не влезает — при наведении оно уходит «титрами»:
  // текст дублируется и медленно едет по кругу, ушёл курсор — вернулось.
  const titleEl = item.querySelector(".task__title");
  titleEl.addEventListener("mouseenter", () => {
    if (titleEl.scrollWidth <= titleEl.clientWidth + 1) return;
    if (titleEl.querySelector(".marquee-inner")) return;
    if (window.matchMedia("(prefers-reduced-motion: reduce)").matches) return;
    const safe = escapeHtml(name);
    titleEl.innerHTML = `<span class="marquee-inner">${safe}&nbsp;&nbsp;·&nbsp;&nbsp;${safe}</span>`;
    titleEl.classList.add("marqueeing");
    const seconds = Math.max(6, Math.round(titleEl.scrollWidth / 60));
    titleEl.style.setProperty("--marquee-sec", `${seconds}s`);
  });
  titleEl.addEventListener("mouseleave", () => {
    titleEl.classList.remove("marqueeing");
    titleEl.textContent = name;
  });
  return item;
}

async function loadProjects() {
  try {
    state.projects = await call("projects.list");
  } catch {
    state.projects = [];
  }
}

function startTaskInProject(project) {
  state.pendingWorkdir = project.workdir;
  state.sessionId = null;
  state.dialogEpoch += 1;
  clearMessageQueue();  // очередь сообщений принадлежит конкретному диалогу
  $("topbar-title").textContent = `Новая задача · ${project.name}`;
  $("stream-inner").innerHTML = "";
  $("turn-chip").classList.add("hidden");
  setView("start");
  $("ctx-workdir-name").textContent = project.workdir.split("/").pop() || project.workdir;
  $("ctx-workdir").title = project.workdir;
  setPanelWorkdir(String(project.workdir));
  $("prompt").focus({ preventScroll: true });
}

async function renderProposals() {
  const list = $("proposals-list");
  if (!list) return;
  let rows = [];
  try {
    rows = await call("jobs.proposals", {});
  } catch (_) {
    return; // старый сервер без RPC-метода — тихо
  }
  list.innerHTML = "";
  if (!rows.length) return;
  for (const p of rows) {
    const item = document.createElement("div");
    item.className = "proposal-item";
    const name = document.createElement("div");
    name.className = "proposal-name";
    name.textContent = `${p.name} — ${p.schedule || p.cron || p.run_at || `${p.every_minutes} мин`}`;
    const btns = document.createElement("div");
    btns.className = "proposal-btns";
    const ok = document.createElement("button");
    ok.textContent = "✓";
    ok.title = tr("proposals.approve");
    const no = document.createElement("button");
    no.textContent = "✗";
    no.title = tr("proposals.reject");
    // Пока запрос идёт, кнопки гаснут; при ошибке (сервер перезапустился)
    // возвращаем их — следующий тик перерисует список сам.
    const decide = (method) => async () => {
      ok.disabled = true;
      no.disabled = true;
      try {
        await call(method, { proposal_id: p.id });
        renderProposals().catch(() => {});
      } catch (_) {
        ok.disabled = false;
        no.disabled = false;
      }
    };
    ok.addEventListener("click", decide("jobs.approve"));
    no.addEventListener("click", decide("jobs.reject"));
    btns.append(ok, no);
    item.append(name, btns);
    list.append(item);
  }
}

// Память на ревью: отложенные записи безлюдных ходов ждут решения владельца.
// Диф раскрывается кликом по строке; ✓ применяет, ✗ отбрасывает.

// Строки дифа красятся по знаку: + зелёным, − красным, @@ приглушённо.
// Внутри пары −/+ несовпадающие слова выделяются жирным — глаз сразу
// видит, ЧТО именно изменилось, а не только какую строку тронули.
function _words(text) {
  return text.split(/(\s+)/).filter((part) => part !== "");
}

function _markWordDiff(delNode, addNode) {
  const delWords = _words(delNode.textContent);
  const addWords = _words(addNode.textContent);
  const delPool = new Map();
  for (const word of delWords) delPool.set(word, (delPool.get(word) || 0) + 1);
  const addPool = new Map();
  for (const word of addWords) addPool.set(word, (addPool.get(word) || 0) + 1);
  const rebuild = (words, own, other) => {
    const frag = document.createDocumentFragment();
    for (const word of words) {
      let node;
      if (/^\s+$/.test(word)) {
        node = document.createTextNode(word);
      } else if (other.get(word)) {
        other.set(word, other.get(word) - 1);
        node = document.createTextNode(word);
      } else {
        node = document.createElement("b");
        node.textContent = word;
      }
      frag.append(node);
    }
    return frag;
  };
  delNode.innerHTML = "";
  delNode.append(rebuild(delWords, delPool, addPool));
  addNode.innerHTML = "";
  addNode.append(rebuild(addWords, addPool, delPool));
}

function renderDiffInto(node, text) {
  node.innerHTML = "";
  const rows = [];
  for (const line of String(text).split("\n")) {
    const row = document.createElement("div");
    if (line.startsWith("+") && !line.startsWith("+++")) row.className = "dl-add";
    else if (line.startsWith("-") && !line.startsWith("---")) row.className = "dl-del";
    else if (line.startsWith("@@")) row.className = "dl-hunk";
    row.textContent = line || " ";
    node.append(row);
    rows.push(row);
  }
  // Парные −/+: идущий подряд удалённый и добавленный контент одной строки.
  for (let i = 0; i + 1 < rows.length; i += 1) {
    if ((rows[i].className === "dl-del" && rows[i + 1].className === "dl-add")
        && rows[i].textContent.slice(1) !== rows[i + 1].textContent.slice(1)) {
      _markWordDiff(rows[i], rows[i + 1]);
      i += 1;  // пара обработана
    }
  }
}

async function renderPending() {
  const list = $("pending-list");
  if (!list) return;
  let rows = [];
  try {
    rows = await call("pending.list", {});
  } catch (_) {
    return; // старый сервер без RPC — тихо
  }
  list.innerHTML = "";
  if (!rows.length) return;
  for (const p of rows) {
    const item = document.createElement("div");
    item.className = "proposal-item pending-item";
    const meta = document.createElement("div");
    meta.className = "pending-meta";
    const file = document.createElement("span");
    file.className = "pending-file";
    file.textContent = p.file;
    const time = document.createElement("span");
    time.className = "pending-time";
    time.textContent = String(p.created_at || "").replace("T", " ").slice(5, 16);
    meta.append(file, time);
    const diff = document.createElement("div");
    diff.className = "pending-diff";
    renderDiffInto(diff, p.diff || "");
    if (!p.diff) diff.textContent = tr("pending.newFile", { chars: p.content_chars ?? 0 });
    const btns = document.createElement("div");
    btns.className = "pending-btns";
    const toggle = document.createElement("button");
    toggle.className = "pending-toggle";
    toggle.type = "button";
    toggle.textContent = tr("pending.showDiff");
    toggle.addEventListener("click", () => {
      item.classList.toggle("open");
      toggle.textContent = item.classList.contains("open") ? tr("pending.hideDiff") : tr("pending.showDiff");
    });
    const ok = document.createElement("button");
    ok.type = "button";
    ok.textContent = "✓";
    ok.title = tr("pending.approve");
    const no = document.createElement("button");
    no.type = "button";
    no.textContent = "✗";
    no.title = tr("pending.deny");
    const decide = (approved) => async () => {
      ok.disabled = true;
      no.disabled = true;
      try {
        await call("pending.resolve", { write_id: p.id, approved });
        renderPending().catch(() => {});
      } catch (_) {
        ok.disabled = false;
        no.disabled = false;
      }
    };
    ok.addEventListener("click", decide(true));
    no.addEventListener("click", decide(false));
    btns.append(toggle, ok, no);
    item.append(meta, diff, btns);
    list.append(item);
  }
}

// Задания по расписанию: план машины с включённостью и последним вердиктом.
async function renderJobs() {
  const list = $("jobs-list");
  if (!list) return;
  let rows = [];
  try {
    rows = await call("jobs.list", {});
  } catch (_) {
    return; // старый сервер без RPC — тихо
  }
  list.innerHTML = "";
  if (!rows.length) return;
  const header = document.createElement("div");
  header.className = "jobs-header";
  header.textContent = tr("jobs.header");
  list.append(header);
  for (const job of rows) {
    const item = document.createElement("div");
    item.className = "job-item" + (job.enabled ? "" : " off");
    item.title = `${job.name} · ${job.schedule}` +
      (job.last_status ? ` · ${job.last_status}` : "") +
      (job.last_error ? ` — ${job.last_error}` : "");
    const dot = document.createElement("span");
    dot.className = "job-status " + String(job.last_status || "").replace("skipped_", "");
    const name = document.createElement("span");
    name.className = "job-name";
    name.textContent = job.name;
    const schedule = document.createElement("span");
    schedule.className = "job-schedule";
    schedule.textContent = job.schedule || "";
    const toggle = document.createElement("button");
    toggle.className = "job-toggle";
    toggle.type = "button";
    toggle.textContent = job.enabled ? "⏸" : "▶";
    toggle.title = job.enabled ? tr("jobs.pause") : tr("jobs.resume");
    toggle.addEventListener("click", async () => {
      toggle.disabled = true;
      try {
        await call("jobs.toggle", { job_id: job.id, enabled: !job.enabled });
        renderJobs().catch(() => {});
      } catch (_) {
        toggle.disabled = false;
      }
    });
    item.append(dot, name, schedule, toggle);
    list.append(item);
  }
}

// ------------------------------------------------------- поиск по диалогу

const findState = { matches: [], index: 0 };

function clearFindMarks() {
  document.querySelectorAll("#stream-inner mark.find-hit, #stream-inner mark.find-hit-current").forEach((mark) => {
    const parent = mark.parentNode;
    if (!parent) return;  // already unwrapped by an earlier pass
    parent.replaceChild(document.createTextNode(mark.textContent), mark);
    parent.normalize();
  });
  findState.matches = [];
  findState.index = 0;
  updateFindCounter();
}

function updateFindCounter() {
  const counter = $("find-counter");
  if (!counter) return;
  counter.textContent = findState.matches.length
    ? `${findState.index + 1}/${findState.matches.length}`
    : "";
}

function focusMatch(index) {
  if (!findState.matches.length) return;
  findState.matches[findState.index]?.classList.remove("find-hit-current");
  findState.index = ((index % findState.matches.length) + findState.matches.length) % findState.matches.length;
  const mark = findState.matches[findState.index];
  mark.classList.add("find-hit-current");
  mark.scrollIntoView({ block: "center" });
  updateFindCounter();
}

function runFind(query) {
  clearFindMarks();
  if (!query || query.length < 2) return;
  const root = $("stream-inner");
  // Текстовые узлы вне свёрнутых лент: спрятанное совпадение не показать.
  const nodes = [];
  const walker = document.createTreeWalker(root, NodeFilter.SHOW_TEXT, {
    acceptNode(node) {
      if (!node.nodeValue.trim()) return NodeFilter.FILTER_REJECT;
      const activity = node.parentElement?.closest(".activity");
      if (activity && activity.classList.contains("collapsed")) return NodeFilter.FILTER_REJECT;
      return NodeFilter.FILTER_ACCEPT;
    },
  });
  while (walker.nextNode()) nodes.push(walker.currentNode);
  const lower = query.toLowerCase();
  for (const node of nodes) {
    const text = node.nodeValue;
    const hits = [];
    let from = 0;
    let idx;
    while ((idx = text.toLowerCase().indexOf(lower, from)) !== -1) {
      hits.push(idx);
      from = idx + query.length;
    }
    if (!hits.length) continue;
    const frag = document.createDocumentFragment();
    let last = 0;
    for (const hit of hits) {
      if (hit > last) frag.append(document.createTextNode(text.slice(last, hit)));
      const mark = document.createElement("mark");
      mark.className = "find-hit";
      mark.textContent = text.slice(hit, hit + query.length);
      frag.append(mark);
      findState.matches.push(mark);
      last = hit + query.length;
    }
    if (last < text.length) frag.append(document.createTextNode(text.slice(last)));
    node.parentNode.replaceChild(frag, node);
  }
  updateFindCounter();
  if (findState.matches.length) focusMatch(0);
}

function openFindBar() {
  const bar = $("findbar");
  bar.classList.remove("hidden");
  $("find-input").focus();
  $("find-input").select();
}

function closeFindBar() {
  $("findbar").classList.add("hidden");
  $("find-input").value = "";
  clearFindMarks();
}

$("find-input").addEventListener("input", (event) => runFind(event.target.value.trim()));
$("find-input").addEventListener("keydown", (event) => {
  if (event.key === "Enter") {
    event.preventDefault();
    focusMatch(findState.index + (event.shiftKey ? -1 : 1));
  }
});
$("find-next").addEventListener("click", () => focusMatch(findState.index + 1));
$("find-prev").addEventListener("click", () => focusMatch(findState.index - 1));
$("find-close").addEventListener("click", closeFindBar);

document.addEventListener("keydown", (event) => {
  if ((event.ctrlKey || event.metaKey) && event.key.toLowerCase() === "f") {
    // Поиск живёт только в диалоге: на старте и в настройках не мешаем.
    if (document.querySelector(".main")?.dataset.view !== "chat") return;
    event.preventDefault();
    openFindBar();
  } else if ((event.ctrlKey || event.metaKey) && event.key.toLowerCase() === "n") {
    // Кнопка «Новый диалог» обещает ctrl+N в подсказке — сбываем.
    event.preventDefault();
    newChat();
  } else if (event.key === "Escape" && !$("findbar").classList.contains("hidden")) {
    closeFindBar();
  }
});

async function renderSessions() {
  const list = $("sessions-list");
  await loadProjects();
  list.innerHTML = '<div class="item-empty">Загружаю…</div>';
  let sessions = [];
  try {
    sessions = await call("sessions.list", { limit: 40, include_archived: state.showArchived });
  } catch (error) {
    list.innerHTML = `<div class="item-empty">Ошибка: ${escapeHtml(error.message)}</div>`;
    return;
  }
  state.sessions = sessions;

  // Tasks whose workdir matches a project folder nest under that project.
  const grouped = new Map(state.projects.map((p) => [p.workdir, []]));
  const loose = [];
  for (const session of sessions) {
    (grouped.get(session.workdir) || loose).push(session);
  }

  const body = $("projects-body");
  body.innerHTML = "";
  body.classList.toggle("hidden", !state.projects.length);
  for (const project of state.projects) {
    const items = grouped.get(project.workdir) || [];
    const group = document.createElement("div");
    group.className = "project-group";
    const head = document.createElement("div");
    head.className = "project-head";
    head.title = project.workdir;
    head.innerHTML =
      `<span class="project-head__icon" aria-hidden="true"><svg class="icon" viewBox="0 0 16 16"><path d="M2 5.2A1.2 1.2 0 0 1 3.2 4h2.9l1.3 1.6h5.4A1.2 1.2 0 0 1 14 6.8v4.4A1.2 1.2 0 0 1 12.8 12.4H3.9A1.2 1.2 0 0 1 2.7 11.2z"/></svg></span>` +
      `<span class="project-head__name">${escapeHtml(project.name)}</span>` +
      `<span class="project-head__count">${items.length}</span>`;
    const add = document.createElement("button");
    add.className = "project-head__add";
    add.type = "button";
    add.textContent = "+";
    add.title = "Новая задача в проекте";
    add.addEventListener("click", (event) => {
      event.stopPropagation();
      startTaskInProject(project);
    });
    const dots = document.createElement("button");
    dots.className = "project-head__menu";
    dots.type = "button";
    dots.textContent = "⋯";
    dots.title = "Меню проекта";
    dots.addEventListener("click", (event) => {
      event.stopPropagation();
      openProjectMenu(project, dots);
    });
    head.append(add, dots);
    group.appendChild(head);
    for (const session of items) group.appendChild(buildTaskItem(session));
    if (!items.length) {
      const empty = document.createElement("div");
      empty.className = "project-empty";
      empty.textContent = "Задач нет — наведите на проект и нажмите +";
      group.appendChild(empty);
    }
    body.appendChild(group);
  }

  list.innerHTML = "";
  for (const session of loose) list.appendChild(buildTaskItem(session));
  if (!sessions.length && !state.projects.length) {
    list.innerHTML = '<div class="item-empty">Сессий пока нет.</div>';
  }
  // Идущая задача должна быть на виду: подъезжаем к ней, если она за кадром.
  document.querySelector("#sessions-list .task--running")?.scrollIntoView({ block: "nearest" });
}

// Relative ages in the task list go stale — refresh them every minute
// while the sessions view is on screen.
setInterval(() => {
  if ($("list-title").textContent === "Список задач") renderSessions();
}, 60_000);

// Живой индикатор соединения: serve мог перезапуститься, умереть или
// вернуться — точка связи обновляется без перезагрузки окна.
setInterval(() => {
  renderProposals().catch(() => {});
  renderPending().catch(() => {});
  renderJobs().catch(() => {});
  updateFilesChip().catch(() => {});  // сводка хода живёт и после рестарта
  ping().catch(() => {});
  // Провайдер не настроен (первый запуск): мастер сам не навязывается
  // повторно — он показывается один раз на загрузку окна.
  if (!window.__setupShown) {
    window.__setupShown = true;
    maybeShowOnboarding();
  }
  // Залипший композер: если сервер не знает наш идущий ход (рестарт
  // serve умер с ходом), сбрасываем состояние и выпускаем очередь.
  if (state.sending && state.turnId) {
    call("chat.poll", { turn_id: state.turnId })
      .then((st) => {
        if (st && st.status && st.status !== "running") {
          state.sending = false;
          state.turnId = null;
          setSendAsStop(false);
          setTypingChip(false);
          maybeSendQueued();
        }
      })
      .catch(() => {
        // Сервер не знает ход (перезапуск): сброс без спама.
        if (state.sending && state.turnId) {
          state.sending = false;
          state.turnId = null;
          setSendAsStop(false);
          setTypingChip(false);
          maybeSendQueued();
        }
      });
  }
}, 30_000);

// --------------------------------------------------------------- меню задачи

let menuSession = null;

function openSessionMenu(session, anchor) {
  menuSession = session;
  $("sm-pin-label").textContent = session.pinned ? "Открепить задачу" : "Закрепить задачу";
  const menu = $("session-menu");
  menu.hidden = false;
  const rect = anchor.getBoundingClientRect();
  menu.style.top = Math.min(rect.bottom + 4, window.innerHeight - menu.offsetHeight - 8) + "px";
  menu.style.left = Math.max(8, rect.right - menu.offsetWidth) + "px";
}

function closeSessionMenu() {
  $("session-menu").hidden = true;
  menuSession = null;
}

// The topbar's «⋯»: the same task menu, for the dialog being viewed.
$("topbar-menu").addEventListener("click", (event) => {
  event.stopPropagation();
  const menu = $("session-menu");
  if (!menu.hidden) {
    closeSessionMenu();
    return;
  }
  if (!state.sessionId) return;  // a fresh dialog has no task yet
  const session =
    state.sessions.find((item) => item.id === state.sessionId) ||
    {
      id: state.sessionId,
      title: state.sessionTitles[state.sessionId] || "",
      pinned: false,
      workdir: "",
    };
  openSessionMenu(session, event.currentTarget);
});

function runMenuAction(handler) {
  const session = menuSession;
  closeSessionMenu();
  if (session) handler(session);
}

$("sm-open-dialog").addEventListener("click", () =>
  runMenuAction((session) => openSession(session.id))
);

$("sm-pin").addEventListener("click", () =>
  runMenuAction(async (session) => {
    try {
      await call("sessions.pin", { session_id: session.id, pinned: !session.pinned });
    } catch (error) {
      $("conn-text").textContent = error.message;
    }
    renderSessions();
  })
);

$("sm-rename").addEventListener("click", () =>
  runMenuAction(async (session) => {
    const title = await askText("Название задачи", session.title || "");
    if (title === null) return;
    try {
      await call("sessions.rename", { session_id: session.id, title });
    } catch (error) {
      $("conn-text").textContent = error.message;
      return;
    }
    if (state.sessionId === session.id) {
      $("topbar-title").textContent = title || `Диалог · ${session.id.slice(0, 8)}`;
    }
    renderSessions();
  })
);

$("sm-restart").addEventListener("click", () =>
  runMenuAction(async (session) => {
    $("conn-text").textContent = "Перезапускаю задачу…";
    try {
      const result = await call("sessions.restart", { session_id: session.id });
      await openSession(result.session_id);
    } catch (error) {
      $("conn-text").textContent = `Не перезапустилось: ${error.message}`;
    }
    renderSessions();
  })
);

$("sm-open").addEventListener("click", () =>
  runMenuAction((session) => {
    window.reeve.openPath(session.workdir).catch(() => {});
  })
);

$("sm-copy-path").addEventListener("click", () =>
  runMenuAction((session) => copyText(session.workdir || ""))
);

$("sm-copy-id").addEventListener("click", () =>
  runMenuAction((session) => copyText(session.id))
);

$("sm-config").addEventListener("click", () => {
  closeSessionMenu();
  openSettings();
});

$("sm-usage").addEventListener("click", () =>
  runMenuAction(async (session) => {
    try {
      const usage = await call("usage.summary", { session_id: session.id });
      $("conn-text").textContent =
        `Траектория: токены ${usage.total_tokens} · вызовов ${usage.api_calls}`;
    } catch (error) {
      $("conn-text").textContent = error.message;
    }
  })
);

$("sm-report").addEventListener("click", () => {
  closeSessionMenu();
  window.reeve.openExternal("https://github.com/CosmicCoder-sudo/reeve/issues").catch(() => {});
});

document.addEventListener("click", (event) => {
  const menu = $("session-menu");
  if (menu.hidden) return;
  if (menu.contains(event.target) || event.target.closest("#topbar-menu")) return;
  closeSessionMenu();
});

// Название задачи: модальный ввод (window.prompt в Electron недоступен).
function askText(title, initial) {
  return new Promise((resolve) => {
    $("prompt-modal-title").textContent = title;
    const input = $("prompt-modal-input");
    input.value = initial || "";
    $("prompt-modal").hidden = false;
    input.focus({ preventScroll: true });
    input.select();
    const done = (value) => {
      $("prompt-modal").hidden = true;
      $("prompt-ok").removeEventListener("click", onOk);
      $("prompt-cancel").removeEventListener("click", onCancel);
      input.removeEventListener("keydown", onKey);
      resolve(value);
    };
    const onOk = () => done(input.value.trim());
    const onCancel = () => done(null);
    const onKey = (event) => {
      if (event.key === "Enter") done(input.value.trim());
      if (event.key === "Escape") done(null);
    };
    $("prompt-ok").addEventListener("click", onOk);
    $("prompt-cancel").addEventListener("click", onCancel);
    input.addEventListener("keydown", onKey);
  });
}

async function openSession(sessionId) {
  state.sessionId = sessionId;
  state.dialogEpoch += 1;
  localStorage.setItem("reeve.lastSession", sessionId);  // переживает reload
  // история грузится ниже; после неё решим, показывать ли подсказки
  clearMessageQueue();  // очередь сообщений принадлежит конкретному диалогу
  const record = (state.sessions || []).find((item) => item.id === sessionId);
  if (record && record.workdir) setPanelWorkdir(String(record.workdir));
  const title = state.sessionTitles[sessionId];
  $("topbar-title").textContent = title || `Диалог · ${sessionId.slice(0, 8)}`;
  $("stream-inner").innerHTML = "";
  setView("chat");
  let page = null;
  try {
    page = await call("sessions.messages", { session_id: sessionId, limit: 40 });
  } catch (error) {
    // Устаревший указатель (сессия потеряна при замене базы): гасим
    // lastSession и начинаем свежий диалог вместо вечной ошибки.
    localStorage.removeItem("reeve.lastSession");
    addAgentMessage(`Диалог не найден (${error.message}) — начат новый. Нажмите «Новый диалог», если нужно.`);
    return;
  }
  // Рендерим хвост истории; длинный диалог досыпается кнопкой сверху —
  // страница приходит с сервера по якорю (before_seq), сотни сообщений
  // в DOM сразу стоят дороже, чем один клик.
  const HISTORY_CHUNK = 40;
  const messages = page.messages;
  let hasMore = page.has_more;
  let oldestSeq = messages.length ? messages[0].seq : null;
  if (hasMore) {
    const more = document.createElement("button");
    more.type = "button";
    more.className = "history-more";
    more.id = "history-more";
    more.textContent = tr("history.more");
    more.addEventListener("click", async () => {
      more.disabled = true;
      try {
        const older = await call("sessions.messages", {
          session_id: sessionId, limit: HISTORY_CHUNK, before_seq: oldestSeq,
        });
        const stream = $("stream");
        // Якорь — верхнее видимое сообщение: после вставки возвращаем ЕГО
        // к верху окна (движковый scroll-anchoring на пакетных вставках
        // плывёт), владелец продолжает читать с того же места.
        let anchorEl = null;
        const streamRect = stream.getBoundingClientRect();
        for (const m of $("stream-inner").querySelectorAll(".msg")) {
          if (m.getBoundingClientRect().bottom >= streamRect.top) { anchorEl = m; break; }
        }
        const firstMsg = $("stream-inner").querySelector(".msg");  // кнопка остаётся сверху
        for (let i = older.messages.length - 1; i >= 0; i -= 1) {
          const message = older.messages[i];
          const node = message.role === "user"
            ? addUserMessage(message.content, message.images || [], { returnNode: true })
            : addAgentMessage(message.content || "(инструмент)", null, {
                sessionId: sessionId,
                seq: message.seq ?? null,
              }, { returnNode: true });
          if (firstMsg) $("stream-inner").insertBefore(node, firstMsg);
          else $("stream-inner").append(node);
        }
        if (older.messages.length) oldestSeq = older.messages[0].seq;
        // Позиция читателя: якорное сообщение снова у кромки окна.
        if (anchorEl) stream.scrollTop = Math.max(0, anchorEl.offsetTop - 8);
        hasMore = older.has_more;
        if (hasMore) more.disabled = false;
        else more.remove();
      } catch (_) {
        more.disabled = false;  // осечка сети — кнопка жива, владелец жмёт снова
      }
    });
    $("stream-inner").append(more);
  }
  for (const message of messages) {
    if (message.role === "user") addUserMessage(message.content, message.images || []);
    else addAgentMessage(message.content || "(инструмент)", null, {
      sessionId: sessionId,
      seq: message.seq ?? null,
    });
  }
  // Лента операций достраивается из кольца событий (batch 7 replay), и
  // если ход этого диалога прямо сейчас исполняется — клиент
  // переподключается к нему: недостающие кадры придут из events_since,
  // дальше poll продолжает как обычно.
  let ringFrames = [];
  let running = null;
  let historyMode = false; // кольцо пустое (рестарт сервера) — события из хранилища
  try {
    const since = await call("chat.events_since", { session_key: sessionId, last_seen: 0 });
    ringFrames = (since.events || []).filter((frame) => frame.tool !== "_turn");
    if (!ringFrames.length) {
      // Фолбэк: события из аудита хранилища — переживают рестарт сервера.
      const history = await call("chat.events_history", { session_id: sessionId, limit: 20 });
      ringFrames = (history || []).filter((frame) => frame.tool !== "_turn");
      historyMode = ringFrames.length > 0;
    }
    const current = await call("chat.current_turn", { session_key: sessionId });
    if (current && current.turn_id) running = current.turn_id;
  } catch { /* старый сервер без replay — лента просто пустая */ }
  if (ringFrames.length || running) {
    const activity = addActivityPanel();
    for (const frame of ringFrames) activity.addEvent(frame);
    if (running) {
      // Ход исполняется прямо сейчас: переподключаемся и досматриваем
      // финал, как будто перезагрузки и не было.
      state.turnId = running;  // кнопка отправки остаётся «Стоп»
      setSendAsStop(true);
      const reply = await watchTurn(running, activity, ringFrames.length);
      state.turnId = null;
      state.sending = false;
      setSendAsStop(false);
      if (reply && (reply.reply || reply.text)) {
        const usage = reply.usage || {};
        addAgentMessage(
          reply.reply || reply.text,
          `токены: ${usage.total_tokens ?? 0}`,
          { sessionId, seq: reply.last_seq ?? null },
        );
      }
      renderSessions();
    } else {
      // Хода нет — лента восстановлена как завершённая: финализируем
      // сразу, иначе «Работаю…» тикает вечно. Длительность: из событий
      // кольца (последний ход) или сумма duration_ms из хранилища.
      const lastAt = ringFrames.length ? Number(ringFrames[ringFrames.length - 1].at) || 0 : 0;
      const sumMs = ringFrames.reduce((acc, frame) => acc + (Number(frame.duration_ms) || 0), 0);
      activity.finalize(historyMode ? sumMs / 1000 : (lastAt > 0 ? lastAt : undefined));
    }
  }
  renderSessions();
  scrollStreamToBottom(true);
  refreshEmptyChatState();
  scheduleRailRebuild();  // история отрисована — линейка по факту
}

// --------------------------------------------------------------- история

$("search-input").addEventListener("keydown", (event) => {
  if (event.key === "Enter") searchHistory();
});

async function searchHistory() {
  const query = $("search-input").value.trim();
  const list = $("sessions-list");
  list.innerHTML = '<div class="item-empty">Ищу…</div>';
  if (!query) return;
  let hits = [];
  try {
    hits = await call("sessions.search", { query, limit: 40 });
  } catch (error) {
    list.innerHTML = `<div class="item-empty">Ошибка: ${escapeHtml(error.message)}</div>`;
    return;
  }
  list.innerHTML = "";
  if (!hits.length) {
    list.innerHTML = '<div class="item-empty">Совпадений нет.</div>';
    return;
  }
  const seen = new Set();
  for (const hit of hits) {
    if (seen.has(hit.session_id)) continue;
    seen.add(hit.session_id);
    const highlighted = escapeHtml(hit.snippet)
      .replaceAll("»", "<b>")
      .replaceAll("«", "</b>");
    const item = document.createElement("a");
    item.className = "task";
    item.href = "#";
    item.innerHTML =
      `<span class="task__title">${escapeHtml(tr("history.hitPlain", { id: hit.session_id.slice(0, 8) }))} · ${escapeHtml(hit.role)}</span>` +
      `<span class="task__time">${formatAge(hit.created_at)}</span>` +
      `<div class="snippet">${highlighted}</div>`;
    item.addEventListener("click", (event) => {
      event.preventDefault();
      openSession(hit.session_id);
    });
    list.appendChild(item);
  }
}


// ------------------------------------------------------------- модели

// Чип с именем модели: меню из models.list (config.toml [models]),
// выбор переключает модель диалога на лету (chat.model).
function openModelMenu() {
  const menu = $("model-menu");
  call("models.list").then((data) => {
    menu.innerHTML = "";
    for (const model of data.models) {
      const item = document.createElement("button");
      item.className = "menu__item";
      item.type = "button";
      item.innerHTML =
        `<span class="menu__title-line">${escapeHtml(model)}</span>` +
        `<span class="menu__check">${model === (data.current || state.modelName) ? "✓" : ""}</span>`;
      item.addEventListener("click", async () => {
        closeModelMenu();
        try {
          const params = { model };
          if (state.sessionId) params.session_id = state.sessionId;
          await call("chat.model", params);
          state.modelName = model;
          $("model-name").textContent = model;
        } catch (error) {
          $("conn-text").textContent = error.message;
        }
      });
      menu.appendChild(item);
    }
    if (!data.models.length) {
      const empty = document.createElement("div");
      empty.className = "menu__id";
      empty.textContent = "Добавьте модели в config.toml ([models] available)";
      menu.appendChild(empty);
    }
    menu.hidden = false;
    const rect = $("model-chip").getBoundingClientRect();
    menu.style.top = Math.max(8, rect.top - menu.offsetHeight - 8) + "px";
    menu.style.left = Math.max(8, rect.right - menu.offsetWidth) + "px";
  }).catch((error) => { $("conn-text").textContent = error.message; });
}

function closeModelMenu() {
  $("model-menu").hidden = true;
}

$("model-chip").addEventListener("click", (event) => {
  event.stopPropagation();
  const menu = $("model-menu");
  if (menu.hidden) openModelMenu();
  else closeModelMenu();
});

document.addEventListener("click", (event) => {
  const menu = $("model-menu");
  if (menu.hidden) return;
  if (menu.contains(event.target) || event.target.closest("#model-chip")) return;
  closeModelMenu();
});

// --------------------------------------------------------- режим стража

// Политика стража для текущего диалога: strict — запрещать с объяснением,
// ask — спрашивать владельца модалкой, allow — владелец заранее разрешил.
// Сам страж не отключается никогда: каждое действие проходит через него.
const GUARD_MODES = ["strict", "ask", "allow"];
const GUARD_LABELS = () => ({ strict: tr("guard.strict"), ask: tr("guard.ask"), allow: tr("guard.allow") });

function setGuardChip(mode) {
  if (!GUARD_MODES.includes(mode)) mode = "strict";
  state.guardMode = mode;
  $("guard-mode-label").textContent = GUARD_LABELS()[mode];
  for (const key of GUARD_MODES) {
    $(`gm-check-${key}`).textContent = key === mode ? "✓" : "";
  }
}

function openGuardMenu() {
  const menu = $("guard-mode-menu");
  menu.hidden = false;
  const rect = $("guard-mode-chip").getBoundingClientRect();
  menu.style.top = Math.max(8, rect.top - menu.offsetHeight - 8) + "px";
  menu.style.left = Math.max(8, rect.left) + "px";
}

function closeGuardMenu() {
  $("guard-mode-menu").hidden = true;
}

$("guard-mode-chip").addEventListener("click", (event) => {
  event.stopPropagation();
  if ($("guard-mode-menu").hidden) openGuardMenu();
  else closeGuardMenu();
});

document.addEventListener("click", (event) => {
  const menu = $("guard-mode-menu");
  if (menu.hidden) return;
  if (menu.contains(event.target) || event.target.closest("#guard-mode-chip")) return;
  closeGuardMenu();
});

for (const mode of GUARD_MODES) {
  $(`gm-${mode}`).addEventListener("click", async () => {
    closeGuardMenu();
    setGuardChip(mode);
    try {
      const params = { mode };
      if (state.sessionId) params.session_id = state.sessionId;
      await call("chat.mode", params);
    } catch (error) {
      $("conn-text").textContent = error.message;
    }
  });
}

// Подтверждение стража из потока хода: poll приносит approval_sink.pending.
let shownApprovalId = null;
const answeredApprovals = new Set();  // отвеченные вопросы не всплывают снова

function showGuardQuestion(pending) {
  if (!pending || !pending.question || !pending.id) return;  // no ghost modals
  shownApprovalId = pending.id;
  $("guard-question").textContent = pending.question;
  const modal = $("guard-modal");
  modal.classList.remove("hidden");
  modal.hidden = false;
  // Страж ждёт решения — вне экрана это стоит тоста с кликом к окну.
  if (document.hidden && window.reeve.notify) {
    window.reeve.notify({ title: "Ждёт подтверждение", body: pending.question.slice(0, 120) });
  }
}

function answerGuard(approved) {
  if (!shownApprovalId) return;
  answeredApprovals.add(shownApprovalId);
  const modal = $("guard-modal");
  modal.classList.add("hidden");
  modal.hidden = true;
  call("chat.approve", { approval_id: shownApprovalId, approved })
    .catch((error) => { $("conn-text").textContent = error.message; });
  shownApprovalId = null;
}

$("guard-allow").addEventListener("click", () => answerGuard(true));
$("guard-deny").addEventListener("click", () => answerGuard(false));

// --------------------------------------------------------------- проекты

// The «Проекты» section: named folders; tasks whose workdir matches nest
// inside. «+» opens the create-project modal (name + folder picker).
function closeProjectsBody() {
  $("projects-body").classList.add("hidden");
}

$("projects-toggle").addEventListener("click", () => {
  const body = $("projects-body");
  const willOpen = body.classList.contains("hidden");
  body.classList.toggle("hidden", !willOpen);
  $("projects-caret").textContent = willOpen ? "▾" : "▸";
  localStorage.setItem("reeve.projectsOpen", willOpen ? "1" : "0");
  if (willOpen) renderSessions();
});

(function initProjectsOpen() {
  if (localStorage.getItem("reeve.projectsOpen") === "1") return;
  $("projects-body").classList.add("hidden");
  $("projects-caret").textContent = "▸";
})();

let menuProject = null;

function openProjectMenu(project, anchor) {
  menuProject = project;
  $("pm-pin-label").textContent = project.pinned ? "Открепить" : "Закрепить";
  const menu = $("project-menu");
  menu.hidden = false;
  const rect = anchor.getBoundingClientRect();
  menu.style.top = Math.min(rect.bottom + 4, window.innerHeight - menu.offsetHeight - 8) + "px";
  menu.style.left = Math.max(8, rect.right - menu.offsetWidth) + "px";
}

function closeProjectMenu() {
  $("project-menu").hidden = true;
  menuProject = null;
}

$("pm-edit").addEventListener("click", () => {
  const project = menuProject;
  closeProjectMenu();
  if (project) openProjectModal(project);
});

$("pm-pin").addEventListener("click", () => {
  const project = menuProject;
  closeProjectMenu();
  if (!project) return;
  call("projects.pin", { project_id: project.id, pinned: !project.pinned })
    .then(() => renderSessions())
    .catch((error) => { $("conn-text").textContent = error.message; });
});

$("pm-remove").addEventListener("click", () => {
  const project = menuProject;
  closeProjectMenu();
  if (!project) return;
  call("projects.remove", { project_id: project.id })
    .then(() => renderSessions())
    .catch((error) => { $("conn-text").textContent = error.message; });
});

document.addEventListener("click", (event) => {
  const menu = $("project-menu");
  if (menu.hidden) return;
  if (menu.contains(event.target) || event.target.closest(".project-head__menu")) return;
  closeProjectMenu();
});

let pickedFolder = null;
let editingProjectId = null;

function updateProjectCreate() {
  $("project-create").disabled = !($("project-name").value.trim() && pickedFolder);
  $("project-pick").querySelector(".folder-picker__label").textContent =
    pickedFolder || "Выбрать папку";
  $("project-pick").classList.toggle("folder-picker--picked", !!pickedFolder);
}

function openProjectModal(project = null) {
  editingProjectId = project ? project.id : null;
  pickedFolder = project ? project.workdir : null;
  $("project-modal-title").textContent = project ? "Изменить проект" : "Создать проект";
  $("project-create").textContent = project ? "Сохранить" : "Создать проект";
  $("project-name").value = project ? project.name : "";
  const modal = $("project-modal");
  modal.classList.remove("hidden");
  modal.hidden = false;
  updateProjectCreate();
  $("project-name").focus({ preventScroll: true });
}

function closeProjectModal() {
  const modal = $("project-modal");
  modal.classList.add("hidden");
  modal.hidden = true;
}

$("projects-add").addEventListener("click", openProjectModal);
$("project-close").addEventListener("click", closeProjectModal);
$("project-cancel").addEventListener("click", closeProjectModal);
$("project-name").addEventListener("input", updateProjectCreate);
$("project-pick").addEventListener("click", async () => {
  const folder = await window.reeve.pickFolder();
  if (folder) {
    pickedFolder = folder;
    updateProjectCreate();
  }
});
$("project-create").addEventListener("click", async () => {
  const name = $("project-name").value.trim();
  if (!name || !pickedFolder || $("project-create").disabled) return;
  $("project-create").disabled = true;
  try {
    if (editingProjectId) {
      await call("projects.rename", { project_id: editingProjectId, name, workdir: pickedFolder });
    } else {
      await call("projects.add", { name, workdir: pickedFolder });
    }
    closeProjectModal();
    renderSessions();
  } catch (error) {
    $("project-pick").querySelector(".folder-picker__label").textContent = `Ошибка: ${error.message}`;
  } finally {
    $("project-create").disabled = false;
    updateProjectCreate();
  }
});

document.addEventListener("keydown", (event) => {
  if (event.key === "Escape" && !$("project-modal").hidden) closeProjectModal();
});

// --------------------------------------------------------------- настройки

function openSettings() {
  // The language select is set synchronously: a fast owner (or automation)
  // must not race the IPC round-trip that fills url/token.
  $("set-language").value = I18N_LANG;
  window.reeve.getSettings().then((settings) => {
    $("set-url").value = settings.serverUrl;
    $("set-token").value = settings.token;
    $("ping-result").textContent = "";
    const modal = $("settings-modal");
    modal.classList.remove("hidden");
    modal.hidden = false;
    $("set-url").focus({ preventScroll: true });
  });
}

// ------------------------------------------- мастер подключения провайдера

async function maybeShowOnboarding() {
  try {
    const status = await call("setup.status", {});
    if (status && status.provider_configured === false) await showSetup(status);
  } catch (_) {
    // старый сервер без RPC — тихо
  }
}

async function showSetup(status = null) {
  if (status) {
    $("setup-url").value = status.base_url || "";
    $("setup-model").value = status.model || "";
    $("setup-key").value = "";
    $("setup-key").placeholder = status.key_masked
      ? `${status.key_masked} (введите новый, чтобы заменить)`
      : "sk-…";
  }
  $("setup-result").textContent = "";
  const modal = $("setup-modal");
  modal.classList.remove("hidden");
  modal.hidden = false;
  $("setup-key").focus({ preventScroll: true });
}

function hideSetup() {
  const modal = $("setup-modal");
  modal.classList.add("hidden");
  modal.hidden = true;
}

$("setup-skip").addEventListener("click", hideSetup);
$("setup-save").addEventListener("click", async () => {
  const base_url = $("setup-url").value.trim();
  const api_key = $("setup-key").value.trim();
  const model = $("setup-model").value.trim();
  const result = $("setup-result");
  if (!base_url || !api_key || !model) {
    result.textContent = "Заполните все три поля.";
    return;
  }
  result.textContent = "Проверяю связь…";
  $("setup-save").disabled = true;
  try {
    const probe = await call("setup.probe", { base_url, api_key, model });
    if (!probe.ok) {
      result.textContent = `Связи нет: ${probe.detail}`;
      return;
    }
    const saved = await call("setup.save", { base_url, api_key, model });
    result.textContent = `Готово: ${saved.model}. Новые диалоги уже на этой модели.`;
    setTimeout(hideSetup, 1600);
  } catch (error) {
    result.textContent = `Ошибка: ${error.message}`;
  } finally {
    $("setup-save").disabled = false;
  }
});
$("settings-open-setup").addEventListener("click", async () => {
  const modal = $("settings-modal");
  modal.classList.add("hidden");
  modal.hidden = true;
  let status = null;
  try {
    status = await call("setup.status", {});
  } catch (_) {}
  await showSetup(status);
});

$("settings-cancel").addEventListener("click", () => {
  const modal = $("settings-modal");
  modal.classList.add("hidden");
  modal.hidden = true;
});

$("settings-save").addEventListener("click", async () => {
  await window.reeve.saveSettings({
    serverUrl: $("set-url").value.trim(),
    token: $("set-token").value.trim(),
  });
  if ($("set-language").value !== I18N_LANG) setLang($("set-language").value);
  const modal = $("settings-modal");
  modal.classList.add("hidden");
  modal.hidden = true;
  ping();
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

// ------------------------------------------------------------------ вход через Рив Облако
// The engine refuses every gated call until the device is authorized on
// the reeve-cloud platform (ping says authRequired). This overlay runs
// the device-pairing flow in-window: code from pair_start, the /pair
// page in the browser, pair_poll every 2 s until approved — then the
// gate opens and ping() refreshes the whole UI.

let authPoll = null;

function authNote(text) {
  const note = $("auth-note");
  note.textContent = text || "";
  note.classList.toggle("hidden", !text);
}

function setAuthStep(step) {
  $("auth-step-idle").classList.toggle("hidden", step !== "idle");
  $("auth-step-code").classList.toggle("hidden", step !== "code");
  $("auth-enter").classList.toggle("hidden", step !== "idle");
  $("auth-open").classList.toggle("hidden", step !== "code");
  $("auth-renew").classList.toggle("hidden", step !== "code");
}

function showAuthOverlay(cloudUrl) {
  if (!$("auth-modal").classList.contains("hidden")) return;
  $("auth-url").value = cloudUrl || "";
  setAuthStep("idle");
  authNote("");
  const modal = $("auth-modal");
  modal.classList.remove("hidden");
  modal.hidden = false;
}

function stopAuthPoll() {
  if (authPoll) {
    clearInterval(authPoll);
    authPoll = null;
  }
}

function hideAuthOverlay() {
  stopAuthPoll();
  const modal = $("auth-modal");
  modal.classList.add("hidden");
  modal.hidden = true;
}

async function startAuthLogin() {
  const url = $("auth-url").value.trim().replace(/\/+$/, "");
  if (!/^https?:\/\//i.test(url)) {
    authNote(tr("auth.wrongUrl"));
    return;
  }
  authNote(tr("auth.requesting"));
  let info;
  try {
    info = await call("cloud.pair_start", { url });
  } catch (error) {
    authNote(error.message);
    return;
  }
  authNote("");
  $("auth-code").textContent = info.code || "—";
  setAuthStep("code");
  stopAuthPoll();
  authPoll = setInterval(async () => {
    let status;
    try {
      status = await call("cloud.pair_poll");
    } catch {
      return; // a transient network blip — the next tick retries
    }
    if (status.status === "approved") {
      stopAuthPoll();
      if (status.authorized) {
        hideAuthOverlay();
        ping();
      } else {
        // Paired, but the platform check failed — retryable.
        authNote(tr("auth.checkFail"));
        setAuthStep("code");
        $("auth-renew").classList.remove("hidden");
      }
    } else if (status.status === "expired") {
      stopAuthPoll();
      authNote(tr("auth.expired"));
      setAuthStep("code");
    }
  }, 2000);
}

$("auth-enter").addEventListener("click", startAuthLogin);
$("auth-renew").addEventListener("click", () => {
  authNote("");
  startAuthLogin();
});
$("auth-open").addEventListener("click", async () => {
  const url = $("auth-url").value.trim().replace(/\/+$/, "");
  try {
    await window.reeve.openCloudPair(url);
    authNote(tr("auth.waiting"));
  } catch (error) {
    authNote(error.message);
  }
});
$("auth-url").addEventListener("keydown", (event) => {
  if (event.key === "Enter") {
    event.preventDefault();
    startAuthLogin();
  }
});

// ------------------------------------------------------------------ обновления
// The main process owns the whole update flow (check, 12-hour reminder
// rule, download): it pushes `update:available` when a notice is due and
// streams download progress; the renderer only shows the card and wires
// the three buttons. «Напомнить позже» just closes — the schedule in the
// main process decides when the card returns.

function showUpdateModal(payload) {
  updateInfo = { version: payload.version, url: payload.url };
  $("update-body").textContent = tr("update.body", {
    latest: payload.version,
    current: payload.currentVersion,
  });
  $("update-note").classList.add("hidden");
  $("update-download").disabled = false;
  $("update-download").textContent = tr("update.download");
  const modal = $("update-modal");
  modal.classList.remove("hidden");
  modal.hidden = false;
}

function hideUpdateModal() {
  const modal = $("update-modal");
  modal.classList.add("hidden");
  modal.hidden = true;
}

let updateInfo = null;
let updateDownloading = false;

window.reeve.onUpdateAvailable(showUpdateModal);

window.reeve.onUpdateProgress(({ percent }) => {
  if (!updateDownloading) return;
  $("update-download").textContent = percent != null
    ? `${tr("update.downloading")} ${percent}%`
    : tr("update.downloading");
});

$("update-later").addEventListener("click", hideUpdateModal);

$("update-whatsnew").addEventListener("click", () => {
  if (updateInfo?.url) window.reeve.openExternal(updateInfo.url).catch(() => {});
});

$("update-download").addEventListener("click", async () => {
  if (!updateInfo || updateDownloading) return;
  updateDownloading = true;
  const button = $("update-download");
  button.disabled = true;
  button.textContent = tr("update.downloading");
  const result = await window.reeve.updatesDownload();
  updateDownloading = false;
  if (result.status === "done") {
    hideUpdateModal(); // the OS installer opening is the visible feedback
  } else if (result.status === "noasset") {
    // No installer for this platform/arch in the release — the release
    // page (inside the openExternal whitelist) is the honest fallback.
    hideUpdateModal();
    window.reeve.openExternal(result.url).catch(() => {});
  } else if (result.status !== "busy") {
    const note = $("update-note");
    note.textContent = tr("update.downloadFail");
    note.classList.remove("hidden");
    button.disabled = false;
    button.textContent = tr("update.download");
  }
});

// The profile menu: app version line + the manual «Проверить обновления».
// The main-process push does the rest of the work.
function renderUpdateMenuLine() {
  window.reeve.updatesState().then((s) => {
    $("menu-appversion").textContent = tr("update.appVersion", { version: s.appVersion });
  });
}
renderUpdateMenuLine();
document.addEventListener("langchange", renderUpdateMenuLine);

$("menu-updates").addEventListener("click", async () => {
  const label = $("menu-updates").querySelector(".menu__label");
  label.textContent = tr("update.checking");
  let result;
  try {
    result = await window.reeve.updatesCheck();
  } catch {
    result = { status: "error" };
  }
  if (result.status === "available") {
    setMenu(false);
    label.textContent = tr("update.check");
    showUpdateModal(result);
    return;
  }
  label.textContent = result.status === "latest" ? tr("update.latest") : tr("update.checkFail");
  setTimeout(() => { label.textContent = tr("update.check"); }, 4000);
});


// --------------------------------------------------------------- кнопки окна

for (const [id, action] of [
  ["win-min", "minimize"],
  ["win-max", "maximize"],
  ["win-close", "close"],
]) {
  $(id).addEventListener("click", () => window.reeve.windowControl(action));
}

// Double-click on an empty spot of the topbar toggles maximize.
document.querySelector(".topbar").addEventListener("dblclick", (event) => {
  if (event.target.closest("button")) return;
  window.reeve.windowControl("maximize");
});

// --------------------------------------------------------------- сворачивание панели

// The sidebar never hides itself on resize; only these buttons collapse it.
function setSidebarVisible(visible) {
  $("app").dataset.sidebar = visible ? "visible" : "hidden";
  $("menu-toggle").setAttribute("aria-expanded", String(visible));
}

$("menu-toggle").addEventListener("click", () => setSidebarVisible(true));
$("drawer-toggle").addEventListener("click", () => setSidebarVisible(false));
// Состояние панели меняет расклад ленты — рельса пересобирается следом.
$("menu-toggle").addEventListener("click", () => scheduleRailRebuild());
$("drawer-toggle").addEventListener("click", () => scheduleRailRebuild());

// --------------------------------------------------------------- ширина панели

// Drag the right edge to resize; double-click resets. The width persists
// in localStorage for the next launches.
const SIDEBAR_MIN = 230;
const SIDEBAR_MAX = 480;
const SIDEBAR_DEFAULT = 338;

function setSidebarWidth(px) {
  const width = Math.min(SIDEBAR_MAX, Math.max(SIDEBAR_MIN, Math.round(px)));
  document.documentElement.style.setProperty("--sidebar-w", width + "px");
  return width;
}

(function initSidebarWidth() {
  const saved = parseInt(localStorage.getItem("reeve.sidebarWidth"), 10);
  if (saved) setSidebarWidth(saved);
})();

$("sidebar-resizer").addEventListener("mousedown", (event) => {
  event.preventDefault();
  const startX = event.clientX;
  const startWidth = parseFloat(getComputedStyle($("sidebar")).width);
  document.body.classList.add("sidebar-resizing");
  $("sidebar-resizer").classList.add("sidebar__resizer--active");
  const onMove = (move) => setSidebarWidth(startWidth + move.clientX - startX);
  const onUp = () => {
    document.removeEventListener("mousemove", onMove);
    document.removeEventListener("mouseup", onUp);
    document.body.classList.remove("sidebar-resizing");
    $("sidebar-resizer").classList.remove("sidebar__resizer--active");
    localStorage.setItem(
      "reeve.sidebarWidth",
      String(parseInt(getComputedStyle($("sidebar")).width, 10))
    );
  };
  document.addEventListener("mousemove", onMove);
  document.addEventListener("mouseup", onUp);
});

$("sidebar-resizer").addEventListener("dblclick", () => {
  setSidebarWidth(SIDEBAR_DEFAULT);
  localStorage.setItem("reeve.sidebarWidth", String(SIDEBAR_DEFAULT));
});

// --------------------------------------------------------------- меню профиля

function setMenu(open) {
  $("profile-menu").hidden = !open;
  $("profile-toggle").setAttribute("aria-expanded", String(open));
}

$("profile-toggle").addEventListener("click", (event) => {
  event.stopPropagation();
  setMenu($("profile-menu").hidden);
});

document.addEventListener("click", (event) => {
  if ($("profile-menu").hidden) return;
  const menu = $("profile-menu");
  if (menu.contains(event.target) || $("profile-toggle").contains(event.target)) return;
  setMenu(false);
});

document.addEventListener("keydown", (event) => {
  if (event.key !== "Escape") return;
  if (!$("update-modal").hidden) {
    hideUpdateModal();
    return;
  }
  if (!$("settings-modal").hidden) {
    $("settings-modal").hidden = true;
    return;
  }
  if (!$("profile-menu").hidden) {
    setMenu(false);
    return;
  }
});

document.addEventListener("keydown", (event) => {
  if ((event.ctrlKey || event.metaKey) && event.key.toLowerCase() === "n") {
    event.preventDefault();
    newChat();
  }
});

// --------------------------------------------------------------- автосайз поля

const field = $("prompt");
function autosize() {
  field.style.height = "auto";
  field.style.height = Math.min(field.scrollHeight, 220) + "px";
}
field.addEventListener("input", autosize);

// Enter — отправить (как в мессенджерах); Shift+Enter — новая строка.
field.addEventListener("keydown", (event) => {
  if (event.key === "Enter" && !event.shiftKey && !event.isComposing) {
    event.preventDefault();
    $("composer").requestSubmit();
  }
});

// --------------------------------------------------------------- старт

// Быстрые действия: подставляют текст в поле ввода; тексты — из каталога
// (переключение языка обновляет и подписи, и подставляемые промпты).
function applyIdeas() {
  const ideaKeys = [
    { prompt: "startup.ideaFolder", label: "startup.ideaFolderLabel" },
    { prompt: "startup.ideaHistory", label: "startup.ideaHistoryLabel" },
    { prompt: "startup.ideaLoop", label: "startup.ideaCode" },
    { prompt: "startup.ideaAbilities", label: "startup.ideaAbilitiesLabel" },
  ];
  document.querySelectorAll(".idea").forEach((button, index) => {
    const key = ideaKeys[index];
    if (!key) return;
    button.dataset.prompt = tr(key.prompt);
    const label = button.querySelector("span");
    if (label) label.textContent = tr(key.label);
  });
}
applyIdeas();

for (const button of document.querySelectorAll(".idea")) {
  button.addEventListener("click", () => {
    field.value = button.dataset.prompt || "";
    autosize();
    field.focus({ preventScroll: true });
  });
}

document.addEventListener("langchange", () => {
  setGreeting();
  applyIdeas();
  // Dynamic surfaces re-render in the new language: the guard chip label,
  // the task list (ages + the «Сессия …» fallback template).
  if (state.guardMode) setGuardChip(state.guardMode);
  renderSessions();
  // Чип задач и его карточка тоже говорят на выбранном языке.
  if (planChipData) {
    const chip = $("plan-chip");
    chip.textContent = `${tr("plan.chip")} ${planChipData.done}/${planChipData.total}`;
    chip.title = tr("plan.chipTitle");
    if (!document.querySelector("#plan-pop").classList.contains("hidden")) renderPlanPop();
  }
});

function setGreeting() {
  const hour = new Date().getHours();
  const key =
    hour < 5 ? "startup.greeting.night" :
    hour < 12 ? "startup.greeting.morning" :
    hour < 17 ? "startup.greeting.day" : "startup.greeting.evening";
  $("greeting").textContent = tr(key) + tr("startup.greetingSuffix");
}

(async function init() {
  setGreeting();
  const settings = await window.reeve.getSettings();
  // ping с автоповтором: сервер мог ещё подниматься
  let attempts = 0;
  while (!(await ping()) && attempts < 10) {
    attempts += 1;
    setConnection(false, `подключение… (попытка ${attempts + 1})`);
    await new Promise((resolve) => setTimeout(resolve, 3000));
  }
  // Чипы модели и стража показывают фактический выбор сервера (мог
  // переключить через меню в прошлой сессии работы).
  try {
    const models = await call("models.list");
    state.modelName = models.current || state.modelName;
    $("model-name").textContent = state.modelName;
    if (models.mode) setGuardChip(models.mode);
  } catch {}
  renderSessions();
  // Черновик списка предложений — иначе первая отрисовка ждёт 30-секундный тик.
  renderProposals().catch(() => {});
  renderPending().catch(() => {});
  renderJobs().catch(() => {});
  // Сводка изменений последнего хода: сервер помнит её в JSON —
  // чип «Изменено файлов» оживает и после перезапуска.
  updateFilesChip().catch(() => {});
  // Ненастроенный провайдер — мастер первого запуска сразу.
  window.__setupShown = true;
  maybeShowOnboarding();
  // Reload-восстановление: reopen последнего диалога — история текстов
  // из хранилища, лента операций из кольца, идущий ход переподключается.
  const lastSession = localStorage.getItem("reeve.lastSession");
  if (lastSession) {
    await renderSessions();
    const known = (state.sessions || []).some((item) => item.id === lastSession);
    if (known) await openSession(lastSession);
    else localStorage.removeItem("reeve.lastSession");  // устаревший указатель — гасим молча
  }
  field.focus({ preventScroll: true });
})();

// ───────────────────── правая панель: файлы · браузер · терминал · ревью

// Per-type file icons drawn as inline SVG: the system has no color-emoji
// font, so emoji rendered as tofu boxes. Popular formats get their real
// marks (Python snakes, JS/TS/… badges), rare ones keep a page icon.
const FILE_BADGES = {
  js: ["JS", "#F7DF1E", "#1d1d1d", 6.2],
  mjs: ["JS", "#F7DF1E", "#1d1d1d", 6.2],
  cjs: ["JS", "#F7DF1E", "#1d1d1d", 6.2],
  ts: ["TS", "#3178C6", "#ffffff", 6.2],
  tsx: ["TS", "#3178C6", "#ffffff", 6.2],
  json: ["{ }", "#5b6270", "#ffffff", 5.4],
  md: ["MD", "#4d76ae", "#ffffff", 6.2],
  html: ["<>", "#E34C26", "#ffffff", 6.5],
  htm: ["<>", "#E34C26", "#ffffff", 6.5],
  css: ["#", "#264DE4", "#ffffff", 8],
  toml: ["T", "#9c4a1a", "#ffffff", 8],
  yml: ["Y", "#8e44ad", "#ffffff", 8],
  yaml: ["Y", "#8e44ad", "#ffffff", 8],
  sh: ["$", "#2f6d3f", "#7ee787", 8],
  bash: ["$", "#2f6d3f", "#7ee787", 8],
  rs: ["RS", "#DEA584", "#1d1d1d", 5.4],
  go: ["GO", "#00ADD8", "#1d1d1d", 5.6],
  java: ["J", "#E76F00", "#ffffff", 8],
  sql: ["DB", "#336791", "#ffffff", 5.6],
  c: ["C", "#5C6BC0", "#ffffff", 8],
  h: ["C", "#5C6BC0", "#ffffff", 8],
  cpp: ["C++", "#5C6BC0", "#ffffff", 4.6],
};

const FILE_ICON_EXT = {
  image: ["png", "jpg", "jpeg", "gif", "webp", "svg", "ico", "bmp"],
  pdf: ["pdf"],
  doc: ["txt", "rst", "rtf", "log"],
  archive: ["zip", "tar", "gz", "bz2", "xz", "7z", "rar"],
  config: ["env", "ini", "conf", "cfg", "lock", "example", "editorconfig", "gitignore"],
};

function fileIconSvg(entry) {
  const wrap = (inner) =>
    `<svg viewBox="0 0 16 16" width="15" height="15" aria-hidden="true">${inner}</svg>`;
  const badge = (label, bg, fg, size) =>
    wrap(
      `<rect x="1" y="1" width="14" height="14" rx="3" fill="${bg}"/>` +
      `<text x="8" y="8.3" text-anchor="middle" dominant-baseline="central" ` +
      `font-family="system-ui, sans-serif" font-weight="700" font-size="${size}" fill="${fg}">${label}</text>`,
    );
  if (entry.is_dir) {
    return wrap(
      '<path fill="#6f9fd8" d="M2 4.6A1.6 1.6 0 0 1 3.6 3h2.9l1.4 1.7h4.5A1.6 1.6 0 0 1 14 6.3v5.1A1.6 1.6 0 0 1 12.4 13H3.6A1.6 1.6 0 0 1 2 11.4z"/>',
    );
  }
  const ext = entry.name.includes(".") ? entry.name.split(".").pop().toLowerCase() : "";
  // Python: the simplified two-snake mark, blue top + yellow mirror.
  if (ext === "py") {
    const snake =
      "M7.9 1.2c-.65 0-1.23.06-1.73.17-1.5.33-1.79 1.03-1.79 2.3v1.67h3.5v.55H3.05" +
      "c-1.34 0-2.51.8-2.88 2.33-.42 1.75-.43 2.85 0 4.68.33 1.37 1.11 2.35 2.45 2.35" +
      "h1.58v-2c0-1.53 1.32-2.88 2.87-2.88h3.5c1.28 0 2.3-1.05 2.3-2.32V3.67" +
      "c0-1.24-1.05-2.17-2.3-2.38-.71-.12-1.44-.17-2.12-.16z";
    return wrap(
      `<path fill="#3776AB" d="${snake}"/><circle fill="#1d1d1d" cx="6.5" cy="3.5" r="0.62"/>` +
      `<g transform="rotate(180 8 8)"><path fill="#FFD43B" d="${snake}"/><circle fill="#1d1d1d" cx="6.5" cy="3.5" r="0.62"/></g>`,
    );
  }
  if (FILE_BADGES[ext]) {
    const [label, bg, fg, size] = FILE_BADGES[ext];
    return badge(label, bg, fg, size);
  }
  const kind = Object.keys(FILE_ICON_EXT).find((k) => FILE_ICON_EXT[k].includes(ext)) || "file";
  const page = "M4 1.8h4.6L12.8 6v8.2a1.3 1.3 0 0 1-1.3 1.3H4a1.3 1.3 0 0 1-1.3-1.3V3.1A1.3 1.3 0 0 1 4 1.8z";
  const pageShape = (color) =>
    `<path fill="none" stroke="${color}" d="${page}"/><path stroke="${color}" d="M8.6 1.8v4.2h4.2"/>`;
  if (kind === "image") {
    return wrap(
      `${pageShape("#6fbf8a")}<circle fill="#6fbf8a" cx="6.2" cy="7" r="1"/>` +
      '<path fill="none" stroke="#6fbf8a" d="M4.6 12l2.2-2.7 1.9 2.2 1.5-1.8 2 2.3"/>',
    );
  }
  if (kind === "pdf") {
    return wrap(`<path fill="#e27a7a" d="${page}"/><path fill="#1d1d1d" d="M8.6 1.8v4.2h4.2z"/>`);
  }
  if (kind === "doc") {
    return wrap(
      `${pageShape("#9aa4b2")}<path stroke="#9aa4b2" d="M5.6 8.4h4.8M5.6 10.6h4.8M5.6 6.2h2.4"/>`,
    );
  }
  if (kind === "archive") {
    return wrap(
      '<path fill="none" stroke="#d8a46f" d="M3.4 3.2h9.2v10.6H3.4z"/><path stroke="#d8a46f" d="M8 3.2v2.6M8 7.4v1.4"/><circle fill="#d8a46f" cx="8" cy="10.4" r="1"/>',
    );
  }
  if (kind === "config") {
    return wrap(
      '<path stroke="#d8c46f" d="M3 5.4h10M3 10.6h10"/><circle fill="#d8c46f" cx="6" cy="5.4" r="1.4"/><circle fill="#d8c46f" cx="10" cy="10.6" r="1.4"/>',
    );
  }
  return wrap(pageShape("#9aa4b2"));
}

// The panel browses the current project folder (or the server's workdir);
// updated from ping / openSession / startTaskInProject.
state.panelWorkdir = "";
function setPanelWorkdir(path) {
  if (!path || state.panelWorkdir === path) return;
  state.panelWorkdir = path;
  if (panelActiveTab() === "files") filesNavigate("");
  if (panelActiveTab() === "review") loadReview();
}

function panelActiveTab() {
  return document.querySelector(".sidepanel__tab.active")?.dataset.panelTab || "files";
}

function setPanel(visible) {
  $("app").dataset.panel = visible ? "visible" : "hidden";
  localStorage.setItem("reeve.panelVisible", visible ? "1" : "0");
  // Полоса секций в топбаре живёт вместе с панелью.
  $("sidepanel__tabs")?.classList.remove("hidden");  // вкладки живут в панели
  if (visible) panelOnShow(panelActiveTab());
}

$("panel-toggle").addEventListener("click", () => setPanel(panelHidden()));
$("panel-close").addEventListener("click", () => setPanel(false));
// ▼ — дропдаун секций с поиском: клик по строке открывает секцию.
const SECTIONS = [
  { tab: "files", name: "Файлы" },
  { tab: "browser", name: "Браузер" },
  { tab: "terminal", name: "Терминал" },
  { tab: "review", name: "Ревью" },
  { tab: "checkpoints", name: "Чекпойнты" },
];

function toggleTabsDrop() {
  const drop = $("tabs-drop");
  if (!drop) return;
  if (!drop.classList.contains("hidden")) {
    drop.classList.add("hidden");
    return;
  }
  $("tabs-search").value = "";
  renderTabsDrop("");
  const rect = $("tab-chevron").getBoundingClientRect();
  drop.style.left = `${Math.max(8, rect.left - 6)}px`;
  drop.style.top = `${rect.bottom + 6}px`;
  drop.classList.remove("hidden");
  $("tabs-search").focus();
}

function renderTabsDrop(filter) {
  const list = $("tabs-drop-list");
  if (!list) return;
  list.innerHTML = "";
  const needle = (filter || "").trim().toLowerCase();
  const active = document.querySelector(".sidepanel__tab.active")?.dataset.panelTab;
  for (const section of SECTIONS) {
    if (needle && !section.name.toLowerCase().includes(needle)) continue;
    const row = document.createElement("button");
    row.type = "button";
    row.className = "tabs-drop__row" + (section.tab === active ? " tabs-drop__row--active" : "");
    row.textContent = section.name;
    row.addEventListener("click", () => {
      setPanel(true);
      activatePanelTab(section.tab);
      $("tabs-drop").classList.add("hidden");
    });
    list.append(row);
  }
  if (!list.children.length) {
    const empty = document.createElement("div");
    empty.className = "tabs-drop__empty";
    empty.textContent = "Ничего не найдено.";
    list.append(empty);
  }
}

$("tab-chevron").addEventListener("click", toggleTabsDrop);
$("tabs-search").addEventListener("input", (event) => renderTabsDrop(event.target.value));
document.addEventListener("click", (event) => {
  const drop = $("tabs-drop");
  if (!drop || drop.classList.contains("hidden")) return;
  if (event.target.closest("#tabs-drop") || event.target.closest("#tab-chevron")) return;
  drop.classList.add("hidden");
});
document.addEventListener("keydown", (event) => {
  if (event.key === "Escape") $("tabs-drop")?.classList.add("hidden");
});
// «+» — лаунчер: панель открывается на сетке секций, клик по карточке
// открывает саму секцию.
$("tab-new").addEventListener("click", () => {
  setPanel(true);
  activatePanelTab("launcher");
});
for (const card of document.querySelectorAll(".launcher__card")) {
  card.querySelector(".launcher__open").addEventListener("click", (event) => {
    event.stopPropagation();
    activatePanelTab(card.dataset.open);
  });
  card.addEventListener("click", () => activatePanelTab(card.dataset.open));
}
// Верхние вкладки секций: открыть панель прямо на секции (как в референсе).
for (const tab of document.querySelectorAll(".sidepanel__tab--new, .sidepanel__tab--chev")) {
  tab.addEventListener("click", () => {
    if (tab.classList.contains("sidepanel__tab--chev")) { toggleTabsDrop(); return; }
    setPanel(true);
    activatePanelTab("launcher");
  });
}
function panelHidden() {
  return $("app").dataset.panel !== "visible";
}

// Tab switching: panes toggle, lazily loaded content on first show.
function activatePanelTab(name) {
  for (const tab of document.querySelectorAll(".sidepanel__tab")) {
    tab.classList.toggle("active", tab.dataset.panelTab === name);
  }
  for (const tab of document.querySelectorAll(".sidepanel__tab")) {
    tab.classList.toggle("active", tab.dataset.panelTab === name);
  }
  for (const pane of document.querySelectorAll(".panel-pane")) {
    pane.classList.toggle("hidden", pane.id !== `pane-${name}`);
  }
  panelOnShow(name);
}

for (const tab of document.querySelectorAll(".sidepanel__tab")) {
  tab.addEventListener("click", () => {
    // «+» и «▾» не имеют data-panel-tab — у них свои обработчики;
    // без guard их клик скрывал все панели разом.
    if (!tab.dataset.panelTab) return;
    activatePanelTab(tab.dataset.panelTab);
  });
}

function panelOnShow(name) {
  if (name === "files") filesNavigate(filesCwd || "");
  else if (name === "terminal") terminalEnsure();
  else if (name === "review") loadReview();
  else if (name === "checkpoints") loadCheckpoints();
}

// Panel width: drag the resizer, double-click resets. Same pattern as the sidebar.
const PANEL_MIN = 280, PANEL_MAX = 1100, PANEL_DEFAULT = 420;
function setPanelWidth(px) {
  const width = Math.max(PANEL_MIN, Math.min(PANEL_MAX, px));
  document.documentElement.style.setProperty("--panel-w", `${width}px`);
}
setPanelWidth(Number(localStorage.getItem("reeve.panelWidth")) || PANEL_DEFAULT);
{
  const resizer = $("panel-resizer");
  resizer.addEventListener("mousedown", (event) => {
    const startX = event.clientX;
    const current = parseInt(
      getComputedStyle(document.documentElement).getPropertyValue("--panel-w"), 10,
    ) || PANEL_DEFAULT;
    document.body.classList.add("panel-resizing");
    resizer.classList.add("sidepanel__resizer--active");
    const onMove = (move) => {
      setPanelWidth(current - (move.clientX - startX));
    };
    const onUp = () => {
      document.body.classList.remove("panel-resizing");
      resizer.classList.remove("sidepanel__resizer--active");
      window.removeEventListener("mousemove", onMove);
      window.removeEventListener("mouseup", onUp);
      const width = parseInt(
        getComputedStyle(document.documentElement).getPropertyValue("--panel-w"), 10,
      );
      localStorage.setItem("reeve.panelWidth", String(width));
    };
    window.addEventListener("mousemove", onMove);
    window.addEventListener("mouseup", onUp);
    event.preventDefault();
  });
  resizer.addEventListener("dblclick", () => {
    setPanelWidth(PANEL_DEFAULT);
    localStorage.setItem("reeve.panelWidth", String(PANEL_DEFAULT));
  });
}

// Files tab state: current directory, the back stack, the panel's workdir.
let filesCwd = "";
const filesBack = [];

function panelWorkdir() {
  return state.panelWorkdir;
}



async function filesNavigate(path, { push = true } = {}) {
  const workdir = panelWorkdir();
  if (!workdir) return;
  if (push && filesCwd && !previewIsOpen()) filesBack.push(filesCwd);
  closePreview(false);
  let result;
  try {
    result = await call("files.list", { workdir, path: path || "" });
  } catch (error) {
    $("files-list").innerHTML = "";
    const empty = document.createElement("div");
    empty.className = "panel-empty";
    empty.textContent = error.message;
    $("files-list").appendChild(empty);
    return;
  }
  filesCwd = result.path || "";
  renderFilesCrumbs(workdir, filesCwd);
  const list = $("files-list");
  list.innerHTML = "";
  if (!result.entries.length) {
    const empty = document.createElement("div");
    empty.className = "panel-empty";
    empty.textContent = "Папка пуста";
    list.appendChild(empty);
    return;
  }
  // Служебные папки по умолчанию вне списка — переключатель рядом
  // с крошками возвращает их (зависимость сохраняется в localStorage).

  const showService = localStorage.getItem("files.showService") === "1";
  const entries = result.entries.filter(
    (entry) => showService || !entry.service
  );
  if (!entries.length) {
    const empty = document.createElement("div");
    empty.className = "panel-empty";
    empty.textContent = showService ? "Папка пуста" : "Папка пуста (служебные папки скрыты)";
    list.appendChild(empty);
    return;
  }
  const toggle = document.createElement("button");
  toggle.type = "button";
  toggle.className = "files-service-toggle";
  toggle.textContent = showService ? "Скрыть служебные" : "Показать служебные";
  toggle.addEventListener("click", () => {
    localStorage.setItem("files.showService", showService ? "0" : "1");
    filesNavigate(filesCwd);
  });
  list.appendChild(toggle);
  for (const entry of entries) {
    const row = document.createElement("div");
    row.className = `file-row${entry.is_dir ? " file-row--dir" : ""}${entry.service ? " file-row--service" : ""}`;
    const icon = document.createElement("span");
    icon.className = "file-row__icon";
    icon.innerHTML = fileIconSvg(entry);
    const name = document.createElement("span");
    name.className = "file-row__name";
    name.textContent = entry.name;
    const size = document.createElement("span");
    size.className = "file-row__size";
    size.textContent = entry.size;
    row.append(icon, name, size);
    const child = filesCwd ? `${filesCwd}/${entry.name}` : entry.name;
    row.addEventListener("click", () => {
      if (entry.is_dir) filesNavigate(child);
      else openPreview(child, entry.name);
    });
    list.appendChild(row);
  }
}

function renderFilesCrumbs(workdir, relative) {
  const crumbs = $("files-crumbs");
  crumbs.innerHTML = "";
  const root = String(workdir).split("/").filter(Boolean).pop() || "/";
  const parts = relative ? relative.split("/") : [];
  const addCrumb = (label, path, current) => {
    const button = document.createElement("button");
    button.className = `files__crumb${current ? " current" : ""}`;
    button.textContent = label;
    button.addEventListener("click", () => filesNavigate(path));
    crumbs.appendChild(button);
  };
  addCrumb(root, "", !parts.length);
  parts.forEach((part, index) => {
    const sep = document.createElement("span");
    sep.className = "files__crumb-sep";
    sep.textContent = "›";
    crumbs.appendChild(sep);
    addCrumb(part, parts.slice(0, index + 1).join("/"), index === parts.length - 1);
  });
}

$("files-refresh").addEventListener("click", () => filesNavigate(filesCwd, { push: false }));
$("files-back").addEventListener("click", () => {
  if (previewIsOpen()) { closePreview(); return; }  // список смонтирован — просто показать
  const previous = filesBack.pop();
  filesNavigate(previous || "", { push: false });
});

function previewIsOpen() { return !$("files-preview").classList.contains("hidden"); }

function closePreview() {
  // Список остаётся смонтированным — предпросмотр прячется, список показывается.
  if (!previewIsOpen()) return;
  $("files-preview").classList.add("hidden");
  $("files-list").classList.remove("hidden");
  $("files-preview-body").innerHTML = "";
}

async function openPreview(path, name) {
  const workdir = panelWorkdir();
  let result;
  try {
    result = await call("files.read", { workdir, path });
  } catch (error) {
    addAgentMessage(`Ошибка: ${error.message}`);
    return;
  }
  const body = $("files-preview-body");
  body.innerHTML = "";
  const nameLabel = $("files-preview-name");
  nameLabel.textContent = name;
  nameLabel.dataset.path = `${workdir}/${path}`;
  $("files-preview").classList.remove("hidden");
  $("files-list").classList.add("hidden");  // preview owns the pane
  if (result.kind === "text") {
    renderCodeView(body, result.content, name, result.truncated);
  } else if (result.kind === "image") {
    const img = document.createElement("img");
    img.src = `data:${result.mime};base64,${result.content}`;
    img.alt = name;
    body.appendChild(img);
  } else if (result.kind === "pdf") {
    const frame = document.createElement("webview");
    body.appendChild(frame);
    // Server URL, not a data: one — Chromium blocks top-level data:
    // navigation, so the PDF viewer would silently stay blank.
    window.reeve
      .fileUrl(panelWorkdir(), path)
      .then((url) => { frame.src = url; })
      .catch((error) => { body.textContent = `Ошибка: ${error.message}`; });
  }
}

$("files-preview-close").addEventListener("click", () => closePreview());
$("files-open-system").addEventListener("click", () => {
  const absolute = $("files-preview-name").dataset.path;
  if (absolute) window.reeve.openPath(absolute).catch(() => {});
});

// ─── Браузер: навигация, адресная строка и меню «⋯»
// Один webview на всю панель — пересоздание каждый раз убивало бы
// историю для кнопок назад/вперёд.

let browserFrame = null; // текущий webview (null, пока адрес не введён)
let browserUrl = "";     // адрес для «открыть снаружи» и экспортов

function browserEnsureFrame() {
  const view = $("browser-view");
  if (browserFrame) return browserFrame;
  view.innerHTML = "";
  const frame = document.createElement("webview");
  frame.setAttribute("allowpopups", "");
  view.appendChild(frame);
  // Синхронизировать адрес и доступность кнопок после каждой навигации
  // (в т.ч. переходы по ссылкам внутри страницы).
  const sync = () => browserSyncNav(frame);
  frame.addEventListener("did-navigate", sync);
  frame.addEventListener("did-navigate-in-page", sync);
  browserFrame = frame;
  return frame;
}

function browserSyncNav(frame) {
  try {
    const url = frame.getURL();
    if (url && url !== "about:blank") {
      browserUrl = url;
      $("browser-url").value = url;
      $("browser-reload").disabled = false;
    }
    $("browser-back").disabled = !frame.canGoBack();
    $("browser-fwd").disabled = !frame.canGoForward();
  } catch {
    // webview ещё не готов (dom-ready не случился) — состояние по умолчанию
  }
}

$("browser-form").addEventListener("submit", (event) => {
  event.preventDefault();
  const raw = $("browser-url").value.trim();
  if (!raw) return;
  const url = /^[a-z]+:\/\//i.test(raw) ? raw : `https://${raw}`;
  if (browserFrame && url === browserUrl) {
    browserFrame.reload();
    return;
  }
  browserUrl = url;
  browserEnsureFrame().src = url;
});

$("browser-back").addEventListener("click", () => browserFrame && browserFrame.goBack());
$("browser-fwd").addEventListener("click", () => browserFrame && browserFrame.goForward());
$("browser-reload").addEventListener("click", () => browserFrame && browserFrame.reload());

// Меню «⋯»: открыть снаружи, экспорт PNG/PDF, DevTools
const browserMenu = $("browser-menu");

$("browser-menu-btn").addEventListener("click", (event) => {
  event.stopPropagation();
  browserMenu.classList.toggle("hidden");
});

document.addEventListener("click", (event) => {
  if (browserMenu.classList.contains("hidden")) return;
  if (browserMenu.contains(event.target) || event.target.closest("#browser-menu-btn")) return;
  browserMenu.classList.add("hidden");
});

$("browser-open-external").addEventListener("click", () => {
  browserMenu.classList.add("hidden");
  if (/^https?:\/\//i.test(browserUrl)) {
    window.reeve.openUrl(browserUrl).catch(() => {});
  }
});

$("browser-export-png").addEventListener("click", async () => {
  browserMenu.classList.add("hidden");
  if (!browserFrame) return;
  try {
    const image = await browserFrame.capturePage();
    const path = await window.reeve.saveBlob({
      data: image.toPNG(),
      defaultName: `reeve-page-${Date.now()}.png`,
      filters: [{ name: "Изображение PNG", extensions: ["png"] }],
    });
    if (path) addAgentMessage(`Снимок сохранён: ${path}`);
  } catch (error) {
    addAgentMessage(`Ошибка: ${error.message}`);
  }
});

$("browser-export-pdf").addEventListener("click", async () => {
  browserMenu.classList.add("hidden");
  if (!browserFrame) return;
  try {
    const data = await browserFrame.printToPDF({ printBackground: true });
    const path = await window.reeve.saveBlob({
      data,
      defaultName: `reeve-page-${Date.now()}.pdf`,
      filters: [{ name: "Документ PDF", extensions: ["pdf"] }],
    });
    if (path) addAgentMessage(`PDF сохранён: ${path}`);
  } catch (error) {
    addAgentMessage(`Ошибка: ${error.message}`);
  }
});

$("browser-devtools").addEventListener("click", () => {
  browserMenu.classList.add("hidden");
  if (browserFrame) browserFrame.openDevTools();
});

// ─── Терминал: xterm + node-pty (ленивая инициализация при первом открытии)

let terminal = null;
let terminalPtyId = null;
let terminalUnsubData = null;
let terminalUnsubExit = null;

function terminalEnsure() {
  if (terminal) {
    terminal.focus();
    terminalFit();
    return;
  }
  if (typeof window.Terminal !== "function") {
    $("term-host").innerHTML = "";
    const empty = document.createElement("div");
    empty.className = "panel-empty";
    empty.textContent = "Библиотека терминала не загрузилась — перезапустите приложение.";
    $("term-host").appendChild(empty);
    return;
  }
  terminal = new window.Terminal({
    fontFamily: 'ui-monospace, "SF Mono", Menlo, Consolas, monospace',
    fontSize: 12,
    cursorBlink: true,
    theme: { background: "#101010", foreground: "#e6e6e6" },
  });
  const fitCtor = window.FitAddon && (window.FitAddon.FitAddon || window.FitAddon);
  const fit = fitCtor ? new fitCtor() : null;
  if (fit) terminal.loadAddon(fit);
  terminal.open($("term-host"));
  terminalFit = () => {
    if (!fit) return;
    try { fit.fit(); } catch {}
    if (terminalPtyId) {
      window.reeve.ptyResize(terminalPtyId, terminal.cols, terminal.rows);
    }
  };
  terminal.onData((data) => {
    if (terminalPtyId) window.reeve.ptyWrite(terminalPtyId, data);
  });
  terminalUnsubData = window.reeve.ptyData(({ id, data }) => {
    if (id === terminalPtyId) terminal.write(data);
  });
  terminalUnsubExit = window.reeve.ptyExit(({ id, exitCode }) => {
    if (id === terminalPtyId) {
      terminal.write(`\r\n\u001b[33m[процесс завершён, код ${exitCode}]\u001b[0m\r\n`);
      terminalPtyId = null;
    }
  });
  const workdir = panelWorkdir();
  window.reeve.ptyCreate({ cwd: workdir, cols: terminal.cols, rows: terminal.rows }).then((answer) => {
    if (!answer || !answer.ok) {
      terminal.write(`\u001b[31m${(answer && answer.error) || "pty недоступен"}\u001b[0m\r\n`);
      return;
    }
    terminalPtyId = answer.id;
    terminal.write(`Рив · терминал · ${workdir || "~"}\r\n`);
    terminalFit();
    terminal.focus();
  });
}

function terminalFit() {
  // назначается в terminalEnsure (нужен экземпляр fit-аддона)
}
window.addEventListener("resize", () => {
  if (terminal && panelActiveTab() === "terminal") terminalFit();
});

// ─── Ревью: git-статус + дифф рабочей папки

// --------------------------------------------------- чекпоинты (панель)

let ckptHash = null;

async function loadCheckpoints() {
  const workdir = panelWorkdir();
  $("ckpt-workdir").textContent = workdir || "Нет рабочей папки";
  ckptHash = null;
  $("ckpt-actions").classList.add("hidden");
  const box = $("ckpt-list");
  if (!workdir) {
    box.innerHTML = `<div class="panel-empty">Нет рабочей папки</div>`;
    return;
  }
  let rows;
  try {
    rows = await call("checkpoints.list", { workdir });
  } catch (error) {
    box.innerHTML = `<div class="panel-empty">Снимки недоступны: ${escapeHtml(error.message)}</div>`;
    return;
  }
  if (!rows.length) {
    box.innerHTML = `<div class="panel-empty">Снимков для этой папки нет — появятся после первой правки файлов.</div>`;
    return;
  }
  box.innerHTML = "";
  for (const row of rows) {
    const item = document.createElement("div");
    item.className = "ckpt__row";
    item.dataset.hash = row.hash;
    const num = document.createElement("span");
    num.className = "ckpt__num";
    num.textContent = String(row.number);
    const label = document.createElement("span");
    label.className = "ckpt__label";
    label.textContent = `${row.hash.slice(0, 12)} · ${row.reason}`;
    const when = document.createElement("span");
    when.className = "ckpt__when";
    when.textContent = row.taken_at;
    item.append(num, label, when);
    item.addEventListener("click", () => selectCheckpoint(workdir, row, item));
    box.appendChild(item);
  }
}

async function selectCheckpoint(workdir, row, item) {
  for (const el of document.querySelectorAll(".ckpt__row")) el.classList.remove("ckpt__row--active");
  item.classList.add("ckpt__row--active");
  ckptHash = row.hash;
  const actions = $("ckpt-actions");
  const box = $("ckpt-pending");
  actions.classList.remove("hidden");
  $("ckpt-rollback").disabled = true;
  box.textContent = "Смотрю, какие файлы изменятся…";
  let info;
  try {
    info = await call("checkpoints.pending", { workdir, hash: row.hash });
  } catch (error) {
    box.textContent = `Ошибка: ${error.message}`;
    return;
  }
  box.innerHTML = "";
  const head = document.createElement("div");
  head.textContent = info.unknown
    ? "Не удалось определить, какие файлы изменятся — откат всё ещё обратим."
    : `Будет перезаписано или возвращено файлов: ${info.pending.length}.`;
  box.appendChild(head);
  if (!info.unknown && info.foreign_files.length) {
    const foreign = document.createElement("div");
    foreign.className = "ckpt__foreign";
    foreign.textContent = `Из них ${info.foreign_files.length} агент не писал — возможно, ваши правки: ` +
      info.foreign_files.slice(0, 8).join(", ") + (info.foreign_files.length > 8 ? " …" : "");
    box.appendChild(foreign);
  }
  $("ckpt-rollback").disabled = false;
}

$("ckpt-refresh").addEventListener("click", () => loadCheckpoints());
$("ckpt-agent-only").addEventListener("change", () => {
  // Пересчёт не нужен: флаг применяется в момент отката.
});
$("ckpt-rollback").addEventListener("click", async () => {
  const workdir = panelWorkdir();
  if (!workdir || !ckptHash) return;
  const agentOnly = $("ckpt-agent-only").checked;
  if (!window.confirm("Восстановить снимок? Текущее состояние будет сохранено снимком — откат можно отменить.")) return;
  $("ckpt-rollback").disabled = true;
  try {
    const result = await call("checkpoints.rollback", { workdir, hash: ckptHash, agent_only: agentOnly });
    if (!result.ok) throw new Error(result.error || "откат не удался");
    $("ckpt-pending").textContent = `Восстановлено: ${result.restored}.`;
    await loadCheckpoints();
    if (result.back_to) {
      // Откат обратим: кнопка возвращает состояние до него одним кликом.
      const undo = document.createElement("button");
      undo.className = "ckpt__rollback";
      undo.textContent = "Отменить этот откат (вернуть как было)";
      undo.addEventListener("click", () => {
        undo.disabled = true;
        call("checkpoints.rollback", { workdir, hash: result.back_to })
          .then((res) => {
            if (!res.ok) throw new Error(res.error || "не удалось");
            $("ckpt-pending").textContent = `Откат отменён: восстановлено ${res.restored}.`;
            undo.remove();
            loadCheckpoints();
          })
          .catch((error) => {
            $("ckpt-pending").textContent = `Ошибка: ${error.message}`;
            undo.disabled = false;
          });
      });
      $("ckpt-actions").appendChild(undo);
    }
  } catch (error) {
    $("ckpt-pending").textContent = `Ошибка: ${error.message}`;
    $("ckpt-rollback").disabled = false;
  }
});

async function loadReview() {
  const workdir = panelWorkdir();
  if (!workdir) {
    $("review-summary").textContent = "Нет рабочей папки";
    return;
  }
  $("review-summary").textContent = tr("review.loading");
  let result;
  try {
    result = await call("review.diff", { workdir });
  } catch (error) {
    $("review-summary").textContent = `Ошибка: ${error.message}`;
    $("review-files").innerHTML = "";
    $("review-diff").innerHTML = "";
    return;
  }
  if (!result.is_git) {
    $("review-summary").textContent = result.message || "Это не git-репозиторий";
    $("review-files").innerHTML = "";
    $("review-diff").innerHTML = "";
    return;
  }
  const changed = result.status.length;
  $("review-summary").textContent =
    changed ? `Изменений: ${changed}` + (result.truncated ? " (дифф усечён)" : "") : "Изменений нет";
  const filesBox = $("review-files");
  filesBox.innerHTML = "";
  const diffBox = $("review-diff");
  diffBox.innerHTML = "";
  result.status.forEach((entry, index) => {
    const row = document.createElement("div");
    row.className = "review__file";
    const xy = document.createElement("span");
    xy.className = "review__file-xy";
    xy.textContent = entry.xy;
    const path = document.createElement("span");
    path.className = "review__file-path";
    path.textContent = entry.path;
    row.append(xy, path);
    row.addEventListener("click", () => {
      const anchor = diffBox.querySelector(`[data-file="${index}"]`);
      anchor?.scrollIntoView({ block: "start" });
    });
    filesBox.appendChild(row);
  });
  if (!result.diff) {
    const empty = document.createElement("div");
    empty.className = "panel-empty";
    empty.textContent = "Непроиндексированных правок нет (см. список выше — новые файлы).";
    diffBox.appendChild(empty);
    return;
  }
  // Дифф разбивается на секции по «diff --git», строки красятся по префиксу.
  const sections = result.diff.split("\n").reduce((acc, line) => {
    if (line.startsWith("diff --git ")) acc.push([]);
    acc[acc.length - 1].push(line);
    return acc;
  }, [[]]).filter((lines) => lines.length);
  let fileIndex = -1;
  for (const lines of sections) {
    const heading = lines[0].match(/^diff --git a\/(.+) b\/(.+)$/);
    fileIndex += 1;
    const title = document.createElement("h3");
    title.dataset.file = String(fileIndex);
    title.textContent = heading ? heading[2] : lines[0];
    diffBox.appendChild(title);
    const pre = document.createElement("pre");
    for (const line of lines.slice(1)) {
      const span = document.createElement("span");
      span.textContent = line + "\n";
      if (line.startsWith("+") && !line.startsWith("+++")) span.className = "diff-add";
      else if (line.startsWith("-") && !line.startsWith("---")) span.className = "diff-del";
      else if (line.startsWith("index ") || line.startsWith("@@")) span.className = "diff-meta";
      pre.appendChild(span);
    }
    diffBox.appendChild(pre);
  }
}

$("review-refresh").addEventListener("click", () => loadReview());

// Восстановить видимость панели с прошлой сессии. Стоит в самом конце:
// setPanel → filesNavigate трогает let-переменные выше, и вызов из середины
// модуля падал бы в TDZ, обрывая исполнение всего скрипта.
// Содержимое догрузит ping (setPanelWorkdir → filesNavigate).
setPanel(localStorage.getItem("reeve.panelVisible") === "1");

// Прошлая сессия могла оставить документ проскролленным — сбрасываем.
document.documentElement.scrollTop = 0;
document.documentElement.scrollLeft = 0;

// Клик по нативному уведомлению ведёт в сессию (уведомления переживают
// перерисовки UI — живой session id, не runtime-хэндл).
if (window.reeve.onFocusSession) {
  window.reeve.onFocusSession((sessionId) => {
    openSession(sessionId);
  });
}

applyI18n();
