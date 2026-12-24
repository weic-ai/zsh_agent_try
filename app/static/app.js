const NODES = ["planner", "executor", "critic", "reporter"];

let currentAgentMode = localStorage.getItem("lumina-workspace-mode") === "research" ? "research" : "chat";
let currentReportStyle = localStorage.getItem("lumina-report-style") || localStorage.getItem("deepsight-report-style") || "concise";
let webSearchEnabled = localStorage.getItem("lumina-web-search") === "1";
let chatHistory = []; // [{ id, role: "user"|"assistant", content: "...", quoteExcerpt?: "..." }]
let currentSessionId = null;
let allowKeyUpdate = true;
const activeStreams = new Map(); // sessionId -> { sessionId, abortCtrl, reqCtx, ui, lastMetaHtml, lastBubbleHtml, deleted }
let activeFollowUp = null; // { msgId, excerpt, fullText }
let currentSessionUpdatedAt = 0;
let cloudSyncReady = false;

function makeSessionId() {
  return `s-${Date.now()}-${Math.random().toString(36).slice(2, 7)}`;
}

function isCurrentSessionStreaming() {
  return Boolean(currentSessionId && activeStreams.has(currentSessionId));
}

function hasAnyActiveStream() {
  return activeStreams.size > 0;
}

function makeMsgId() {
  return `m-${Date.now()}-${Math.random().toString(36).slice(2, 7)}`;
}

function normalizeChatMessage(m) {
  return {
    id: m && m.id ? String(m.id) : makeMsgId(),
    role: m && m.role === "user" ? "user" : "assistant",
    content: String((m && m.content) || ""),
    ...(m && m.quoteExcerpt ? { quoteExcerpt: String(m.quoteExcerpt) } : {}),
  };
}

async function apiFetch(url, options = {}) {
  const res = await fetch(url, { credentials: "same-origin", ...options });
  if (res.status === 401) {
    showAuthGate("请输入访问令牌后继续使用。");
    throw new Error("需要访问令牌");
  }
  if (res.status === 403 && !String(url).includes("/api/config/apikey")) {
    const data = await res.clone().json().catch(() => null);
    const detail = data && data.detail ? String(data.detail) : "";
    if (detail.includes("ACCESS_TOKEN")) {
      showAuthGate(detail);
      throw new Error(detail);
    }
  }
  return res;
}

const elEngineBadge = document.getElementById("engineBadge");
const elQueryInput = document.getElementById("queryInput");
const elResearchFolderSelect = document.getElementById("researchFolderSelect");
const elBtnRun = document.getElementById("btnRun");
const elGraphCard = document.getElementById("graphCard");
const elGraphStatusText = document.getElementById("graphStatusText");
const elSubQueryBox = document.getElementById("subQueryBox");
const elChatStream = document.getElementById("chatStream");
const elHeroTitle = document.getElementById("heroTitle");
const elMemoryTag = document.getElementById("memoryTag");
const elWorkspace = document.getElementById("workspace");
const elEvidencePanel = document.getElementById("evidencePanel");
const elImageEvidenceCard = document.getElementById("imageEvidenceCard");
const elTextEvidenceCard = document.getElementById("textEvidenceCard");
const elTextEvidenceList = document.getElementById("textEvidenceList");
const elImageEvidenceList = document.getElementById("imageEvidenceList");
const elDocCountBadge = document.getElementById("docCountBadge");
const elImgCountBadge = document.getElementById("imgCountBadge");
const elComposerModelText = document.getElementById("composerModelText");
const elBtnComposerModel = document.getElementById("btnComposerModel");
const elBtnComposerKb = document.getElementById("btnComposerKb");
const elBtnWebSearch = document.getElementById("btnWebSearch");
const elAppShell = document.getElementById("appShell");
const elSessionOverlay = document.getElementById("sessionOverlay");
const elSidebarFolderList = document.getElementById("sidebarFolderList");
const elSessionCountMeta = document.getElementById("sessionCountMeta");
const elSessionSearchWrap = document.getElementById("sessionSearchWrap");
const elSessionSearchInput = document.getElementById("sessionSearchInput");
let sessionSearchQuery = "";
let allKbItems = [];
let allKbFolders = [];
let activeFolderFilter = "";
let selectedDocIds = new Set();
let editingDocId = null;

function syncFolderSelectors(folders) {
  allKbFolders = Array.isArray(folders) ? [...folders] : [];

  const datalist = document.getElementById("folderDatalist");
  if (datalist) {
    const opts = new Set(["未分类", ...allKbFolders]);
    datalist.innerHTML = [...opts].map((f) => `<option value="${escapeHtml(f)}"></option>`).join("");
  }

  if (elResearchFolderSelect) {
    const prev = elResearchFolderSelect.value;
    elResearchFolderSelect.innerHTML =
      `<option value="">全部资料</option>` +
      allKbFolders.map((f) => `<option value="${escapeHtml(f)}">📁 ${escapeHtml(f)}</option>`).join("");
    if (prev && allKbFolders.includes(prev)) elResearchFolderSelect.value = prev;
  }

  if (elSidebarFolderList) {
    if (!allKbFolders.length) {
      elSidebarFolderList.innerHTML = "";
    } else {
      elSidebarFolderList.innerHTML = allKbFolders
        .map(
          (f) => `
          <div class="sidebar-folder-row">
            <button class="sidebar-folder-btn" type="button" data-sidebar-folder="${escapeHtml(f)}" title="打开文件夹「${escapeHtml(f)}」">
              <svg width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.9" stroke-linecap="round" stroke-linejoin="round">
                <path d="M4 20h16a2 2 0 0 0 2-2V8a2 2 0 0 0-2-2h-7.93a2 2 0 0 1-1.66-.9l-.82-1.2A2 2 0 0 0 7.93 3H4a2 2 0 0 0-2 2v13c0 1.1.9 2 2 2Z" />
              </svg>
              <span class="sidebar-folder-name">${escapeHtml(f)}</span>
            </button>
            ${f !== "未分类" ? `<button class="sidebar-folder-rename" type="button" data-rename-folder="${escapeHtml(f)}" title="重命名文件夹「${escapeHtml(f)}」" aria-label="重命名文件夹">✎</button>` : ""}
          </div>`
        )
        .join("");
    }
  }
}

function isPhoneViewport() {
  return window.innerWidth <= 720;
}

function setWorkspaceMode(mode, persist = true) {
  const phone = isPhoneViewport();
  const next = phone ? "chat" : (mode === "research" ? "research" : "chat");
  currentAgentMode = next;
  if (persist && !phone) localStorage.setItem("lumina-workspace-mode", next);
  if (elWorkspace) {
    elWorkspace.classList.toggle("mode-chat", next === "chat");
    elWorkspace.classList.toggle("mode-research", next === "research");
  }
  if (elHeroTitle) {
    elHeroTitle.textContent = next === "research" ? "想从知识库检索什么资料？" : "需要我为你做些什么？";
  }
  if (elQueryInput) {
    elQueryInput.placeholder =
      next === "research"
        ? "输入检索问题，或拖拽文档 / 图片入库…"
        : "输入问题，或拖拽文件 / 图片…";
  }
  document.querySelectorAll("#agentModePills .mode-switch-btn").forEach((btn) => {
    const active = btn.getAttribute("data-mode") === next;
    btn.classList.toggle("active", active);
    btn.setAttribute("aria-selected", active ? "true" : "false");
    btn.setAttribute("aria-pressed", active ? "true" : "false");
  });
}

window.addEventListener("resize", () => {
  if (isPhoneViewport() && currentAgentMode !== "chat") {
    setWorkspaceMode("chat", false);
  } else if (!isPhoneViewport()) {
    const saved = localStorage.getItem("lumina-workspace-mode") === "research" ? "research" : "chat";
    if (saved !== currentAgentMode) setWorkspaceMode(saved, false);
  }
});

function syncEmptyState() {
  if (!elWorkspace || !elChatStream) return;
  const hasMsgs = elChatStream.querySelectorAll(".msg-row").length > 0;
  elWorkspace.classList.toggle("is-empty", !hasMsgs);
  elWorkspace.classList.toggle("has-messages", hasMsgs);
}

function autoResizeTextarea() {
  if (!elQueryInput) return;
  elQueryInput.style.height = "auto";
  elQueryInput.style.height = `${Math.min(168, Math.max(30, elQueryInput.scrollHeight))}px`;
}

// ---------------- 历史会话管理（SQLite 云端同步 + localStorage 本地镜像缓存） ----------------
const SESSION_LIST_KEY = "lumina-sessions";
const ACTIVE_SESSION_KEY = "lumina-active-session";
const CLOUD_MIGRATED_KEY = "lumina-sqlite-migrated-v1";
const MAX_SESSIONS = 60;

function readLocalSessions() {
  try {
    const raw = JSON.parse(localStorage.getItem(SESSION_LIST_KEY) || localStorage.getItem("deepsight-sessions") || "[]");
    if (!Array.isArray(raw)) return [];
    return raw.filter((s) => s && s.id && Array.isArray(s.messages));
  } catch (err) {
    return [];
  }
}

let sessionsCache = readLocalSessions();

function readSessions() {
  return sessionsCache;
}

function writeSessions(sessions) {
  sessionsCache = Array.isArray(sessions) ? sessions.slice(0, MAX_SESSIONS) : [];
  try {
    localStorage.setItem(SESSION_LIST_KEY, JSON.stringify(sessionsCache));
  } catch (_) {}
}

async function saveSessionToCloud(record) {
  if (!record || !record.id) return;
  try {
    await apiFetch(`/api/sessions/${encodeURIComponent(record.id)}`, {
      method: "PUT",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        title: record.title || "新会话",
        updatedAt: record.updatedAt || Date.now(),
        messages: record.messages || [],
      }),
    });
  } catch (_) {
    // 离线或瞬时断网时已保存在 localStorage 缓存中
  }
}

async function deleteSessionFromCloud(sessionId) {
  if (!sessionId) return;
  try {
    await apiFetch(`/api/sessions/${encodeURIComponent(sessionId)}`, {
      method: "DELETE",
    });
  } catch (_) {}
}

async function syncCloudSessions({ reloadActive = false } = {}) {
  try {
    let remoteSessions = [];
    if (localStorage.getItem(CLOUD_MIGRATED_KEY) !== "1") {
      const legacy = readLocalSessions();
      const res = await apiFetch("/api/sessions/sync", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ sessions: legacy }),
      });
      if (!res.ok) return;
      const data = await res.json();
      remoteSessions = Array.isArray(data.sessions) ? data.sessions : [];
      localStorage.setItem(CLOUD_MIGRATED_KEY, "1");
    } else {
      const res = await apiFetch("/api/sessions");
      if (!res.ok) return;
      const data = await res.json();
      remoteSessions = Array.isArray(data.sessions) ? data.sessions : [];
    }

    if (hasAnyActiveStream()) return;

    writeSessions(remoteSessions);
    renderSessionList();

    if (currentSessionId) {
      const remoteActive = sessionsCache.find((s) => s.id === currentSessionId);
      if (!remoteActive) {
        // 该会话已在手机或另一标签页被删除
        clearFollowUp();
        currentSessionId = null;
        currentSessionUpdatedAt = 0;
        chatHistory = [];
        localStorage.removeItem(ACTIVE_SESSION_KEY);
        updateMemoryCounter();
        resetDagUI();
        resetEvidencePanel();
        showWelcome();
        renderSessionList();
      } else if (
        reloadActive &&
        (Number(remoteActive.updatedAt || 0) > currentSessionUpdatedAt ||
          (remoteActive.messages || []).length !== chatHistory.length)
      ) {
        loadSession(currentSessionId, { closeDrawer: false });
      }
    } else if (!chatHistory.length) {
      const activeId = localStorage.getItem(ACTIVE_SESSION_KEY);
      if (activeId && sessionsCache.some((s) => s.id === activeId)) {
        loadSession(activeId, { closeDrawer: false });
      }
    }
  } catch (_) {}
}

function formatSessionTime(ts) {
  if (!ts) return "";
  const d = new Date(ts);
  const now = new Date();
  const pad = (n) => String(n).padStart(2, "0");
  const hm = `${pad(d.getHours())}:${pad(d.getMinutes())}`;
  if (d.toDateString() === now.toDateString()) return hm;
  return `${pad(d.getMonth() + 1)}-${pad(d.getDate())} ${hm}`;
}

function persistCurrentSession() {
  const sessions = [...readSessions()];
  if (!chatHistory.length) {
    if (currentSessionId) {
      const orphanId = currentSessionId;
      const next = sessions.filter((s) => s.id !== orphanId);
      writeSessions(next);
      currentSessionId = null;
      currentSessionUpdatedAt = 0;
      localStorage.removeItem(ACTIVE_SESSION_KEY);
      renderSessionList();
      deleteSessionFromCloud(orphanId);
    }
    return;
  }
  const firstUser = chatHistory.find((m) => m.role === "user");
  const title = (firstUser ? firstUser.content : "新会话").replace(/\s+/g, " ").trim().slice(0, 22) || "新会话";
  if (!currentSessionId) {
    currentSessionId = makeSessionId();
  }
  const now = Date.now();
  currentSessionUpdatedAt = now;
  const record = {
    id: currentSessionId,
    title,
    updatedAt: now,
    messages: chatHistory.map((m) => ({
      id: m.id || makeMsgId(),
      role: m.role,
      content: m.content,
      ...(m.quoteExcerpt ? { quoteExcerpt: m.quoteExcerpt } : {}),
    })),
  };
  const idx = sessions.findIndex((s) => s.id === currentSessionId);
  if (idx >= 0) sessions[idx] = record;
  else sessions.unshift(record);
  sessions.sort((a, b) => (b.updatedAt || 0) - (a.updatedAt || 0));
  writeSessions(sessions.slice(0, MAX_SESSIONS));
  localStorage.setItem(ACTIVE_SESSION_KEY, currentSessionId);
  renderSessionList();
  saveSessionToCloud(record);
}

function renderSessionList() {
  const list = document.getElementById("sessionList");
  if (!list) return;
  const allSessions = readSessions().sort((a, b) => (b.updatedAt || 0) - (a.updatedAt || 0));
  if (elSessionCountMeta) elSessionCountMeta.textContent = String(allSessions.length);
  const kw = sessionSearchQuery.trim().toLowerCase();
  const sessions = kw
    ? allSessions.filter((s) => (s.title || "").toLowerCase().includes(kw))
    : allSessions;

  if (!sessions.length) {
    list.innerHTML = `<div class="session-empty">${kw ? "未找到匹配对话" : "暂无历史对话"}</div>`;
    return;
  }
  list.innerHTML = sessions.map((s) => {
    const turns = Math.floor((s.messages || []).length / 2);
    const active = s.id === currentSessionId ? " active" : "";
    const streaming = activeStreams.has(s.id);
    const metaTitle = `${s.title || "未命名会话"} (${formatSessionTime(s.updatedAt)} · ${turns} 轮${streaming ? " · 正在生成" : ""})`;
    return `
      <div class="session-item${active}${streaming ? " is-streaming" : ""}" data-session-id="${escapeHtml(s.id)}" role="button" tabindex="0" title="${escapeHtml(metaTitle)}">
        <div class="session-item-main">
          ${streaming ? `<span class="session-streaming-dot" title="正在后台生成回复"></span>` : ""}
          <div class="session-title">${escapeHtml(s.title || "未命名会话")}</div>
        </div>
        <button class="session-del" type="button" data-delete-session="${escapeHtml(s.id)}" title="删除对话" aria-label="删除对话">🗑</button>
      </div>`;
  }).join("");
}

function stripMarkdownForExcerpt(md, maxLen = 58) {
  const plain = String(md || "")
    .replace(/```[\s\S]*?```/g, " [代码] ")
    .replace(/!\[[^\]]*\]\([^)]*\)/g, " [图片] ")
    .replace(/\[([^\]]+)\]\(https?:\/\/[^)\s]+\)/g, "$1")
    .replace(/\[((?:DOC|IMG|USR|WEB)-[A-Za-z0-9_#-]+)\]/g, "")
    .replace(/[#>*_`~|]/g, " ")
    .replace(/\s+/g, " ")
    .trim();
  if (plain.length <= maxLen) return plain || "该条回复";
  return `${plain.slice(0, maxLen)}…`;
}

async function copyTextToClipboard(text) {
  const val = String(text || "");
  if (navigator.clipboard && window.isSecureContext) {
    try {
      await navigator.clipboard.writeText(val);
      return true;
    } catch (_) {}
  }
  const ta = document.createElement("textarea");
  ta.value = val;
  ta.setAttribute("readonly", "");
  ta.style.position = "fixed";
  ta.style.opacity = "0";
  document.body.appendChild(ta);
  ta.select();
  let ok = false;
  try {
    ok = document.execCommand("copy");
  } catch (_) {
    ok = false;
  }
  document.body.removeChild(ta);
  return ok;
}

const FOLLOWUP_QUICK_PROMPTS = [
  "展开详细说明",
  "举个具体例子",
  "提炼核心要点",
  "还有哪些注意事项",
];

function syncFollowUpButtonStates() {
  if (!elChatStream) return;
  const activeId = activeFollowUp ? activeFollowUp.msgId : "";
  elChatStream.querySelectorAll('.msg-action-btn[data-msg-action="followup"]').forEach((btn) => {
    const row = btn.closest(".msg-row.assistant");
    btn.classList.toggle("is-active", Boolean(activeId && row && row.dataset.msgId === activeId));
  });
}

function renderFollowUpBar() {
  if (!elFollowUpBar) return;
  if (!activeFollowUp) {
    elFollowUpBar.classList.add("hidden");
    elFollowUpBar.innerHTML = "";
    syncFollowUpButtonStates();
    return;
  }
  elFollowUpBar.classList.remove("hidden");
  elFollowUpBar.innerHTML = `
    <div class="followup-top">
      <div class="followup-ref">
        <span class="followup-badge">↳ 追问回复</span>
        <span class="followup-excerpt" title="${escapeHtml(activeFollowUp.excerpt)}">「${escapeHtml(activeFollowUp.excerpt)}」</span>
      </div>
      <button class="followup-close" type="button" data-followup-clear="1" title="取消追问" aria-label="取消追问">✕</button>
    </div>
    <div class="followup-chips">
      ${FOLLOWUP_QUICK_PROMPTS.map(
        (p) => `<button class="followup-chip" type="button" data-followup-quick="${escapeHtml(p)}">${escapeHtml(p)}</button>`
      ).join("")}
    </div>
  `;
  syncFollowUpButtonStates();
}

function setFollowUp(msgId, fullText) {
  const excerpt = stripMarkdownForExcerpt(fullText);
  activeFollowUp = {
    msgId: msgId || "",
    excerpt,
    fullText: String(fullText || ""),
  };
  renderFollowUpBar();
  if (elQueryInput) {
    elQueryInput.focus();
  }
}

function clearFollowUp() {
  if (!activeFollowUp) return;
  activeFollowUp = null;
  renderFollowUpBar();
}

function buildAssistantActionsHtml({ isError = false } = {}) {
  const iconCopy = `<svg width="13" height="13" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><rect x="9" y="9" width="13" height="13" rx="2"/><path d="M5 15H4a2 2 0 0 1-2-2V4a2 2 0 0 1 2-2h9a2 2 0 0 1 2 2v1"/></svg>`;
  const iconFollowUp = `<svg width="13" height="13" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><polyline points="9 14 4 9 9 4"/><path d="M20 20v-7a4 4 0 0 0-4-4H4"/></svg>`;
  const iconRegen = `<svg width="13" height="13" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M21 12a9 9 0 0 0-9-9 9.75 9.75 0 0 0-6.74 2.74L3 8"/><path d="M3 3v5h5"/><path d="M3 12a9 9 0 0 0 9 9 9.75 9.75 0 0 0 6.74-2.74L21 16"/><path d="M16 16h5v5"/></svg>`;
  const iconDelete = `<svg width="13" height="13" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M3 6h18"/><path d="M19 6v14a2 2 0 0 1-2 2H7a2 2 0 0 1-2-2V6"/><path d="M8 6V4a2 2 0 0 1 2-2h4a2 2 0 0 1 2 2v2"/></svg>`;

  if (isError) {
    return `
      <button class="msg-action-btn" type="button" data-msg-action="regenerate" title="重新发送该问题">${iconRegen}<span>重试</span></button>
      <button class="msg-action-btn is-danger" type="button" data-msg-action="delete" title="删除这条报错消息">${iconDelete}<span>删除</span></button>
    `;
  }
  return `
    <button class="msg-action-btn" type="button" data-msg-action="copy" title="复制回复内容">${iconCopy}<span>复制</span></button>
    <button class="msg-action-btn" type="button" data-msg-action="followup" title="针对这条回复继续追问">${iconFollowUp}<span>追问</span></button>
    <button class="msg-action-btn" type="button" data-msg-action="regenerate" title="重新生成该回复">${iconRegen}<span>重新生成</span></button>
    <button class="msg-action-btn is-danger" type="button" data-msg-action="delete" title="删除这条回复">${iconDelete}<span>删除</span></button>
  `;
}

function attachAssistantActions(row, { msgId = "", content = "", retryQuery = "", isError = false } = {}) {
  if (!row) return;
  row.dataset.msgId = msgId || "";
  row.dataset.rawContent = content || "";
  if (retryQuery) row.dataset.retryQuery = retryQuery;
  row.dataset.isError = isError ? "1" : "0";

  let actionsEl = row.querySelector(".msg-actions");
  if (!actionsEl) {
    actionsEl = document.createElement("div");
    actionsEl.className = "msg-actions";
    row.appendChild(actionsEl);
  }
  actionsEl.innerHTML = buildAssistantActionsHtml({ isError });
  syncFollowUpButtonStates();
}

function appendAssistantBubble(text, msgId = "") {
  const row = document.createElement("div");
  row.className = "msg-row assistant";
  row.innerHTML = `
    <div class="msg-meta">Lumina Agent</div>
    <div class="msg-bubble md-content">${renderMarkdown(text)}</div>
  `;
  attachAssistantActions(row, { msgId, content: text });
  elChatStream.appendChild(row);
  syncEmptyState();
  return row;
}

function showWelcome() {
  elChatStream.innerHTML = "";
  syncEmptyState();
}

function resetEvidencePanel() {
  elDocCountBadge.textContent = "0";
  elImgCountBadge.textContent = "0";
  if (elImageEvidenceCard) elImageEvidenceCard.classList.remove("hidden");
  if (elTextEvidenceCard) elTextEvidenceCard.classList.remove("hidden");
  elTextEvidenceList.innerHTML = `<div class="empty-small">暂无检索证据</div>`;
  elImageEvidenceList.innerHTML = `<div class="empty-small">暂无图像证据</div>`;
}

function loadSession(id, { closeDrawer = true } = {}) {
  const session = readSessions().find((s) => s.id === id);
  if (!session) return;
  clearFollowUp();
  currentSessionId = id;
  currentSessionUpdatedAt = Number(session.updatedAt || 0);
  chatHistory = session.messages.map((m) => normalizeChatMessage(m));
  elChatStream.innerHTML = "";
  for (const msg of chatHistory) {
    if (msg.role === "user") appendUserBubble(msg.content, [], [], msg.quoteExcerpt || "", msg.id);
    else appendAssistantBubble(msg.content, msg.id);
  }
  const live = activeStreams.get(id);
  if (live) {
    const attachedUI = createAssistantPlaceholder();
    if (live.lastMetaHtml) attachedUI.meta.innerHTML = live.lastMetaHtml;
    if (live.reqCtx.streamedText) {
      attachedUI.bubble.innerHTML = injectStreamCursor(renderMarkdown(live.reqCtx.streamedText));
    } else if (live.lastBubbleHtml) {
      attachedUI.bubble.innerHTML = live.lastBubbleHtml;
    }
    live.ui = attachedUI;
    setRunButtonStreaming(true);
  } else {
    setRunButtonStreaming(false);
  }
  if (!chatHistory.length && !live) showWelcome();
  updateMemoryCounter();
  resetDagUI();
  resetEvidencePanel();
  localStorage.setItem(ACTIVE_SESSION_KEY, id);
  renderSessionList();
  if (closeDrawer) closeSessionDrawer();
}

function startNewSession() {
  if (chatHistory.length && currentSessionId) {
    persistCurrentSession();
  }
  clearFollowUp();
  currentSessionId = null;
  currentSessionUpdatedAt = 0;
  chatHistory = [];
  localStorage.removeItem(ACTIVE_SESSION_KEY);
  setRunButtonStreaming(false);
  updateMemoryCounter();
  resetDagUI();
  resetEvidencePanel();
  showWelcome();
  renderSessionList();
  closeSessionDrawer();
}

function deleteSession(id) {
  if (!confirm("删除该历史会话？云端与所有同步设备上的该条会话将一并移除。")) return;
  const live = activeStreams.get(id);
  if (live) {
    live.deleted = true;
    live.abortCtrl.abort();
    activeStreams.delete(id);
  }
  const sessions = readSessions().filter((s) => s.id !== id);
  writeSessions(sessions);
  deleteSessionFromCloud(id);
  if (currentSessionId === id) {
    clearFollowUp();
    currentSessionId = null;
    currentSessionUpdatedAt = 0;
    chatHistory = [];
    localStorage.removeItem(ACTIVE_SESSION_KEY);
    setRunButtonStreaming(false);
    updateMemoryCounter();
    resetDagUI();
    resetEvidencePanel();
    showWelcome();
  }
  renderSessionList();
}

function isMobileViewport() {
  return window.innerWidth <= 960;
}

function openSessionDrawer() {
  renderSessionList();
  if (!elAppShell) return;
  if (isMobileViewport()) {
    elAppShell.classList.add("mobile-sidebar-open");
    if (elSessionOverlay) elSessionOverlay.classList.remove("hidden");
  } else {
    elAppShell.classList.remove("sidebar-collapsed");
    localStorage.setItem("lumina-sidebar-collapsed", "0");
  }
}

function closeSessionDrawer() {
  if (!elAppShell) return;
  if (isMobileViewport()) {
    elAppShell.classList.remove("mobile-sidebar-open");
    if (elSessionOverlay) elSessionOverlay.classList.add("hidden");
  }
}

function collapseSidebar() {
  if (!elAppShell) return;
  if (isMobileViewport()) {
    closeSessionDrawer();
  } else {
    elAppShell.classList.add("sidebar-collapsed");
    localStorage.setItem("lumina-sidebar-collapsed", "1");
  }
}

function escapeHtml(str) {
  return String(str || "")
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;");
}

function formatInline(text) {
  let s = escapeHtml(text);
  const codeSlots = [];
  s = s.replace(/`([^`]+)`/g, (_, code) => {
    const token = `\u0000CODE${codeSlots.length}\u0000`;
    codeSlots.push(`<code>${code}</code>`);
    return token;
  });
  // 支持报告内直接渲染 ![标题](/uploads/xxx.png) 图片陈列
  s = s.replace(/!\[([^\]]*)\]\(((?:\/uploads\/|\/assets\/)[A-Za-z0-9_./-]+)\)/g, (_, alt, url) => {
    return `<img class="inline-report-img" src="${url}" alt="${alt}" />`;
  });
  // 安全渲染外部网页链接 [标题](https://...)（严格仅允许 http/https 协议）
  s = s.replace(/\[([^\]]+)\]\((https?:\/\/[^\s)<]+)\)/g, (_, label, href) => {
    return `<a class="md-link" href="${href}" target="_blank" rel="noopener noreferrer">${label}</a>`;
  });
  s = s.replace(/\*\*([^*]+)\*\*/g, "<strong>$1</strong>");
  s = s.replace(/~~([^~]+)~~/g, "<del>$1</del>");
  s = s.replace(/\[((?:DOC|IMG|USR|WEB)-[A-Za-z0-9_#-]+)\]/g, (_, cid) => {
    return `<span class="cite-pill" data-cid="${cid}" title="点击查看关联证据">[${cid}]</span>`;
  });
  return s.replace(/\u0000CODE(\d+)\u0000/g, (_, idx) => codeSlots[Number(idx)] || "");
}

function renderMarkdown(md) {
  const lines = String(md || "").split(/\r?\n/);
  const html = [];
  let inUl = false;
  let inOl = false;
  let inCode = false;
  let codeBuf = [];
  let tableRows = [];

  const flushTable = () => {
    if (!tableRows.length) return;
    const rows = tableRows.filter((r) => !/^\|?[\s:-]+\|[\s|:-]*$/.test(r));
    if (rows.length) {
      let t = '<div class="table-wrap"><table>';
      rows.forEach((row, idx) => {
        const cells = row.replace(/^\|/, "").replace(/\|$/, "").split("|").map((c) => c.trim());
        const tag = idx === 0 ? "th" : "td";
        t += idx === 0 ? "<thead><tr>" : (idx === 1 ? "<tbody><tr>" : "<tr>");
        cells.forEach((c) => { t += `<${tag}>${formatInline(c)}</${tag}>`; });
        t += idx === 0 ? "</tr></thead>" : "</tr>";
      });
      if (rows.length > 1) t += "</tbody>";
      t += "</table></div>";
      html.push(t);
    }
    tableRows = [];
  };

  const closeBlocks = () => {
    if (inUl) { html.push("</ul>"); inUl = false; }
    if (inOl) { html.push("</ol>"); inOl = false; }
    flushTable();
  };

  for (const raw of lines) {
    if (raw.trim().startsWith("```")) {
      if (!inCode) {
        closeBlocks();
        inCode = true;
        codeBuf = [];
      } else {
        html.push(`<pre class="code-block"><code>${escapeHtml(codeBuf.join("\n"))}</code></pre>`);
        inCode = false;
        codeBuf = [];
      }
      continue;
    }
    if (inCode) {
      codeBuf.push(raw);
      continue;
    }

    const line = raw.trim();
    if (!line) {
      closeBlocks();
      continue;
    }
    if (line.startsWith("|") && line.endsWith("|")) {
      if (inUl) { html.push("</ul>"); inUl = false; }
      if (inOl) { html.push("</ol>"); inOl = false; }
      tableRows.push(line);
      continue;
    }
    flushTable();

    if (/^---+$/.test(line)) {
      closeBlocks();
      html.push("<hr/>");
    } else if (line.startsWith("# ")) {
      closeBlocks();
      html.push(`<h3>${formatInline(line.slice(2))}</h3>`);
    } else if (line.startsWith("## ")) {
      closeBlocks();
      html.push(`<h3>${formatInline(line.slice(3))}</h3>`);
    } else if (line.startsWith("### ")) {
      closeBlocks();
      html.push(`<h4>${formatInline(line.slice(4))}</h4>`);
    } else if (line.startsWith("#### ")) {
      closeBlocks();
      html.push(`<h4>${formatInline(line.slice(5))}</h4>`);
    } else if (line.startsWith("> ")) {
      closeBlocks();
      html.push(`<blockquote>${formatInline(line.slice(2))}</blockquote>`);
    } else if (/^[-*]\s+/.test(line)) {
      if (inOl) { html.push("</ol>"); inOl = false; }
      if (!inUl) { html.push("<ul>"); inUl = true; }
      html.push(`<li>${formatInline(line.replace(/^[-*]\s+/, ""))}</li>`);
    } else if (/^\d+\.\s+/.test(line)) {
      if (inUl) { html.push("</ul>"); inUl = false; }
      if (!inOl) { html.push("<ol>"); inOl = true; }
      html.push(`<li>${formatInline(line.replace(/^\d+\.\s+/, ""))}</li>`);
    } else {
      closeBlocks();
      html.push(`<p>${formatInline(line)}</p>`);
    }
  }
  if (inCode && codeBuf.length) {
    html.push(`<pre class="code-block"><code>${escapeHtml(codeBuf.join("\n"))}</code></pre>`);
  }
  closeBlocks();
  return html.join("\n");
}

function updateMemoryCounter() {
  const turns = chatHistory.filter((m) => m.role === "assistant").length;
  if (elMemoryTag) {
    elMemoryTag.textContent = `记忆 ${turns} 轮`;
    elMemoryTag.classList.toggle("hidden", turns === 0);
  }
}

async function refreshStatus() {
  try {
    const res = await apiFetch("/api/status");
    const data = await res.json();
    hideAuthGate();
    if (data.is_live_llm) {
      elEngineBadge.textContent = `真实模型 · ${data.model}`;
      elEngineBadge.classList.add("live");
      if (elComposerModelText) elComposerModelText.textContent = data.model || "Lumina";
    } else {
      elEngineBadge.textContent = "离线 Mock";
      elEngineBadge.classList.remove("live");
      if (elComposerModelText) elComposerModelText.textContent = "离线 Mock";
    }
    syncFolderSelectors(data.folders || []);
    allowKeyUpdate = data.allow_key_update !== false;
    const keyBtn = document.getElementById("btnOpenKey");
    if (keyBtn) keyBtn.classList.toggle("hidden", !allowKeyUpdate);
    const lockBtn = document.getElementById("btnLock");
    if (lockBtn) lockBtn.classList.toggle("hidden", !data.auth_required);
    if (!cloudSyncReady) {
      cloudSyncReady = true;
      await syncCloudSessions({ reloadActive: true });
    }
  } catch (err) {
    elEngineBadge.textContent = err.message === "需要访问令牌" ? "需要登录" : "服务未连接";
  }
}

function resetDagUI() {
  for (const n of NODES) {
    const card = document.getElementById(`node-${n}`);
    card.classList.remove("running", "done");
    document.getElementById(`time-${n}`).textContent = "--";
  }
  elGraphStatusText.textContent = "检索状态机就绪";
  elSubQueryBox.classList.add("hidden");
  elSubQueryBox.innerHTML = "";
}

function renderEvidences(textEvs, imgEvs) {
  const total = textEvs.length + imgEvs.length;
  elDocCountBadge.textContent = textEvs.length;
  elImgCountBadge.textContent = imgEvs.length;

  if (elImageEvidenceCard) elImageEvidenceCard.classList.toggle("hidden", total > 0 && imgEvs.length === 0);
  if (elTextEvidenceCard) elTextEvidenceCard.classList.toggle("hidden", total > 0 && textEvs.length === 0);

  if (!imgEvs.length) {
    elImageEvidenceList.innerHTML = `<div class="empty-small">未召回关联图像资产</div>`;
  } else {
    elImageEvidenceList.innerHTML = imgEvs.map((im) => `
      <div class="ev-card" id="ev-${escapeHtml(im.img_id)}">
        <div class="ev-top">
          <span class="ev-id">[${escapeHtml(im.img_id)}] ${escapeHtml(im.title)}</span>
          <span class="r-pill r-rrf">RRF ${Number(im.score).toFixed(4)}</span>
        </div>
        <div class="ev-content">${escapeHtml(im.description)}</div>
        ${im.path ? `<img class="ev-img" src="${escapeHtml(im.path)}" alt="${escapeHtml(im.title)}" />` : ""}
      </div>
    `).join("");
  }

  if (!textEvs.length) {
    elTextEvidenceList.innerHTML = `<div class="empty-small">暂无召回文档片段</div>`;
  } else {
    elTextEvidenceList.innerHTML = textEvs.map((ev) => {
      const isWeb = ev.category === "web" || String(ev.chunk_id || "").startsWith("WEB-");
      const safeUrl = /^https?:\/\//i.test(String(ev.url || "")) ? String(ev.url) : "";
      const pillsHtml = isWeb
        ? `<span class="r-pill r-web">🌐 联网来源</span>`
        : `<span class="r-pill r-rrf">RRF ${Number(ev.score).toFixed(5)}</span>
           <span class="r-pill">BM25 #${ev.bm25_rank ?? "-"}</span>
           <span class="r-pill">Vec #${ev.vector_rank ?? "-"}</span>`;
      const webLinkHtml = safeUrl
        ? `<a class="ev-web-link" href="${escapeHtml(safeUrl)}" target="_blank" rel="noopener noreferrer">打开来源网页 ↗</a>`
        : "";
      return `
      <div class="ev-card" id="ev-${escapeHtml(ev.chunk_id)}"${safeUrl ? ` data-ev-url="${escapeHtml(safeUrl)}"` : ""}>
        <div class="ev-top">
          <span class="ev-id">[${escapeHtml(ev.chunk_id)}]</span>
          <div class="rank-pills">${pillsHtml}</div>
        </div>
        <div class="ev-content">${escapeHtml(ev.content)}</div>
        ${webLinkHtml}
      </div>
    `;
    }).join("");
  }
}

function appendUserBubble(text, images = [], docNames = [], quoteExcerpt = "", msgId = "") {
  const row = document.createElement("div");
  row.className = "msg-row user";
  if (msgId) row.dataset.msgId = msgId;
  const quoteHtml = quoteExcerpt
    ? `<div class="msg-quote-ref" title="${escapeHtml(quoteExcerpt)}"><span>↳ 追问</span><span class="msg-quote-ref-text">「${escapeHtml(quoteExcerpt)}」</span></div>`
    : "";
  const imgs = images.length
    ? `<div class="msg-images">${images.map((u) => `<img src="${escapeHtml(u)}" />`).join("")}</div>`
    : "";
  const docs = docNames.length
    ? `<div class="msg-doc-tags">${docNames.map((n) => `<span class="msg-doc-tag">📄 ${escapeHtml(n)}</span>`).join("")}</div>`
    : "";
  const bubble = text
    ? `<div class="msg-bubble">${escapeHtml(text)}</div>`
    : "";
  row.innerHTML = `
    <div class="msg-meta">你</div>
    ${quoteHtml}
    ${imgs}
    ${docs}
    ${bubble}
  `;
  elChatStream.appendChild(row);
  syncEmptyState();
  elChatStream.scrollTop = elChatStream.scrollHeight;
  return row;
}

// ---------------- 附件上传：点击 / 拖拽 / 粘贴 ----------------
let pendingAttachments = []; // [{file_id, kind, url, filename, ingested}]
const elAttachBar = document.getElementById("attachBar");
const elFollowUpBar = document.getElementById("followUpBar");
const elFileInput = document.getElementById("fileInput");
const elDropZone = document.getElementById("dropZone");

function renderAttachBar() {
  if (!pendingAttachments.length) {
    elAttachBar.classList.add("hidden");
    elAttachBar.innerHTML = "";
    return;
  }
  elAttachBar.classList.remove("hidden");
  elAttachBar.innerHTML = pendingAttachments.map((a, i) => {
    if (a.uploading) {
      return `
        <div class="attach-chip uploading">
          ${a.kind === "image" && a.url ? `<img src="${escapeHtml(a.url)}" />` : "📄"}
          <span>${escapeHtml(a.filename)} 上传中…</span>
        </div>`;
    }
    if (a.kind === "image") {
      return `
        <div class="attach-chip">
          ${a.url ? `<img src="${escapeHtml(a.url)}" />` : "🖼"}
          <span>${escapeHtml(a.filename)}</span>
          <label class="chip-opt" title="勾选后该图片也会通过视觉识别存入知识库供后续检索">
            <input type="checkbox" data-ingest-idx="${i}" ${a.ingested ? "checked" : ""} /> 存入知识库
          </label>
          <span class="x" data-remove-idx="${i}" title="取消并删除该图片">✕</span>
        </div>`;
    }
    return `
      <div class="attach-chip">
        <span>📄 ${escapeHtml(a.filename)} (已入库 ${a.added_chunks || 0} 块)</span>
        <button type="button" class="chip-keep-btn" data-keep-idx="${i}" title="保留在知识库中，不发送对话消息">仅入库</button>
        <span class="x" data-remove-idx="${i}" title="撤销上传并从知识库中删除">✕</span>
      </div>`;
  }).join("");
}

async function uploadFiles(fileList) {
  for (const f of fileList) {
    const isImage = f.type.startsWith("image/");
    const item = {
      filename: f.name || "pasted.png",
      kind: isImage ? "image" : "document",
      uploading: true,
      ingested: !isImage,
      url: isImage ? URL.createObjectURL(f) : "",
    };
    pendingAttachments.push(item);
    renderAttachBar();
    const fd = new FormData();
    fd.append("file", f, item.filename);
    fd.append("ingest", isImage ? "false" : "true");
    try {
      const res = await apiFetch("/api/upload", { method: "POST", body: fd });
      const data = await res.json();
      if (!res.ok) throw new Error(data.detail || "上传失败");
      Object.assign(item, data, { uploading: false });
      if (data.kind === "document") refreshStatus();
    } catch (err) {
      pendingAttachments = pendingAttachments.filter((a) => a !== item);
      alert(`${item.filename}: ${err.message}`);
    }
    renderAttachBar();
  }
}

document.getElementById("btnAttach").addEventListener("click", () => elFileInput.click());
elFileInput.addEventListener("change", () => {
  uploadFiles([...elFileInput.files]);
  elFileInput.value = "";
});

elAttachBar.addEventListener("click", async (e) => {
  const keepIdx = e.target.getAttribute("data-keep-idx");
  if (keepIdx !== null) {
    pendingAttachments.splice(Number(keepIdx), 1);
    renderAttachBar();
    return;
  }
  const remIdx = e.target.getAttribute("data-remove-idx");
  if (remIdx !== null) {
    const [removed] = pendingAttachments.splice(Number(remIdx), 1);
    renderAttachBar();
    if (removed && removed.file_id) {
      try {
        await apiFetch(`/api/upload/${encodeURIComponent(removed.file_id)}`, { method: "DELETE" });
        await refreshStatus();
      } catch (_) {}
    }
  }
});

elAttachBar.addEventListener("change", async (e) => {
  const ingIdx = e.target.getAttribute("data-ingest-idx");
  if (ingIdx !== null) {
    const item = pendingAttachments[Number(ingIdx)];
    if (!item || !item.file_id) return;
    const enable = e.target.checked;
    e.target.disabled = true;
    try {
      const res = await apiFetch(`/api/upload/${encodeURIComponent(item.file_id)}/ingest?enable=${enable}`, { method: "POST" });
      if (!res.ok) throw new Error("更新图片入库状态失败");
      item.ingested = enable;
      await refreshStatus();
    } catch (err) {
      e.target.checked = !enable;
      alert(err.message);
    } finally {
      e.target.disabled = false;
    }
  }
});

elDropZone.addEventListener("dragover", (e) => { e.preventDefault(); elDropZone.classList.add("drag-over"); });
elDropZone.addEventListener("dragleave", () => elDropZone.classList.remove("drag-over"));
elDropZone.addEventListener("drop", (e) => {
  e.preventDefault();
  elDropZone.classList.remove("drag-over");
  if (e.dataTransfer.files.length) uploadFiles([...e.dataTransfer.files]);
});
elQueryInput.addEventListener("paste", (e) => {
  const files = [...(e.clipboardData?.files || [])];
  if (files.length) {
    e.preventDefault();
    uploadFiles(files);
  }
});

function createAssistantPlaceholder() {
  const row = document.createElement("div");
  row.className = "msg-row assistant";
  const meta = document.createElement("div");
  meta.className = "msg-meta";
  meta.innerHTML = `<span>Lumina Agent</span><span class="muted-text">正在思考与路由...</span>`;
  const bubble = document.createElement("div");
  bubble.className = "msg-bubble md-content";
  bubble.innerHTML = `<span class="muted-text">处理中...</span>`;
  row.appendChild(meta);
  row.appendChild(bubble);
  elChatStream.appendChild(row);
  elChatStream.scrollTop = elChatStream.scrollHeight;
  return { row, meta, bubble };
}

function serializeHistoryForApi(slice) {
  return (slice || []).map((m) => ({ role: m.role, content: m.content }));
}

function isChatNearBottom() {
  if (!elChatStream) return true;
  return elChatStream.scrollHeight - elChatStream.scrollTop - elChatStream.clientHeight < 96;
}

function injectStreamCursor(renderedHtml) {
  const cursor = '<span class="stream-cursor" aria-hidden="true"></span>';
  if (!renderedHtml) return cursor;
  const match = renderedHtml.match(/(<\/(?:p|li|h3|h4|blockquote)>|<\/code><\/pre>)\s*$/);
  if (match && match.index !== undefined) {
    return renderedHtml.slice(0, match.index) + cursor + renderedHtml.slice(match.index);
  }
  return renderedHtml + cursor;
}

function setRunButtonStreaming(streaming) {
  if (!elBtnRun) return;
  elBtnRun.disabled = false;
  elBtnRun.classList.toggle("is-stopping", streaming);
  elBtnRun.title = streaming ? "停止生成 (Esc)" : "发送消息 (Enter)";
  elBtnRun.setAttribute("aria-label", streaming ? "停止生成" : "发送消息");
}

function stopGeneration(sessionId = currentSessionId) {
  if (!sessionId) return;
  const live = activeStreams.get(sessionId);
  if (live && live.abortCtrl) {
    live.abortCtrl.abort();
  }
}

async function runAgentRequest({
  sessionId,
  apiQuery,
  historyUserLabel,
  forceMode,
  attachmentIds = [],
  historySlice = null,
  quoteExcerpt = "",
  userMsgId = "",
}) {
  const targetSessionId = sessionId || currentSessionId || makeSessionId();
  if (activeStreams.has(targetSessionId)) return;

  const abortCtrl = new AbortController();
  const assistantUI = createAssistantPlaceholder();
  const payloadHistory = serializeHistoryForApi(
    historySlice !== null ? historySlice : chatHistory.slice(-12)
  );
  const reqCtx = {
    historyUserLabel,
    apiQuery,
    quoteExcerpt,
    userMsgId,
    streamedText: "",
    finalized: false,
    rafId: 0,
  };
  const streamState = {
    sessionId: targetSessionId,
    abortCtrl,
    reqCtx,
    ui: assistantUI,
    lastMetaHtml: assistantUI.meta.innerHTML,
    lastBubbleHtml: assistantUI.bubble.innerHTML,
    deleted: false,
  };
  activeStreams.set(targetSessionId, streamState);
  if (currentSessionId === targetSessionId) {
    setRunButtonStreaming(true);
  }
  renderSessionList();

  try {
    const resp = await apiFetch("/api/agent/stream", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      signal: abortCtrl.signal,
      body: JSON.stringify({
        query: apiQuery,
        agent_mode: forceMode,
        retrieval_mode: "hybrid",
        report_style: currentReportStyle,
        folder: elResearchFolderSelect ? elResearchFolderSelect.value : "",
        web_search: webSearchEnabled,
        max_iterations: 2,
        history: payloadHistory,
        attachments: attachmentIds,
      }),
    });

    const reader = resp.body.getReader();
    const decoder = new TextDecoder("utf-8");
    let buffer = "";

    while (true) {
      const { value, done } = await reader.read();
      if (done) break;
      buffer += decoder.decode(value, { stream: true });
      const parts = buffer.split("\n\n");
      buffer = parts.pop() || "";

      for (const block of parts) {
        const line = block.trim();
        if (!line.startsWith("data:")) continue;
        const payload = JSON.parse(line.slice(5).trim());
        handleStreamEvent(payload, streamState);
      }
    }
  } catch (err) {
    if (reqCtx.rafId) {
      cancelAnimationFrame(reqCtx.rafId);
      reqCtx.rafId = 0;
    }
    if (streamState.deleted) return;
    const isAborted = abortCtrl.signal.aborted || (err && err.name === "AbortError");
    const viewing = currentSessionId === targetSessionId;
    if (isAborted) {
      if (!reqCtx.finalized) {
        const partial = reqCtx.streamedText.trim();
        if (partial) {
          if (viewing && streamState.ui) {
            uiAppendStoppedTag(streamState.ui);
            streamState.ui.bubble.innerHTML = renderMarkdown(partial);
          }
          finalizeAssistantReply(streamState, partial);
        } else if (viewing && streamState.ui) {
          streamState.ui.meta.innerHTML = `<span class="route-tag stopped">⏹ 已停止生成</span>`;
          streamState.ui.bubble.innerHTML = `<span class="muted-text">已取消本次生成。</span>`;
          attachAssistantActions(streamState.ui.row, {
            retryQuery: historyUserLabel,
            isError: true,
          });
        }
      }
    } else if (viewing && streamState.ui) {
      streamState.ui.bubble.innerHTML = `<span class="muted-text">请求异常: ${escapeHtml(err.message)}</span>`;
      attachAssistantActions(streamState.ui.row, {
        retryQuery: historyUserLabel,
        isError: true,
      });
    }
  } finally {
    if (reqCtx.rafId) {
      cancelAnimationFrame(reqCtx.rafId);
      reqCtx.rafId = 0;
    }
    if (activeStreams.get(targetSessionId) === streamState) {
      activeStreams.delete(targetSessionId);
    }
    if (currentSessionId === targetSessionId) {
      setRunButtonStreaming(false);
      if (isChatNearBottom()) {
        elChatStream.scrollTop = elChatStream.scrollHeight;
      }
    }
    renderSessionList();
  }
}

function uiAppendStoppedTag(ui) {
  if (!ui || !ui.meta) return;
  if (!ui.meta.querySelector(".route-tag.stopped")) {
    const tag = document.createElement("span");
    tag.className = "route-tag stopped";
    tag.textContent = "⏹ 已停止生成";
    ui.meta.appendChild(tag);
  }
}

async function sendMessage() {
  if (isCurrentSessionStreaming()) return;
  const query = elQueryInput.value.trim();
  if (pendingAttachments.some((a) => a.uploading)) {
    alert("附件还在上传中，请稍等");
    return;
  }
  const imageAtts = pendingAttachments.filter((a) => a.kind === "image" && a.file_id);
  const docAtts = pendingAttachments.filter((a) => a.kind === "document" && a.file_id);
  if (!query && !imageAtts.length && !docAtts.length) {
    elQueryInput.focus();
    return;
  }

  const followUpSnap = activeFollowUp ? { ...activeFollowUp } : null;
  clearFollowUp();

  elQueryInput.value = "";
  autoResizeTextarea();
  resetDagUI();
  const attachmentIds = [...imageAtts, ...docAtts].map((a) => a.file_id);
  const historyUserLabel = query || `[发送附件: ${[...imageAtts, ...docAtts].map((a) => a.filename).join(", ")}]`;
  const quoteExcerpt = followUpSnap ? followUpSnap.excerpt : "";
  const apiQuery = followUpSnap
    ? `【针对上文回复的追问】\n参考回复片段：\n${followUpSnap.fullText.slice(0, 650)}\n\n用户追问：${query || historyUserLabel}`
    : query;

  const forceMode = isPhoneViewport() ? "chat" : (docAtts.length ? "research" : currentAgentMode);
  if (!isPhoneViewport() && forceMode === "research" && currentAgentMode !== "research") {
    setWorkspaceMode("research");
  }
  const priorHistory = chatHistory.slice(-12);
  const userMsgId = makeMsgId();
  appendUserBubble(
    query,
    imageAtts.map((a) => a.url),
    docAtts.map((a) => a.filename),
    quoteExcerpt,
    userMsgId
  );
  // 发送问题后立即落盘到当前会话，确保中途切换或新建对话窗口时绝不丢失历史记录
  if (!currentSessionId) {
    currentSessionId = makeSessionId();
  }
  chatHistory.push({
    id: userMsgId,
    role: "user",
    content: historyUserLabel,
    ...(quoteExcerpt ? { quoteExcerpt } : {}),
  });
  persistCurrentSession();

  pendingAttachments = [];
  renderAttachBar();

  await runAgentRequest({
    sessionId: currentSessionId,
    apiQuery,
    historyUserLabel,
    forceMode,
    attachmentIds,
    historySlice: priorHistory,
    quoteExcerpt,
    userMsgId,
  });
}

function finalizeAssistantReply(streamState, replyMarkdown) {
  const { reqCtx, sessionId } = streamState;
  if (reqCtx.finalized || streamState.deleted) return;
  reqCtx.finalized = true;
  if (reqCtx.rafId) {
    cancelAnimationFrame(reqCtx.rafId);
    reqCtx.rafId = 0;
  }
  const assistantMsgId = makeMsgId();
  const assistantMsg = {
    id: assistantMsgId,
    role: "assistant",
    content: replyMarkdown,
  };

  if (currentSessionId === sessionId) {
    chatHistory.push(assistantMsg);
    if (streamState.ui && streamState.ui.row) {
      attachAssistantActions(streamState.ui.row, {
        msgId: assistantMsgId,
        content: replyMarkdown,
        retryQuery: reqCtx.historyUserLabel,
        isError: false,
      });
    }
    updateMemoryCounter();
    persistCurrentSession();
    return;
  }

  // 用户已切到其他对话或新建窗口：将后台生成的完整回复静默写入原会话并同步云端
  const sessions = [...readSessions()];
  const idx = sessions.findIndex((s) => s.id === sessionId);
  const now = Date.now();
  if (idx >= 0) {
    const existing = sessions[idx];
    const nextMsgs = Array.isArray(existing.messages) ? [...existing.messages, assistantMsg] : [assistantMsg];
    const updated = { ...existing, updatedAt: now, messages: nextMsgs };
    sessions[idx] = updated;
    sessions.sort((a, b) => (b.updatedAt || 0) - (a.updatedAt || 0));
    writeSessions(sessions.slice(0, MAX_SESSIONS));
    renderSessionList();
    saveSessionToCloud(updated);
  }
}

function scheduleStreamRender(streamState) {
  const { reqCtx, sessionId } = streamState;
  if (reqCtx.rafId || reqCtx.finalized || currentSessionId !== sessionId) return;
  reqCtx.rafId = requestAnimationFrame(() => {
    reqCtx.rafId = 0;
    if (reqCtx.finalized || currentSessionId !== sessionId || !streamState.ui) return;
    const stickBottom = isChatNearBottom();
    streamState.ui.bubble.innerHTML = injectStreamCursor(renderMarkdown(reqCtx.streamedText));
    if (stickBottom) {
      elChatStream.scrollTop = elChatStream.scrollHeight;
    }
  });
}

function handleStreamEvent(ev, streamState) {
  const { reqCtx, sessionId } = streamState;
  const viewing = currentSessionId === sessionId;
  const ui = viewing ? streamState.ui : null;

  if (ev.type === "route_decision") {
    const webBadge = ev.web_search ? `<span class="route-tag web">🌐 联网</span>` : "";
    if (ev.route === "chat") {
      streamState.lastMetaHtml = `<span class="route-tag chat">💬 对话模式</span>${webBadge}<span class="muted-text">${escapeHtml(ev.reason)}</span>`;
      if (!reqCtx.streamedText) {
        streamState.lastBubbleHtml = `<span class="muted-text">${ev.web_search ? "正在联网检索并生成回复…" : "正在生成回复…"}</span>`;
      }
    } else {
      streamState.lastMetaHtml = `<span class="route-tag research">🔬 检索资料</span>${webBadge}<span class="muted-text">${escapeHtml(ev.reason)}</span>`;
      if (!reqCtx.streamedText) {
        streamState.lastBubbleHtml = `<span class="muted-text">${ev.web_search ? "正在启动状态机联合检索知识库与实时互联网…" : "正在启动四节点状态机检索知识库…"}</span>`;
      }
    }
    if (viewing && ui) {
      elGraphStatusText.textContent = ev.reason;
      ui.meta.innerHTML = streamState.lastMetaHtml;
      if (!reqCtx.streamedText) ui.bubble.innerHTML = streamState.lastBubbleHtml;
    }
  } else if (ev.type === "token_delta") {
    if (ev.delta) {
      reqCtx.streamedText += ev.delta;
      if (viewing) scheduleStreamRender(streamState);
    }
  } else if (ev.type === "chat_reply") {
    const finalMd = ev.reply_markdown || reqCtx.streamedText;
    const toolsHtml = (ev.used_tools || [])
      .map((t) => `<span class="tool-call-badge">🛠 已调用工具: ${escapeHtml(t.name)}</span>`)
      .join("");
    const webBadge = ev.web_search ? `<span class="route-tag web">🌐 联网开启</span>` : "";
    const routeLabel = ev.route === "vision" ? "👁 多模态视觉理解" : "💬 对话模式";
    streamState.lastMetaHtml = `<span class="route-tag chat">${routeLabel}</span>${webBadge}${toolsHtml}`;
    if (viewing && ui) {
      ui.meta.innerHTML = streamState.lastMetaHtml;
      ui.bubble.innerHTML = renderMarkdown(finalMd);
    }
    finalizeAssistantReply(streamState, finalMd);
  } else if (ev.type === "node_start") {
    if (!reqCtx.streamedText) {
      streamState.lastBubbleHtml = `<span class="muted-text">状态机运行中 -> 当前节点: <strong>${escapeHtml(ev.node.toUpperCase())}</strong> ...</span>`;
    }
    if (viewing && ui) {
      const nodeEl = document.getElementById(`node-${ev.node}`);
      if (nodeEl) {
        nodeEl.classList.remove("done");
        nodeEl.classList.add("running");
      }
      elGraphStatusText.textContent = `Step ${ev.step_index} · ${ev.node}`;
      if (!reqCtx.streamedText) ui.bubble.innerHTML = streamState.lastBubbleHtml;
    }
  } else if (ev.type === "node_end") {
    if (viewing) {
      const nodeEl = document.getElementById(`node-${ev.node}`);
      if (nodeEl) {
        nodeEl.classList.remove("running");
        nodeEl.classList.add("done");
      }
      const timeEl = document.getElementById(`time-${ev.node}`);
      if (timeEl) timeEl.textContent = `${ev.duration_ms}ms`;

      if (ev.sub_queries && ev.sub_queries.length) {
        elSubQueryBox.classList.remove("hidden");
        let html = `<strong>Planner 子问题拆解：</strong> ${ev.sub_queries.map((q) => `<code>${escapeHtml(q)}</code>`).join(" · ")}`;
        if (ev.critic_notes && ev.critic_notes.length) {
          html += `<br/><strong>Critic 自省记录：</strong> ${escapeHtml(ev.critic_notes[ev.critic_notes.length - 1])}`;
        }
        elSubQueryBox.innerHTML = html;
      }
      if (ev.text_evidences || ev.image_evidences) {
        renderEvidences(ev.text_evidences || [], ev.image_evidences || []);
      }
    }
  } else if (ev.type === "final_report") {
    const finalMd = ev.report_markdown || reqCtx.streamedText;
    const vCount = (ev.verified_citations || []).length;
    const hCount = (ev.hallucinated_citations || []).length;
    const styleNames = { concise: "精简模式", audit: "审计模式", full: "全量模式" };
    const webBadge = ev.web_search ? `<span class="route-tag web">🌐 含实时联网</span>` : "";
    streamState.lastMetaHtml = `
      <span class="route-tag research">🔬 深度研究 · ${styleNames[currentReportStyle] || "精简模式"}</span>
      ${webBadge}
      <span class="v-badge v-ok">已核验真实引用 ${vCount} 处</span>
      <span class="v-badge ${hCount > 0 ? "v-warn" : "v-ok"}">拦截幻觉引用 ${hCount} 处</span>
    `;
    if (viewing && ui) {
      elGraphStatusText.textContent = "研究完成 · 引用已校验";
      ui.meta.innerHTML = streamState.lastMetaHtml;
      ui.bubble.innerHTML = renderMarkdown(finalMd);
      renderEvidences(ev.text_evidences || [], ev.image_evidences || []);
    }
    finalizeAssistantReply(streamState, finalMd);
  } else if (ev.type === "error") {
    reqCtx.finalized = true;
    if (viewing && ui) {
      ui.bubble.innerHTML = `<span class="muted-text">服务端报错：${escapeHtml(ev.message)}</span>`;
      attachAssistantActions(ui.row, {
        retryQuery: reqCtx.historyUserLabel,
        isError: true,
      });
    }
  }
}

function deleteAssistantReply(row) {
  if (!row || isCurrentSessionStreaming()) return;
  const msgId = row.dataset.msgId || "";
  if (activeFollowUp && msgId && activeFollowUp.msgId === msgId) {
    clearFollowUp();
  }
  if (msgId) {
    const idx = chatHistory.findIndex((m) => m.id === msgId);
    if (idx >= 0) {
      chatHistory.splice(idx, 1);
    }
  }
  row.remove();
  updateMemoryCounter();
  persistCurrentSession();
  if (!elChatStream.querySelectorAll(".msg-row").length) {
    showWelcome();
  } else {
    syncEmptyState();
  }
}

async function regenerateAssistantReply(row) {
  if (!row || isCurrentSessionStreaming()) return;
  const msgId = row.dataset.msgId || "";
  const isError = row.dataset.isError === "1";

  if (isError || !msgId) {
    const retryQuery = (row.dataset.retryQuery || "").trim();
    if (!retryQuery) return;
    row.remove();
    resetDagUI();
    const hasPendingUser = chatHistory.length > 0 && chatHistory[chatHistory.length - 1].role === "user";
    let priorHistory;
    if (hasPendingUser) {
      priorHistory = chatHistory.slice(0, -1).slice(-12);
    } else {
      priorHistory = chatHistory.slice(-12);
      if (!currentSessionId) currentSessionId = makeSessionId();
      chatHistory.push({ id: makeMsgId(), role: "user", content: retryQuery });
      persistCurrentSession();
    }
    await runAgentRequest({
      sessionId: currentSessionId,
      apiQuery: retryQuery,
      historyUserLabel: retryQuery,
      forceMode: currentAgentMode,
      historySlice: priorHistory,
    });
    return;
  }

  const idx = chatHistory.findIndex((m) => m.id === msgId);
  if (idx < 0) return;

  let userIdx = -1;
  for (let i = idx - 1; i >= 0; i -= 1) {
    if (chatHistory[i].role === "user") {
      userIdx = i;
      break;
    }
  }
  const targetQuery = userIdx >= 0 ? chatHistory[userIdx].content : (row.dataset.retryQuery || "");
  if (!targetQuery) return;

  if (activeFollowUp && activeFollowUp.msgId === msgId) {
    clearFollowUp();
  }

  const isLatestAssistant = idx === chatHistory.length - 1;
  if (isLatestAssistant && userIdx >= 0) {
    const priorHistory = chatHistory.slice(0, userIdx).slice(-12);
    chatHistory.splice(idx, 1);
    row.remove();
    updateMemoryCounter();
    persistCurrentSession();
    resetDagUI();
    await runAgentRequest({
      sessionId: currentSessionId,
      apiQuery: targetQuery,
      historyUserLabel: targetQuery,
      forceMode: currentAgentMode,
      historySlice: priorHistory,
    });
  } else {
    resetDagUI();
    const priorHistory = chatHistory.slice(-12);
    const newUserId = makeMsgId();
    appendUserBubble(targetQuery, [], [], "", newUserId);
    if (!currentSessionId) currentSessionId = makeSessionId();
    chatHistory.push({ id: newUserId, role: "user", content: targetQuery });
    persistCurrentSession();
    await runAgentRequest({
      sessionId: currentSessionId,
      apiQuery: targetQuery,
      historyUserLabel: targetQuery,
      forceMode: currentAgentMode,
      historySlice: priorHistory,
      userMsgId: newUserId,
    });
  }
}

// Agent 回复下方操作栏事件委托（复制 / 追问 / 重新生成 / 删除）
elChatStream.addEventListener("click", async (e) => {
  const btn = e.target.closest("[data-msg-action]");
  if (!btn) return;
  const row = btn.closest(".msg-row.assistant");
  if (!row) return;
  const action = btn.getAttribute("data-msg-action");

  if (action === "copy") {
    const raw = row.dataset.rawContent || row.querySelector(".msg-bubble")?.innerText || "";
    const ok = await copyTextToClipboard(raw);
    if (ok) {
      const origHtml = btn.innerHTML;
      btn.classList.add("is-copied");
      btn.innerHTML = `<svg width="13" height="13" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.4" stroke-linecap="round" stroke-linejoin="round"><polyline points="20 6 9 17 4 12"/></svg><span>已复制</span>`;
      setTimeout(() => {
        btn.classList.remove("is-copied");
        btn.innerHTML = origHtml;
      }, 1800);
    }
    return;
  }

  if (action === "followup") {
    const msgId = row.dataset.msgId || "";
    if (activeFollowUp && msgId && activeFollowUp.msgId === msgId) {
      clearFollowUp();
      return;
    }
    const raw = row.dataset.rawContent || row.querySelector(".msg-bubble")?.innerText || "";
    setFollowUp(msgId, raw);
    return;
  }

  if (action === "regenerate") {
    await regenerateAssistantReply(row);
    return;
  }

  if (action === "delete") {
    deleteAssistantReply(row);
  }
});

// 输入框上方追问条交互（关闭 / 一键快捷追问）
if (elFollowUpBar) {
  elFollowUpBar.addEventListener("click", (e) => {
    if (e.target.closest("[data-followup-clear]")) {
      clearFollowUp();
      return;
    }
    const chip = e.target.closest("[data-followup-quick]");
    if (chip && !isCurrentSessionStreaming()) {
      const promptText = chip.getAttribute("data-followup-quick") || "";
      if (promptText && elQueryInput) {
        elQueryInput.value = promptText;
        autoResizeTextarea();
        sendMessage();
      }
    }
  });
}

// 两种工作模式切换：对话 / 检索资料
document.querySelectorAll("#agentModePills .mode-switch-btn").forEach((btn) => {
  btn.addEventListener("click", () => {
    setWorkspaceMode(btn.getAttribute("data-mode"));
  });
});

document.querySelectorAll("#reportStylePills .mode-pill").forEach((btn) => {
  if (btn.getAttribute("data-style") === currentReportStyle) {
    document.querySelectorAll("#reportStylePills .mode-pill").forEach((b) => {
      b.classList.remove("active");
      b.setAttribute("aria-pressed", "false");
    });
    btn.classList.add("active");
    btn.setAttribute("aria-pressed", "true");
  }
  btn.addEventListener("click", () => {
    document.querySelectorAll("#reportStylePills .mode-pill").forEach((b) => {
      b.classList.remove("active");
      b.setAttribute("aria-pressed", "false");
    });
    btn.classList.add("active");
    btn.setAttribute("aria-pressed", "true");
    currentReportStyle = btn.getAttribute("data-style") || "concise";
    localStorage.setItem("lumina-report-style", currentReportStyle);
  });
});

// 输入框内快捷按钮：知识库、联网搜索开关 & 模型设置
function syncWebSearchButton() {
  if (!elBtnWebSearch) return;
  elBtnWebSearch.classList.toggle("active", webSearchEnabled);
  elBtnWebSearch.setAttribute("aria-pressed", webSearchEnabled ? "true" : "false");
}
syncWebSearchButton();

if (elBtnWebSearch) {
  elBtnWebSearch.addEventListener("click", () => {
    webSearchEnabled = !webSearchEnabled;
    localStorage.setItem("lumina-web-search", webSearchEnabled ? "1" : "0");
    syncWebSearchButton();
  });
}
if (elBtnComposerKb) {
  elBtnComposerKb.addEventListener("click", () => {
    document.getElementById("ingestModal").classList.remove("hidden");
    loadUploadList();
  });
}
if (elBtnComposerModel) {
  elBtnComposerModel.addEventListener("click", () => {
    if (allowKeyUpdate) {
      document.getElementById("keyModal").classList.remove("hidden");
    }
  });
}

// 侧边栏与历史对话管理交互
document.getElementById("btnNewSession").addEventListener("click", () => {
  startNewSession();
  if (elQueryInput) elQueryInput.focus();
});

const elBtnCollapseSidebar = document.getElementById("btnCollapseSidebar");
if (elBtnCollapseSidebar) elBtnCollapseSidebar.addEventListener("click", collapseSidebar);
const elBtnExpandSidebar = document.getElementById("btnExpandSidebar");
if (elBtnExpandSidebar) elBtnExpandSidebar.addEventListener("click", openSessionDrawer);
if (elSessionOverlay) elSessionOverlay.addEventListener("click", closeSessionDrawer);

const elBtnSearchSessions = document.getElementById("btnSearchSessions");
if (elBtnSearchSessions && elSessionSearchWrap && elSessionSearchInput) {
  elBtnSearchSessions.addEventListener("click", () => {
    const willShow = elSessionSearchWrap.classList.contains("hidden");
    elSessionSearchWrap.classList.toggle("hidden", !willShow);
    elBtnSearchSessions.setAttribute("aria-expanded", willShow ? "true" : "false");
    if (willShow) {
      elSessionSearchInput.focus();
    } else {
      sessionSearchQuery = "";
      elSessionSearchInput.value = "";
      renderSessionList();
    }
  });
  elSessionSearchInput.addEventListener("input", () => {
    sessionSearchQuery = elSessionSearchInput.value;
    renderSessionList();
  });
}

// 快捷键 Ctrl+Shift+O / Cmd+Shift+O 发起新对话
document.addEventListener("keydown", (e) => {
  if ((e.ctrlKey || e.metaKey) && e.shiftKey && e.key.toLowerCase() === "o") {
    e.preventDefault();
    startNewSession();
    if (elQueryInput) elQueryInput.focus();
  }
});

// 恢复桌面端侧边栏收起偏好
if (!isMobileViewport() && localStorage.getItem("lumina-sidebar-collapsed") === "1" && elAppShell) {
  elAppShell.classList.add("sidebar-collapsed");
}

const elSessionListBox = document.getElementById("sessionList");
elSessionListBox.addEventListener("click", (e) => {
  const del = e.target.closest("[data-delete-session]");
  if (del) {
    e.stopPropagation();
    deleteSession(del.getAttribute("data-delete-session"));
    return;
  }
  const item = e.target.closest(".session-item");
  if (item) loadSession(item.getAttribute("data-session-id"));
});
elSessionListBox.addEventListener("keydown", (e) => {
  if (e.key === "Enter" || e.key === " ") {
    const item = e.target.closest(".session-item");
    if (item && !e.target.closest("[data-delete-session]")) {
      e.preventDefault();
      loadSession(item.getAttribute("data-session-id"));
    }
  }
});

// 点击报告角标自动切到「检索资料」模式并高亮右侧证据卡片（手机端点击联网角标直接打开来源网页）
document.addEventListener("click", (e) => {
  const pill = e.target.closest(".cite-pill");
  if (pill) {
    const cid = pill.getAttribute("data-cid");
    const target = document.getElementById(`ev-${cid}`);
    if (isPhoneViewport()) {
      const evUrl = target ? target.getAttribute("data-ev-url") : "";
      if (evUrl && /^https?:\/\//i.test(evUrl)) {
        window.open(evUrl, "_blank", "noopener,noreferrer");
      }
      return;
    }
    setWorkspaceMode("research");
    if (target) {
      target.scrollIntoView({ behavior: "smooth", block: "center" });
      target.classList.remove("flash-highlight");
      void target.offsetWidth;
      target.classList.add("flash-highlight");
      setTimeout(() => target.classList.remove("flash-highlight"), 2200);
    }
  }

  const closeTarget = e.target.getAttribute("data-close");
  if (closeTarget) {
    document.getElementById(closeTarget).classList.add("hidden");
  }
});

elQueryInput.addEventListener("input", autoResizeTextarea);
elBtnRun.addEventListener("click", () => {
  if (isCurrentSessionStreaming()) {
    stopGeneration();
  } else {
    sendMessage();
  }
});
elQueryInput.addEventListener("keydown", (e) => {
  if (e.key === "Enter" && !e.shiftKey) {
    e.preventDefault();
    if (!isCurrentSessionStreaming()) sendMessage();
  }
});

// 跨标签页 / 手机切回电脑标签页时自动拉取最新云端会话列表
document.addEventListener("visibilitychange", () => {
  if (document.visibilityState === "visible" && cloudSyncReady && !hasAnyActiveStream()) {
    syncCloudSessions({ reloadActive: true });
  }
});

setWorkspaceMode(currentAgentMode, false);
syncEmptyState();

// 文档管理：列出 / 文件夹分组 / 重命名 / 批量划入文件夹 / 预览 / 删除
function getVisibleKbItems() {
  if (!activeFolderFilter) return allKbItems;
  return allKbItems.filter((it) => (it.category || "未分类") === activeFolderFilter);
}

function updateBatchFolderBar() {
  const bar = document.getElementById("batchFolderBar");
  const countEl = document.getElementById("batchSelectedCount");
  const selectAll = document.getElementById("chkSelectAllDocs");
  const visible = getVisibleKbItems();
  const visibleIds = new Set(visible.map((it) => it.doc_id || it.file_id).filter(Boolean));
  for (const id of [...selectedDocIds]) {
    if (!visibleIds.has(id)) selectedDocIds.delete(id);
  }
  const n = selectedDocIds.size;
  if (bar) bar.classList.toggle("hidden", n === 0);
  if (countEl) countEl.textContent = `已选 ${n} 项`;
  if (selectAll) {
    selectAll.checked = visible.length > 0 && n === visible.length;
    selectAll.indeterminate = n > 0 && n < visible.length;
  }
}

function renderFolderTabs() {
  const tabsEl = document.getElementById("folderTabs");
  const renameFolderBtn = document.getElementById("btnRenameActiveFolder");
  const delFolderBtn = document.getElementById("btnDeleteActiveFolder");
  if (!tabsEl) return;

  if (activeFolderFilter && !allKbFolders.includes(activeFolderFilter)) {
    activeFolderFilter = "";
  }

  const counts = {};
  for (const it of allKbItems) {
    const f = (it.category || "未分类").trim() || "未分类";
    counts[f] = (counts[f] || 0) + 1;
  }

  const tabsHtml = [
    `<button class="folder-tab${activeFolderFilter === "" ? " active" : ""}" type="button" data-folder-tab="">全部 (${allKbItems.length})</button>`,
    ...allKbFolders.map(
      (f) =>
        `<button class="folder-tab${activeFolderFilter === f ? " active" : ""}" type="button" data-folder-tab="${escapeHtml(f)}">📁 ${escapeHtml(f)} (${counts[f] || 0})</button>`
    ),
  ];
  tabsEl.innerHTML = tabsHtml.join("");

  const canManageActiveFolder = Boolean(activeFolderFilter && activeFolderFilter !== "未分类");
  if (renameFolderBtn) renameFolderBtn.classList.toggle("hidden", !canManageActiveFolder);
  if (delFolderBtn) delFolderBtn.classList.toggle("hidden", !canManageActiveFolder);
  const catInput = document.getElementById("docCatInput");
  if (catInput && activeFolderFilter) {
    catInput.value = activeFolderFilter;
  }
}

function renderUploadListFiltered() {
  const box = document.getElementById("uploadList");
  const countEl = document.getElementById("docListCount");
  if (!box) return;
  const visible = getVisibleKbItems();
  if (countEl) countEl.textContent = String(visible.length);

  if (!visible.length) {
    const msg = activeFolderFilter
      ? `文件夹「${escapeHtml(activeFolderFilter)}」中暂无资料，可勾选其他资料移入，或直接上传到此文件夹。`
      : "当前知识库为空，点击下方按钮即可上传文件或粘贴文本入库。";
    box.innerHTML = `<div class="empty-small">${msg}</div>`;
    updateBatchFolderBar();
    return;
  }

  box.innerHTML = visible
    .map((it) => {
      const kindLabel = it.kind === "image" ? "图片" : "文档";
      const folder = (it.category || "未分类").trim() || "未分类";
      const lookupId = it.doc_id || it.file_id || "";
      const fileUrl = it.url || "";
      const checked = selectedDocIds.has(lookupId) ? " checked" : "";
      return `
        <div class="upload-item" data-view-id="${escapeHtml(lookupId)}" data-view-url="${escapeHtml(fileUrl)}" role="button" tabindex="0" title="${fileUrl ? "点击直接打开源文件" : "点击查看内容"}">
          <input class="doc-check" type="checkbox" data-select-id="${escapeHtml(lookupId)}"${checked} aria-label="选择文档" />
          <div class="upload-item-main">
            <div class="upload-item-name" title="${escapeHtml(it.filename || "")}">${escapeHtml(it.filename || "未命名")}</div>
            <div class="upload-item-meta">${escapeHtml(folder)} · ${kindLabel}</div>
          </div>
          <div class="upload-actions">
            <button class="upload-view-btn" type="button" data-view-id="${escapeHtml(lookupId)}" data-view-url="${escapeHtml(fileUrl)}" title="${fileUrl ? "直接打开源文件" : "查看内容"}">查看</button>
            <button class="upload-edit-btn" type="button" data-edit-id="${escapeHtml(lookupId)}"
              data-edit-title="${escapeHtml(it.filename || "")}"
              data-edit-folder="${escapeHtml(folder)}" title="重命名或更改文件夹">编辑</button>
            <button class="upload-del" type="button" title="删除该文档"
              data-del-type="${it.type}" data-file-id="${escapeHtml(it.file_id || "")}"
              data-doc-id="${escapeHtml(it.doc_id || "")}">🗑</button>
          </div>
        </div>`;
    })
    .join("");
  updateBatchFolderBar();
}

async function loadUploadList() {
  const box = document.getElementById("uploadList");
  const countEl = document.getElementById("docListCount");
  if (!box) return;
  box.innerHTML = `<div class="empty-small">加载中…</div>`;
  try {
    const res = await apiFetch("/api/uploads");
    const data = await res.json();
    if (!res.ok) throw new Error(data.detail || "加载失败");
    allKbItems = data.items || [];
    syncFolderSelectors(data.folders || []);
    renderFolderTabs();
    renderUploadListFiltered();
  } catch (err) {
    if (countEl) countEl.textContent = "0";
    box.innerHTML = `<div class="empty-small">加载失败：${escapeHtml(err.message)}</div>`;
  }
}

async function promptCreateFolder(openManagerAfter = false) {
  const raw = prompt("请输入新文件夹名称（例如：数据结构、课程讲义、美食照片）：");
  if (raw === null) return;
  const name = raw.trim();
  if (!name) return;
  try {
    const res = await apiFetch("/api/folders", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ name }),
    });
    const data = await res.json();
    if (!res.ok) throw new Error(data.detail || "创建失败");
    syncFolderSelectors(data.folders || []);
    activeFolderFilter = name;
    if (openManagerAfter) {
      document.getElementById("ingestModal").classList.remove("hidden");
    }
    await loadUploadList();
  } catch (err) {
    alert(err.message);
  }
}

function openDocEditModal(docId, currentTitle, currentFolder) {
  editingDocId = docId;
  const modal = document.getElementById("docEditModal");
  const titleInput = document.getElementById("editDocTitleInput");
  const folderInput = document.getElementById("editDocFolderInput");
  if (!modal) return;
  titleInput.value = currentTitle || "";
  folderInput.value = currentFolder || "未分类";
  modal.classList.remove("hidden");
  setTimeout(() => titleInput.focus(), 30);
}

async function openDocumentPreview(lookupId) {
  if (!lookupId) return;
  const modal = document.getElementById("docPreviewModal");
  const titleEl = document.getElementById("previewDocTitle");
  const idEl = document.getElementById("previewDocId");
  const metaEl = document.getElementById("previewDocMeta");
  const linkEl = document.getElementById("previewOriginLink");
  const bodyEl = document.getElementById("previewDocBody");
  if (!modal) return;

  modal.classList.remove("hidden");
  titleEl.textContent = "加载中…";
  if (idEl) idEl.textContent = "";
  metaEl.textContent = "正在读取知识库内容…";
  linkEl.classList.add("hidden");
  bodyEl.innerHTML = `<div class="empty-small">加载中…</div>`;

  try {
    const res = await apiFetch(`/api/documents/${encodeURIComponent(lookupId)}`);
    const data = await res.json();
    if (!res.ok) throw new Error(data.detail || "读取失败");

    const kindLabel = data.kind === "image" ? "图片" : "文档";
    titleEl.textContent = data.title || data.doc_id || "文档预览";
    if (idEl) idEl.textContent = "";
    metaEl.textContent = `${data.category || "未分类"} · ${kindLabel}`;

    if (data.url) {
      linkEl.href = data.url;
      linkEl.classList.remove("hidden");
    } else {
      linkEl.classList.add("hidden");
    }

    const parts = [];
    if (data.kind === "image" && data.url) {
      parts.push(`
        <div class="preview-image-box">
          <a href="${escapeHtml(data.url)}" target="_blank" rel="noopener noreferrer" title="点击在新标签页查看原图">
            <img src="${escapeHtml(data.url)}" alt="${escapeHtml(data.title || "")}" />
          </a>
        </div>
      `);
    }

    const chunks = data.chunks || [];
    if (chunks.length) {
      parts.push(
        chunks
          .map(
            (c, idx) => `
          <div class="preview-chunk-card">
            <div class="preview-chunk-head">
              <span class="ev-id">${c.modality === "image" ? "视觉描述" : `片段 ${idx + 1}`}</span>
              <span class="muted-text">${escapeHtml(c.section || "")}</span>
            </div>
            <div class="preview-chunk-content">${escapeHtml(c.content || "")}</div>
          </div>`
          )
          .join("")
      );
    } else if (!parts.length) {
      parts.push(`<div class="empty-small">该条目暂无已入库文本分块。</div>`);
    }

    bodyEl.innerHTML = parts.join("");
  } catch (err) {
    titleEl.textContent = "无法打开文档";
    metaEl.textContent = "";
    bodyEl.innerHTML = `<div class="empty-small">加载失败：${escapeHtml(err.message)}</div>`;
  }
}

document.getElementById("btnOpenIngest").addEventListener("click", () => {
  activeFolderFilter = "";
  selectedDocIds.clear();
  document.getElementById("ingestModal").classList.remove("hidden");
  loadUploadList();
});

const elBtnSidebarNewFolder = document.getElementById("btnSidebarNewFolder");
if (elBtnSidebarNewFolder) {
  elBtnSidebarNewFolder.addEventListener("click", () => promptCreateFolder(true));
}
let pendingRenameFolderOld = null;
let pendingDeleteFolderName = null;

function promptRenameFolder(oldName) {
  if (!oldName || oldName === "未分类") return;
  pendingRenameFolderOld = oldName;
  const modal = document.getElementById("folderRenameModal");
  const tip = document.getElementById("folderRenameTip");
  const input = document.getElementById("folderRenameInput");
  if (!modal || !input) return;
  if (tip) tip.textContent = `将文件夹「${oldName}」重命名为：`;
  input.value = oldName;
  modal.classList.remove("hidden");
  setTimeout(() => {
    input.focus();
    input.select();
  }, 30);
}

async function submitFolderRename() {
  const oldName = pendingRenameFolderOld;
  const input = document.getElementById("folderRenameInput");
  const btn = document.getElementById("btnConfirmRenameFolder");
  const modal = document.getElementById("folderRenameModal");
  if (!oldName || !input) return;
  const newName = input.value.trim();
  if (!newName) {
    alert("新文件夹名称不能为空");
    input.focus();
    return;
  }
  if (newName === oldName) {
    if (modal) modal.classList.add("hidden");
    return;
  }
  if (btn) btn.disabled = true;
  try {
    const res = await apiFetch("/api/folders/rename", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ old_name: oldName, new_name: newName }),
    });
    const data = await res.json();
    if (!res.ok) throw new Error(data.detail || "重命名失败");
    if (activeFolderFilter === oldName) activeFolderFilter = newName;
    syncFolderSelectors(data.folders || []);
    if (elResearchFolderSelect && elResearchFolderSelect.value === oldName) {
      elResearchFolderSelect.value = newName;
    }
    if (modal) modal.classList.add("hidden");
    pendingRenameFolderOld = null;
    await loadUploadList();
    await refreshStatus();
  } catch (err) {
    alert(err.message);
  } finally {
    if (btn) btn.disabled = false;
  }
}

async function executeDeleteFolder(folderName, deleteDocs) {
  const modal = document.getElementById("folderDeleteModal");
  const btnKeep = document.getElementById("btnDeleteFolderKeepDocs");
  const btnWith = document.getElementById("btnDeleteFolderWithDocs");
  if (btnKeep) btnKeep.disabled = true;
  if (btnWith) btnWith.disabled = true;
  try {
    const res = await apiFetch("/api/folders/delete", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ name: folderName, delete_docs: Boolean(deleteDocs) }),
    });
    const data = await res.json();
    if (!res.ok) throw new Error(data.detail || "删除失败");
    if (modal) modal.classList.add("hidden");
    pendingDeleteFolderName = null;
    activeFolderFilter = "";
    selectedDocIds.clear();
    if (deleteDocs) startNewSession();
    await loadUploadList();
    await refreshStatus();
  } catch (err) {
    alert(err.message);
  } finally {
    if (btnKeep) btnKeep.disabled = false;
    if (btnWith) btnWith.disabled = false;
  }
}

function openDeleteFolderDialog(folderName) {
  if (!folderName || folderName === "未分类") return;
  const count = allKbItems.filter((it) => ((it.category || "未分类").trim() || "未分类") === folderName).length;
  if (count === 0) {
    executeDeleteFolder(folderName, false);
    return;
  }
  pendingDeleteFolderName = folderName;
  const modal = document.getElementById("folderDeleteModal");
  const tip = document.getElementById("folderDeleteTip");
  if (tip) {
    tip.textContent = `文件夹「${folderName}」内包含 ${count} 条资料。你可以仅删除文件夹（文件移入「未分类」），或连同文件夹内文件一起彻底删除。`;
  }
  if (modal) modal.classList.remove("hidden");
}

if (elSidebarFolderList) {
  elSidebarFolderList.addEventListener("click", (e) => {
    const renameBtn = e.target.closest("[data-rename-folder]");
    if (renameBtn) {
      e.stopPropagation();
      promptRenameFolder(renameBtn.getAttribute("data-rename-folder"));
      return;
    }
    const btn = e.target.closest("[data-sidebar-folder]");
    if (!btn) return;
    activeFolderFilter = btn.getAttribute("data-sidebar-folder") || "";
    selectedDocIds.clear();
    document.getElementById("ingestModal").classList.remove("hidden");
    closeSessionDrawer();
    loadUploadList();
  });
}

const elFolderTabs = document.getElementById("folderTabs");
if (elFolderTabs) {
  elFolderTabs.addEventListener("click", (e) => {
    const tab = e.target.closest("[data-folder-tab]");
    if (!tab) return;
    activeFolderFilter = tab.getAttribute("data-folder-tab") || "";
    selectedDocIds.clear();
    renderFolderTabs();
    renderUploadListFiltered();
  });
}

const elBtnNewFolder = document.getElementById("btnNewFolder");
if (elBtnNewFolder) {
  elBtnNewFolder.addEventListener("click", () => promptCreateFolder(false));
}

const elBtnRenameActiveFolder = document.getElementById("btnRenameActiveFolder");
if (elBtnRenameActiveFolder) {
  elBtnRenameActiveFolder.addEventListener("click", () => {
    if (activeFolderFilter && activeFolderFilter !== "未分类") {
      promptRenameFolder(activeFolderFilter);
    }
  });
}

const elBtnConfirmRenameFolder = document.getElementById("btnConfirmRenameFolder");
if (elBtnConfirmRenameFolder) {
  elBtnConfirmRenameFolder.addEventListener("click", submitFolderRename);
}
const elFolderRenameInput = document.getElementById("folderRenameInput");
if (elFolderRenameInput) {
  elFolderRenameInput.addEventListener("keydown", (e) => {
    if (e.key === "Enter") {
      e.preventDefault();
      submitFolderRename();
    }
  });
}

const elBtnDeleteActiveFolder = document.getElementById("btnDeleteActiveFolder");
if (elBtnDeleteActiveFolder) {
  elBtnDeleteActiveFolder.addEventListener("click", () => {
    if (activeFolderFilter && activeFolderFilter !== "未分类") {
      openDeleteFolderDialog(activeFolderFilter);
    }
  });
}
const elBtnDeleteFolderKeepDocs = document.getElementById("btnDeleteFolderKeepDocs");
if (elBtnDeleteFolderKeepDocs) {
  elBtnDeleteFolderKeepDocs.addEventListener("click", () => {
    if (pendingDeleteFolderName) executeDeleteFolder(pendingDeleteFolderName, false);
  });
}
const elBtnDeleteFolderWithDocs = document.getElementById("btnDeleteFolderWithDocs");
if (elBtnDeleteFolderWithDocs) {
  elBtnDeleteFolderWithDocs.addEventListener("click", () => {
    if (pendingDeleteFolderName) executeDeleteFolder(pendingDeleteFolderName, true);
  });
}

const elChkSelectAll = document.getElementById("chkSelectAllDocs");
if (elChkSelectAll) {
  elChkSelectAll.addEventListener("change", () => {
    const visible = getVisibleKbItems();
    if (elChkSelectAll.checked) {
      for (const it of visible) {
        const id = it.doc_id || it.file_id;
        if (id) selectedDocIds.add(id);
      }
    } else {
      selectedDocIds.clear();
    }
    renderUploadListFiltered();
  });
}

const elBtnCancelBatch = document.getElementById("btnCancelBatchSelect");
if (elBtnCancelBatch) {
  elBtnCancelBatch.addEventListener("click", () => {
    selectedDocIds.clear();
    renderUploadListFiltered();
  });
}

const elBtnApplyBatchFolder = document.getElementById("btnApplyBatchFolder");
if (elBtnApplyBatchFolder) {
  elBtnApplyBatchFolder.addEventListener("click", async () => {
    if (!selectedDocIds.size) return;
    const input = document.getElementById("batchFolderInput");
    const folder = (input ? input.value : "").trim();
    if (!folder) {
      alert("请输入或选择目标文件夹名称");
      if (input) input.focus();
      return;
    }
    elBtnApplyBatchFolder.disabled = true;
    try {
      const res = await apiFetch("/api/documents/batch-folder", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ doc_ids: [...selectedDocIds], folder }),
      });
      const data = await res.json();
      if (!res.ok) throw new Error(data.detail || "移动失败");
      selectedDocIds.clear();
      if (input) input.value = "";
      activeFolderFilter = folder;
      await loadUploadList();
      await refreshStatus();
    } catch (err) {
      alert(err.message);
    } finally {
      elBtnApplyBatchFolder.disabled = false;
    }
  });
}

const elBtnSaveDocEdit = document.getElementById("btnSaveDocEdit");
if (elBtnSaveDocEdit) {
  elBtnSaveDocEdit.addEventListener("click", async () => {
    if (!editingDocId) return;
    const title = document.getElementById("editDocTitleInput").value.trim();
    const folder = document.getElementById("editDocFolderInput").value.trim() || "未分类";
    if (!title) {
      alert("名称不能为空");
      return;
    }
    elBtnSaveDocEdit.disabled = true;
    try {
      const res = await apiFetch(`/api/documents/${encodeURIComponent(editingDocId)}`, {
        method: "PATCH",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ title, folder }),
      });
      const data = await res.json();
      if (!res.ok) throw new Error(data.detail || "保存失败");
      document.getElementById("docEditModal").classList.add("hidden");
      editingDocId = null;
      await loadUploadList();
      await refreshStatus();
    } catch (err) {
      alert(err.message);
    } finally {
      elBtnSaveDocEdit.disabled = false;
    }
  });
}

document.getElementById("btnRefreshDocs").addEventListener("click", loadUploadList);

document.getElementById("btnClearAllDocs").addEventListener("click", async () => {
  if (!confirm("确定清空知识库中的全部文档？当前对话也会自动开启新会话以彻底隔离旧文件上下文。")) return;
  const btn = document.getElementById("btnClearAllDocs");
  btn.disabled = true;
  try {
    const res = await apiFetch("/api/kb/clear", { method: "POST" });
    const data = await res.json();
    if (!res.ok) throw new Error(data.detail || "清空失败");
    activeFolderFilter = "";
    selectedDocIds.clear();
    startNewSession();
    await loadUploadList();
    await refreshStatus();
  } catch (err) {
    alert(err.message);
  } finally {
    btn.disabled = false;
  }
});

const elUploadListBox = document.getElementById("uploadList");
elUploadListBox.addEventListener("click", async (e) => {
  const checkbox = e.target.closest("[data-select-id]");
  if (checkbox) {
    e.stopPropagation();
    const sid = checkbox.getAttribute("data-select-id");
    if (checkbox.checked) selectedDocIds.add(sid);
    else selectedDocIds.delete(sid);
    updateBatchFolderBar();
    return;
  }

  const editBtn = e.target.closest("[data-edit-id]");
  if (editBtn) {
    e.stopPropagation();
    openDocEditModal(
      editBtn.getAttribute("data-edit-id"),
      editBtn.getAttribute("data-edit-title"),
      editBtn.getAttribute("data-edit-folder")
    );
    return;
  }

  const btn = e.target.closest("[data-del-type]");
  if (btn) {
    e.stopPropagation();
    const name = btn.closest(".upload-item")?.querySelector(".upload-item-name")?.textContent || "该文档";
    if (!confirm(`删除文档「${name}」？其知识库切块将立即移除，并自动开启新会话避免旧聊天记忆残留。`)) return;
    const type = btn.getAttribute("data-del-type");
    const target = type === "file"
      ? `/api/upload/${encodeURIComponent(btn.getAttribute("data-file-id"))}`
      : `/api/documents/${encodeURIComponent(btn.getAttribute("data-doc-id"))}`;
    btn.disabled = true;
    try {
      const res = await apiFetch(target, { method: "DELETE" });
      const data = await res.json();
      if (!res.ok) throw new Error(data.detail || "删除失败");
      startNewSession();
      await loadUploadList();
      await refreshStatus();
    } catch (err) {
      alert(err.message);
    } finally {
      btn.disabled = false;
    }
    return;
  }

  const viewTarget = e.target.closest("[data-view-id]");
  if (viewTarget) {
    const url = viewTarget.getAttribute("data-view-url");
    if (url) {
      window.open(url, "_blank", "noopener,noreferrer");
    } else {
      openDocumentPreview(viewTarget.getAttribute("data-view-id"));
    }
  }
});

elUploadListBox.addEventListener("keydown", (e) => {
  if (e.key === "Enter" || e.key === " ") {
    const item = e.target.closest(".upload-item[data-view-id]");
    if (item && !e.target.closest("[data-del-type]") && !e.target.closest("[data-edit-id]") && !e.target.closest("[data-select-id]")) {
      e.preventDefault();
      const url = item.getAttribute("data-view-url");
      if (url) {
        window.open(url, "_blank", "noopener,noreferrer");
      } else {
        openDocumentPreview(item.getAttribute("data-view-id"));
      }
    }
  }
});

// 点击预览/编辑/文件夹弹窗遮罩或按 Esc 关闭弹窗
const elDocPreviewModal = document.getElementById("docPreviewModal");
const elDocEditModal = document.getElementById("docEditModal");
const elFolderRenameModal = document.getElementById("folderRenameModal");
const elFolderDeleteModal = document.getElementById("folderDeleteModal");
[elDocPreviewModal, elDocEditModal, elFolderRenameModal, elFolderDeleteModal].forEach((m) => {
  if (m) {
    m.addEventListener("click", (e) => {
      if (e.target === m) m.classList.add("hidden");
    });
  }
});
document.addEventListener("keydown", (e) => {
  if (e.key === "Escape") {
    const ingestModal = document.getElementById("ingestModal");
    const keyModal = document.getElementById("keyModal");
    let closedModal = false;
    for (const m of [elFolderDeleteModal, elFolderRenameModal, elDocEditModal, elDocPreviewModal, ingestModal, keyModal]) {
      if (m && !m.classList.contains("hidden")) {
        m.classList.add("hidden");
        closedModal = true;
        break;
      }
    }
    if (!closedModal) {
      if (activeFollowUp) {
        clearFollowUp();
      } else if (isCurrentSessionStreaming()) {
        stopGeneration();
      }
    }
  }
});

document.getElementById("btnModalUploadFile").addEventListener("click", () => {
  document.getElementById("modalFileInput").click();
});

document.getElementById("modalFileInput").addEventListener("change", async (e) => {
  const files = [...e.target.files];
  e.target.value = "";
  if (!files.length) return;
  const btn = document.getElementById("btnModalUploadFile");
  const hint = document.getElementById("modalUploadHint");
  const targetFolder = activeFolderFilter || "未分类";
  btn.disabled = true;
  let okCount = 0;
  for (const f of files) {
    hint.textContent = `正在上传并入库: ${f.name} …`;
    const fd = new FormData();
    fd.append("file", f, f.name);
    fd.append("ingest", "true");
    fd.append("category", targetFolder);
    try {
      const res = await apiFetch("/api/upload", { method: "POST", body: fd });
      const data = await res.json();
      if (!res.ok) throw new Error(data.detail || "上传失败");
      okCount += 1;
    } catch (err) {
      alert(`${f.name}: ${err.message}`);
    }
  }
  btn.disabled = false;
  hint.textContent = okCount ? `✓ 已成功入库 ${okCount} 个文件到「${targetFolder}」` : "支持多选，直接入库不触发对话";
  await loadUploadList();
  await refreshStatus();
});

document.getElementById("btnOpenKey").addEventListener("click", () => {
  document.getElementById("keyModal").classList.remove("hidden");
});

document.getElementById("btnSubmitDoc").addEventListener("click", async () => {
  const title = document.getElementById("docTitleInput").value.trim();
  const category = document.getElementById("docCatInput").value.trim() || "custom";
  const content = document.getElementById("docBodyInput").value.trim();
  if (!title || content.length < 10) {
    alert("请填写文档标题及至少 10 个字符的 Markdown 正文");
    return;
  }
  const btn = document.getElementById("btnSubmitDoc");
  btn.disabled = true;
  btn.textContent = "正在分块并构建索引...";
  try {
    const res = await apiFetch("/api/documents", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ title, category, content }),
    });
    const data = await res.json();
    if (!res.ok) throw new Error(data.detail || "入库失败");
    document.getElementById("ingestModal").classList.add("hidden");
    document.getElementById("docTitleInput").value = "";
    document.getElementById("docBodyInput").value = "";
    await refreshStatus();
    await loadUploadList();
    alert(`入库成功！已自动切分为 ${data.added_chunks} 个带面包屑知识块（编号前缀 ${data.doc_id}），现在可以直接提问测试！`);
  } catch (err) {
    alert(err.message);
  } finally {
    btn.disabled = false;
    btn.textContent = "切分并重建双路索引";
  }
});

async function submitApiKey(apiKeyValue) {
  const res = await apiFetch("/api/config/apikey", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ api_key: apiKeyValue }),
  });
  const data = await res.json();
  if (!res.ok) {
    alert(data.detail || "保存失败");
    return;
  }
  document.getElementById("keyModal").classList.add("hidden");
  document.getElementById("apiKeyInput").value = "";
  await refreshStatus();
}

document.getElementById("btnSaveKey").addEventListener("click", () => {
  submitApiKey(document.getElementById("apiKeyInput").value.trim());
});

document.getElementById("btnClearKey").addEventListener("click", () => {
  submitApiKey("clear");
});


// 访问令牌登录
function showAuthGate(message) {
  const gate = document.getElementById("authGate");
  if (!gate) return;
  gate.classList.remove("hidden");
  const msg = document.getElementById("authGateMsg");
  if (msg && message) msg.textContent = message;
  const input = document.getElementById("authTokenInput");
  if (input) setTimeout(() => input.focus(), 50);
}

function hideAuthGate() {
  const gate = document.getElementById("authGate");
  if (gate) gate.classList.add("hidden");
}

async function submitAuthToken() {
  const input = document.getElementById("authTokenInput");
  const msg = document.getElementById("authGateMsg");
  const btn = document.getElementById("btnAuthLogin");
  const token = (input ? input.value : "").trim();
  if (!token) {
    if (msg) msg.textContent = "请输入访问令牌";
    return;
  }
  if (btn) {
    btn.disabled = true;
    btn.textContent = "验证中…";
  }
  try {
    const res = await fetch("/api/auth/login", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ token }),
    });
    const data = await res.json().catch(() => ({}));
    if (!res.ok) {
      if (msg) msg.textContent = data.detail || "访问令牌错误";
      return;
    }
    location.reload();
  } catch (err) {
    if (msg) msg.textContent = "登录请求失败，请重试";
  } finally {
    if (btn) {
      btn.disabled = false;
      btn.textContent = "进入";
    }
  }
}

const authLoginBtn = document.getElementById("btnAuthLogin");
if (authLoginBtn) authLoginBtn.addEventListener("click", submitAuthToken);
const authTokenInput = document.getElementById("authTokenInput");
if (authTokenInput) {
  authTokenInput.addEventListener("keydown", (event) => {
    if (event.key === "Enter") submitAuthToken();
  });
}
const lockBtn = document.getElementById("btnLock");
if (lockBtn) {
  lockBtn.addEventListener("click", async () => {
    try {
      await fetch("/api/auth/logout", { method: "POST" });
    } catch (err) {
      // 忽略网络错误，刷新后由服务端状态决定
    }
    location.reload();
  });
}

// 恢复上次会话
(function restoreActiveSession() {
  const activeId = localStorage.getItem(ACTIVE_SESSION_KEY);
  if (activeId && readSessions().some((s) => s.id === activeId)) {
    loadSession(activeId);
  } else {
    localStorage.removeItem(ACTIVE_SESSION_KEY);
    renderSessionList();
  }
})();

refreshStatus();
