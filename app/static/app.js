const NODES = ["planner", "executor", "critic", "reporter"];
const GUEST_EPHEMERAL_ID = `ge-${Date.now().toString(36)}-${Math.random().toString(36).slice(2, 10)}`;

let currentUserRole = null; // "admin" | "guest" | null
let authGateSelectedRole = "admin";
let authConfigState = { admin_configured: true, guest_configured: false };
let currentAgentMode = localStorage.getItem("lumina-workspace-mode") === "research" ? "research" : "chat";
let currentReportStyle = localStorage.getItem("lumina-report-style") || localStorage.getItem("deepsight-report-style") || "concise";
let webSearchEnabled = localStorage.getItem("lumina-web-search") === "1";
let deepThinkingEnabled = localStorage.getItem("lumina-deep-think") === "1";
let chatHistory = []; // [{ id, role: "user"|"assistant", content: "...", quoteExcerpt?: "...", reasoning?: "...", reasoningMs?: 0 }]
let currentSessionId = null;
let allowKeyUpdate = true;
const activeStreams = new Map(); // sessionId -> { sessionId, abortCtrl, reqCtx, ui, lastMetaHtml, lastBubbleHtml, deleted }
let activeFollowUp = null; // { msgId, excerpt, fullText }
let currentSessionUpdatedAt = 0;
let cloudSyncReady = false;
let adminLocalRestored = false;
let pinnedOrgansCache = [];
let allOrgansCache = [];
let pendingProposalsCache = [];
let activeStageOrganId = null;
let activeStageNonce = "";
let ambientAnimId = 0;

function isGuestRole() {
  return currentUserRole === "guest";
}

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
    ...(m && m.reasoning ? { reasoning: String(m.reasoning) } : {}),
    ...(m && m.reasoningMs ? { reasoningMs: Number(m.reasoningMs) || 0 } : {}),
  };
}

async function apiFetch(url, options = {}) {
  const mergedHeaders = {
    "X-Guest-Ephemeral-Id": GUEST_EPHEMERAL_ID,
    ...(options.headers || {}),
  };
  const res = await fetch(url, { credentials: "same-origin", ...options, headers: mergedHeaders });
  if (res.status === 401) {
    loadAuthConfigAndShowGate();
    throw new Error("需要访问令牌");
  }
  if (res.status === 403 && !String(url).includes("/api/config/apikey")) {
    const data = await res.clone().json().catch(() => null);
    const detail = data && data.detail ? String(data.detail) : "";
    if (detail.includes("ACCESS_TOKEN")) {
      loadAuthConfigAndShowGate(detail);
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
const elBtnDeepThink = document.getElementById("btnDeepThink");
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

let sessionsCache = [];

function readSessions() {
  if (currentUserRole !== "admin") return [];
  return sessionsCache;
}

function writeSessions(sessions) {
  if (currentUserRole !== "admin") {
    sessionsCache = [];
    return;
  }
  sessionsCache = Array.isArray(sessions) ? sessions.slice(0, MAX_SESSIONS) : [];
  try {
    localStorage.setItem(SESSION_LIST_KEY, JSON.stringify(sessionsCache));
  } catch (_) {}
}

const pendingSessionSaves = new Map(); // sessionId -> { timerId, record, retries }
const SESSION_SAVE_DEBOUNCE_MS = 220;
const STREAM_RENDER_INTERVAL_MS = 48;

async function flushSessionSaveToCloud(sessionId) {
  const entry = pendingSessionSaves.get(sessionId);
  if (!entry) return;
  if (entry.timerId) {
    clearTimeout(entry.timerId);
    entry.timerId = 0;
  }
  if (currentUserRole !== "admin" || !entry.record || !entry.record.id) {
    pendingSessionSaves.delete(sessionId);
    return;
  }
  const snap = entry.record;
  try {
    const res = await apiFetch(`/api/sessions/${encodeURIComponent(snap.id)}`, {
      method: "PUT",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        title: snap.title || "新会话",
        updatedAt: snap.updatedAt || Date.now(),
        baseRev: typeof snap.rev === "number" && snap.rev > 0 ? snap.rev : null,
        messages: snap.messages || [],
      }),
    });
    if (!res.ok) {
      throw new Error(`HTTP ${res.status}`);
    }
    const data = await res.json().catch(() => null);
    const saved = data && data.session ? data.session : null;
    // 若在请求飞行期间没有产生更新的待写快照，则移除队列并回写最新版本号 rev
    const latestPending = pendingSessionSaves.get(sessionId);
    if (latestPending && latestPending.record === snap) {
      pendingSessionSaves.delete(sessionId);
    }
    if (saved && saved.id) {
      const idx = sessionsCache.findIndex((s) => s.id === saved.id);
      if (idx >= 0) {
        const nextRev = Number(saved.rev || sessionsCache[idx].rev || 1);
        if (saved.merged && Array.isArray(saved.messages)) {
          sessionsCache[idx] = {
            ...sessionsCache[idx],
            title: saved.title || sessionsCache[idx].title,
            updatedAt: Number(saved.updatedAt || sessionsCache[idx].updatedAt),
            rev: nextRev,
            messages: saved.messages,
          };
          writeSessions(sessionsCache);
          renderSessionList();
          if (currentSessionId === saved.id && !activeStreams.has(saved.id)) {
            loadSession(saved.id, { closeDrawer: false });
          }
        } else {
          sessionsCache[idx] = { ...sessionsCache[idx], rev: nextRev };
          writeSessions(sessionsCache);
        }
      }
    }
  } catch (_) {
    // 瞬时断网时保留在 localStorage 缓存并进入指数退避重试队列（最多 2 次）
    const cur = pendingSessionSaves.get(sessionId);
    if (cur && cur.retries < 2) {
      cur.retries += 1;
      const delay = cur.retries === 1 ? 1500 : 4000;
      cur.timerId = setTimeout(() => flushSessionSaveToCloud(sessionId), delay);
    }
  }
}

function saveSessionToCloud(record, { immediate = false } = {}) {
  if (currentUserRole !== "admin" || !record || !record.id) return;
  const sid = record.id;
  const prev = pendingSessionSaves.get(sid);
  if (prev && prev.timerId) {
    clearTimeout(prev.timerId);
  }
  const entry = {
    record,
    retries: 0,
    timerId: 0,
  };
  pendingSessionSaves.set(sid, entry);
  if (immediate) {
    flushSessionSaveToCloud(sid);
  } else {
    entry.timerId = setTimeout(() => flushSessionSaveToCloud(sid), SESSION_SAVE_DEBOUNCE_MS);
  }
}

function deleteSessionFromCloud(sessionId) {
  if (sessionId && pendingSessionSaves.has(sessionId)) {
    const prev = pendingSessionSaves.get(sessionId);
    if (prev && prev.timerId) clearTimeout(prev.timerId);
    pendingSessionSaves.delete(sessionId);
  }
  if (currentUserRole !== "admin" || !sessionId) return;
  apiFetch(`/api/sessions/${encodeURIComponent(sessionId)}`, {
    method: "DELETE",
  }).catch(() => {});
}

async function syncCloudSessions({ reloadActive = false } = {}) {
  if (currentUserRole !== "admin") return;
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
  if (currentUserRole !== "admin") {
    return;
  }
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
  const idx = sessions.findIndex((s) => s.id === currentSessionId);
  const prevRev = idx >= 0 ? Number(sessions[idx].rev || 0) : 0;
  const record = {
    id: currentSessionId,
    title,
    updatedAt: now,
    rev: prevRev,
    messages: chatHistory.map((m) => ({
      id: m.id || makeMsgId(),
      role: m.role,
      content: m.content,
      ...(m.quoteExcerpt ? { quoteExcerpt: m.quoteExcerpt } : {}),
      ...(m.reasoning ? { reasoning: m.reasoning } : {}),
      ...(m.reasoningMs ? { reasoningMs: m.reasoningMs } : {}),
    })),
  };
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
  if (isGuestRole()) {
    if (elSessionCountMeta) elSessionCountMeta.textContent = "0";
    list.innerHTML = "";
    return;
  }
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

function buildThinkPanelHtml(reasoningText, { isThinking = false, reasoningMs = 0, open = false } = {}) {
  if (!reasoningText) return "";
  const sec = reasoningMs > 0 ? `（用时 ${(reasoningMs / 1000).toFixed(1)} 秒）` : "";
  const label = isThinking ? "💭 正在深度思考…" : `💭 已深度思考${sec}`;
  return `
    <details class="think-panel${isThinking ? " is-thinking" : ""}"${open ? " open" : ""}>
      <summary class="think-summary">
        <span class="think-summary-left"><span class="think-dot"></span><span>${escapeHtml(label)}</span></span>
        <span class="think-chevron">▸</span>
      </summary>
      <div class="think-body">${escapeHtml(reasoningText)}</div>
    </details>
  `;
}

function renderReplyWithThinking(replyMd, reasoningText = "", { isThinking = false, reasoningMs = 0, openThink = false, withCursor = false } = {}) {
  const thinkHtml = buildThinkPanelHtml(reasoningText, { isThinking, reasoningMs, open: openThink });
  let bodyHtml = replyMd ? renderMarkdown(replyMd) : (isThinking ? "" : "");
  if (withCursor) {
    bodyHtml = injectStreamCursor(bodyHtml);
  }
  return `${thinkHtml}${bodyHtml}`;
}

function appendAssistantBubble(text, msgId = "", reasoning = "", reasoningMs = 0) {
  const row = document.createElement("div");
  row.className = "msg-row assistant";
  row.innerHTML = `
    <div class="msg-meta">Lumina Agent</div>
    <div class="msg-bubble md-content">${renderReplyWithThinking(text, reasoning, { reasoningMs, openThink: false })}</div>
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
    else appendAssistantBubble(msg.content, msg.id, msg.reasoning || "", msg.reasoningMs || 0);
  }
  const live = activeStreams.get(id);
  if (live) {
    const attachedUI = createAssistantPlaceholder();
    if (live.lastMetaHtml) attachedUI.meta.innerHTML = live.lastMetaHtml;
    if (live.reqCtx.streamedText || live.reqCtx.reasoningText) {
      const stillThinking = Boolean(live.reqCtx.reasoningText && !live.reqCtx.streamedText);
      const keepOpen = live.reqCtx.userThinkToggled ? live.reqCtx.userThinkOpen : stillThinking;
      attachedUI.bubble.innerHTML = renderReplyWithThinking(
        live.reqCtx.streamedText,
        live.reqCtx.reasoningText,
        { isThinking: stillThinking, reasoningMs: live.reqCtx.reasoningMs, openThink: keepOpen, withCursor: !stillThinking }
      );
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
  if (currentUserRole === "admin") {
    localStorage.setItem(ACTIVE_SESSION_KEY, id);
  }
  renderSessionList();
  if (closeDrawer) closeSessionDrawer();
}

function startNewSession() {
  if (isGuestRole()) {
    stopGeneration();
    clearFollowUp();
    currentSessionId = null;
    currentSessionUpdatedAt = 0;
    chatHistory = [];
    setRunButtonStreaming(false);
    updateMemoryCounter();
    resetDagUI();
    resetEvidencePanel();
    showWelcome();
    renderSessionList();
    closeSessionDrawer();
    return;
  }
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

const LATEX_SYMBOLS = {
  alpha: "α", beta: "β", gamma: "γ", delta: "δ", epsilon: "ϵ", varepsilon: "ε",
  zeta: "ζ", eta: "η", theta: "θ", vartheta: "ϑ", iota: "ι", kappa: "κ",
  lambda: "λ", mu: "μ", nu: "ν", xi: "ξ", pi: "π", rho: "ρ", sigma: "σ",
  tau: "τ", upsilon: "υ", phi: "ϕ", varphi: "φ", chi: "χ", psi: "ψ", omega: "ω",
  Gamma: "Γ", Delta: "Δ", Theta: "Θ", Lambda: "Λ", Xi: "Ξ", Pi: "Π",
  Sigma: "Σ", Upsilon: "Υ", Phi: "Φ", Psi: "Ψ", Omega: "Ω",
  times: "×", cdot: "·", div: "÷", pm: "±", mp: "∓", ast: "∗", star: "⋆",
  leq: "≤", le: "≤", geq: "≥", ge: "≥", neq: "≠", ne: "≠", approx: "≈",
  equiv: "≡", sim: "∼", simeq: "≃", propto: "∝", ll: "≪", gg: "≫",
  infty: "∞", partial: "∂", nabla: "∇", ell: "ℓ", hbar: "ℏ",
  in: "∈", notin: "∉", ni: "∋", subset: "⊂", supset: "⊃",
  subseteq: "⊆", supseteq: "⊇", cup: "∪", cap: "∩", setminus: "∖",
  emptyset: "∅", varnothing: "∅", forall: "∀", exists: "∃", neg: "¬",
  land: "∧", lor: "∨", oplus: "⊕", otimes: "⊗", perp: "⊥", parallel: "∥",
  to: "→", rightarrow: "→", leftarrow: "←", leftrightarrow: "↔",
  Rightarrow: "⇒", Leftarrow: "⇐", Leftrightarrow: "⇔",
  implies: "⟹", iff: "⟺", mapsto: "↦", uparrow: "↑", downarrow: "↓",
  cdots: "⋯", ldots: "…", dots: "…", vdots: "⋮", ddots: "⋱",
  angle: "∠", triangle: "△", degree: "°", circ: "∘", prime: "′",
};

const LATEX_BIG_OPS = {
  sum: "∑", prod: "∏", coprod: "∐", int: "∫", iint: "∬", iiint: "∭",
  oint: "∮", bigcup: "⋃", bigcap: "⋂", bigoplus: "⨁", bigotimes: "⨂",
};

const LATEX_FUNCS = new Set([
  "log", "ln", "lg", "exp", "sin", "cos", "tan", "cot", "sec", "csc",
  "arcsin", "arccos", "arctan", "sinh", "cosh", "tanh",
  "lim", "max", "min", "sup", "inf", "arg", "det", "dim", "ker", "rank",
  "deg", "gcd", "lcm", "mod", "bmod", "Pr", "hom",
]);

const BLACKBOARD_MAP = {
  R: "ℝ", N: "ℕ", Z: "ℤ", Q: "ℚ", C: "ℂ", E: "𝔼", P: "ℙ", F: "𝔽", H: "ℍ", I: "𝕀",
};

function readLatexGroup(src, pos) {
  let i = pos;
  while (i < src.length && /\s/.test(src[i])) i += 1;
  if (i >= src.length) return { text: "", next: i };
  if (src[i] === "{") {
    let depth = 1;
    let j = i + 1;
    while (j < src.length && depth > 0) {
      if (src[j] === "\\" && j + 1 < src.length) {
        j += 2;
        continue;
      }
      if (src[j] === "{") depth += 1;
      else if (src[j] === "}") depth -= 1;
      j += 1;
    }
    return { text: src.slice(i + 1, Math.max(i + 1, j - 1)), next: j };
  }
  if (src[i] === "\\") {
    let j = i + 1;
    if (j < src.length && /[A-Za-z]/.test(src[j])) {
      while (j < src.length && /[A-Za-z]/.test(src[j])) j += 1;
    } else if (j < src.length) {
      j += 1;
    }
    return { text: src.slice(i, j), next: j };
  }
  return { text: src[i], next: i + 1 };
}

function renderLatexMatrix(envName, body) {
  const delims = {
    pmatrix: ["(", ")"],
    bmatrix: ["[", "]"],
    Bmatrix: ["{", "}"],
    vmatrix: ["|", "|"],
    Vmatrix: ["‖", "‖"],
    cases: ["{", ""],
    matrix: ["", ""],
    aligned: ["", ""],
    align: ["", ""],
  };
  const [ld, rd] = delims[envName] || ["", ""];
  const rawRows = body.split(/\\\\/).map((r) => r.trim()).filter(Boolean);
  const trs = rawRows.map((r) => {
    const cols = r.split("&").map((c) => `<td>${renderLatexMath(c.trim())}</td>`).join("");
    return `<tr>${cols}</tr>`;
  }).join("");
  return `<span class="m-matrix-wrap">${ld ? `<span class="m-delim">${escapeHtml(ld)}</span>` : ""}<table class="m-matrix"><tbody>${trs}</tbody></table>${rd ? `<span class="m-delim">${escapeHtml(rd)}</span>` : ""}</span>`;
}

function renderLatexMath(rawTex) {
  const src = String(rawTex || "").trim();
  if (!src) return "";
  let out = "";
  let i = 0;

  while (i < src.length) {
    const ch = src[i];
    if (/\s/.test(ch)) {
      out += " ";
      while (i < src.length && /\s/.test(src[i])) i += 1;
      continue;
    }

    if (ch === "{") {
      const grp = readLatexGroup(src, i);
      out += renderLatexMath(grp.text);
      i = grp.next;
      continue;
    }

    if (ch === "^" || ch === "_") {
      let supText = null;
      let subText = null;
      while (i < src.length && (src[i] === "^" || src[i] === "_")) {
        const kind = src[i];
        const grp = readLatexGroup(src, i + 1);
        if (kind === "^") supText = grp.text;
        else subText = grp.text;
        i = grp.next;
        while (i < src.length && /\s/.test(src[i])) i += 1;
      }
      if (supText !== null && subText !== null) {
        out += `<span class="m-scripts"><span>${renderLatexMath(supText)}</span><span>${renderLatexMath(subText)}</span></span>`;
      } else if (supText !== null) {
        out += `<sup>${renderLatexMath(supText)}</sup>`;
      } else if (subText !== null) {
        out += `<sub>${renderLatexMath(subText)}</sub>`;
      }
      continue;
    }

    if (ch === "\\") {
      if (i + 1 >= src.length) break;
      const nextCh = src[i + 1];
      if (!/[A-Za-z]/.test(nextCh)) {
        if (nextCh === "{" || nextCh === "}" || nextCh === "%" || nextCh === "_" || nextCh === "$") {
          out += escapeHtml(nextCh);
        } else if (nextCh === "|") {
          out += "‖";
        } else if (nextCh === "," || nextCh === ";" || nextCh === ":" || nextCh === " ") {
          out += "&thinsp;";
        } else if (nextCh === "\\") {
          out += "<br/>";
        }
        i += 2;
        continue;
      }

      let j = i + 1;
      while (j < src.length && /[A-Za-z]/.test(src[j])) j += 1;
      const cmd = src.slice(i + 1, j);
      i = j;

      if (cmd === "left" || cmd === "right") {
        while (i < src.length && /\s/.test(src[i])) i += 1;
        if (src.slice(i, i + 2) === "\\{" || src.slice(i, i + 2) === "\\}") {
          out += escapeHtml(src[i + 1]);
          i += 2;
        } else if (src.slice(i, i + 2) === "\\|") {
          out += "‖";
          i += 2;
        } else if (i < src.length) {
          if (src[i] !== ".") out += escapeHtml(src[i]);
          i += 1;
        }
        continue;
      }

      if (cmd === "begin") {
        const envGrp = readLatexGroup(src, i);
        const envName = envGrp.text.trim();
        const endTag = `\\end{${envName}}`;
        const endPos = src.indexOf(endTag, envGrp.next);
        if (endPos >= 0) {
          const inner = src.slice(envGrp.next, endPos);
          out += renderLatexMatrix(envName, inner);
          i = endPos + endTag.length;
          continue;
        }
      }

      if (cmd === "frac" || cmd === "dfrac" || cmd === "tfrac" || cmd === "cfrac") {
        const num = readLatexGroup(src, i);
        const den = readLatexGroup(src, num.next);
        out += `<span class="m-frac"><span class="m-num">${renderLatexMath(num.text)}</span><span class="m-den">${renderLatexMath(den.text)}</span></span>`;
        i = den.next;
        continue;
      }

      if (cmd === "binom") {
        const top = readLatexGroup(src, i);
        const bot = readLatexGroup(src, top.next);
        out += `<span class="m-matrix-wrap"><span class="m-delim">(</span><span class="m-scripts" style="font-size:0.9em"><span>${renderLatexMath(top.text)}</span><span>${renderLatexMath(bot.text)}</span></span><span class="m-delim">)</span></span>`;
        i = bot.next;
        continue;
      }

      if (cmd === "sqrt") {
        let rootHtml = "";
        while (i < src.length && /\s/.test(src[i])) i += 1;
        if (src[i] === "[") {
          const closeIdx = src.indexOf("]", i + 1);
          if (closeIdx > i) {
            rootHtml = `<span class="m-sqrt-root">${renderLatexMath(src.slice(i + 1, closeIdx))}</span>`;
            i = closeIdx + 1;
          }
        }
        const rad = readLatexGroup(src, i);
        out += `<span class="m-sqrt">${rootHtml}<span class="m-sqrt-sign">√</span><span class="m-radicand">${renderLatexMath(rad.text)}</span></span>`;
        i = rad.next;
        continue;
      }

      if (cmd === "text" || cmd === "textrm" || cmd === "mathrm" || cmd === "operatorname") {
        const grp = readLatexGroup(src, i);
        out += `<span class="m-text">${escapeHtml(grp.text)}</span>`;
        i = grp.next;
        continue;
      }

      if (cmd === "mathbf" || cmd === "boldsymbol" || cmd === "bm") {
        const grp = readLatexGroup(src, i);
        out += `<span class="m-bf">${renderLatexMath(grp.text)}</span>`;
        i = grp.next;
        continue;
      }

      if (cmd === "mathbb") {
        const grp = readLatexGroup(src, i);
        const rawKey = grp.text.trim();
        out += `<span class="m-bf">${escapeHtml(BLACKBOARD_MAP[rawKey] || rawKey)}</span>`;
        i = grp.next;
        continue;
      }

      if (cmd === "mathcal") {
        const grp = readLatexGroup(src, i);
        out += `<span class="m-cal">${escapeHtml(grp.text.trim())}</span>`;
        i = grp.next;
        continue;
      }

      if (cmd === "overline" || cmd === "bar") {
        const grp = readLatexGroup(src, i);
        out += `<span class="m-overline">${renderLatexMath(grp.text)}</span>`;
        i = grp.next;
        continue;
      }

      if (cmd === "hat" || cmd === "widehat" || cmd === "tilde" || cmd === "widetilde" || cmd === "vec" || cmd === "dot") {
        const marks = { hat: "^", widehat: "^", tilde: "~", widetilde: "~", vec: "→", dot: "˙" };
        const grp = readLatexGroup(src, i);
        out += `<span class="m-accent-wrap"><span class="m-accent-mark">${marks[cmd]}</span><span>${renderLatexMath(grp.text)}</span></span>`;
        i = grp.next;
        continue;
      }

      if (cmd === "quad" || cmd === "qquad") {
        out += cmd === "qquad" ? "&emsp;&emsp;" : "&emsp;";
        continue;
      }

      if (LATEX_BIG_OPS[cmd]) {
        out += `<span class="m-op">${LATEX_BIG_OPS[cmd]}</span>`;
        continue;
      }

      if (LATEX_FUNCS.has(cmd)) {
        out += `<span class="m-fn">${escapeHtml(cmd)}</span>`;
        continue;
      }

      if (LATEX_SYMBOLS[cmd]) {
        out += LATEX_SYMBOLS[cmd];
        continue;
      }

      out += `<span class="m-fn">${escapeHtml(cmd)}</span>`;
      continue;
    }

    if (/[A-Za-z]/.test(ch)) {
      out += `<span class="m-var">${ch}</span>`;
    } else if (/[0-9]/.test(ch)) {
      let k = i;
      while (k < src.length && /[0-9.]/.test(src[k])) k += 1;
      out += `<span class="m-num-lit">${escapeHtml(src.slice(i, k))}</span>`;
      i = k;
      continue;
    } else if (ch === "-") {
      out += "−";
    } else {
      out += escapeHtml(ch);
    }
    i += 1;
  }
  return out;
}

function formatInline(text) {
  let rawStr = String(text || "");
  const codeSlots = [];
  const mathSlots = [];

  // 1. 先保护行内代码 `...`，防止代码里的 $ 或 []() 被误解析
  rawStr = rawStr.replace(/`([^`]+)`/g, (_, code) => {
    const token = `\u0000CODE${codeSlots.length}\u0000`;
    codeSlots.push(`<code>${escapeHtml(code)}</code>`);
    return token;
  });

  // 2. 提取并渲染行内/单行数学公式 $$...$$、\[...\]、\(...\)、$...$（忽略 $100 货币写法）
  rawStr = rawStr.replace(/\$\$([^$]+)\$\$|\\\[([\s\S]+?)\\\]/g, (_, m1, m2) => {
    const token = `\u0000MATH${mathSlots.length}\u0000`;
    mathSlots.push(`<div class="math-display">${renderLatexMath(m1 || m2)}</div>`);
    return token;
  });
  rawStr = rawStr.replace(/\\\((.+?)\\\)|\$(?!\s)([^$\n]+?)(?<!\s)\$/g, (full, p1, p2) => {
    const expr = p1 !== undefined ? p1 : p2;
    if (p2 !== undefined && /^[0-9,.]+$/.test(expr)) {
      return full;
    }
    const token = `\u0000MATH${mathSlots.length}\u0000`;
    mathSlots.push(`<span class="math-inline">${renderLatexMath(expr)}</span>`);
    return token;
  });

  let s = escapeHtml(rawStr);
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
  s = s.replace(/\u0000MATH(\d+)\u0000/g, (_, idx) => mathSlots[Number(idx)] || "");
  return s.replace(/\u0000CODE(\d+)\u0000/g, (_, idx) => codeSlots[Number(idx)] || "");
}

function buildCodeBlockHtml(lang, codeText) {
  const safeLang = escapeHtml(lang || "code");
  return `<div class="code-block-wrap"><div class="code-block-head"><span class="code-lang">${safeLang}</span><button class="code-copy-btn" type="button" data-copy-code="1" title="仅复制这段代码">复制代码</button></div><pre class="code-block"><code>${escapeHtml(codeText)}</code></pre></div>`;
}

function renderMarkdown(md) {
  const lines = String(md || "").split(/\r?\n/);
  const html = [];
  let inUl = false;
  let inOl = false;
  let inCode = false;
  let codeLang = "code";
  let codeBuf = [];
  let inMathBlock = false;
  let mathEndToken = "$$";
  let mathBuf = [];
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
    const trimmed = raw.trim();
    if (trimmed.startsWith("```")) {
      if (!inCode) {
        closeBlocks();
        inCode = true;
        codeLang = trimmed.slice(3).trim().split(/\s+/)[0] || "code";
        codeBuf = [];
      } else {
        html.push(buildCodeBlockHtml(codeLang, codeBuf.join("\n")));
        inCode = false;
        codeLang = "code";
        codeBuf = [];
      }
      continue;
    }
    if (inCode) {
      codeBuf.push(raw);
      continue;
    }

    if (!inMathBlock && (trimmed === "$$" || trimmed === "\\[")) {
      closeBlocks();
      inMathBlock = true;
      mathEndToken = trimmed === "$$" ? "$$" : "\\]";
      mathBuf = [];
      continue;
    }
    if (inMathBlock) {
      if (trimmed === mathEndToken) {
        html.push(`<div class="math-display">${renderLatexMath(mathBuf.join(" "))}</div>`);
        inMathBlock = false;
        mathBuf = [];
      } else {
        mathBuf.push(raw);
      }
      continue;
    }

    const line = trimmed;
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
    } else if ((line.startsWith("$$") && line.endsWith("$$") && line.length > 4) || (line.startsWith("\\[") && line.endsWith("\\]") && line.length > 4)) {
      closeBlocks();
      html.push(`<div class="math-display">${renderLatexMath(line.slice(2, -2))}</div>`);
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
    html.push(buildCodeBlockHtml(codeLang, codeBuf.join("\n")));
  }
  if (inMathBlock && mathBuf.length) {
    html.push(`<div class="math-display">${renderLatexMath(mathBuf.join(" "))}</div>`);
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

function applyRoleUI(role) {
  currentUserRole = role === "guest" ? "guest" : "admin";
  const isGuest = currentUserRole === "guest";
  document.body.classList.toggle("is-guest-mode", isGuest);

  const elIngestNav = document.getElementById("btnOpenIngest");
  const elEvoNav = document.getElementById("btnOpenEvo");
  const elGuestNav = document.getElementById("btnOpenGuestConfig");
  const elFolderHead = document.getElementById("sidebarFolderHead");
  const elHistoryHead = document.getElementById("sidebarHistoryHead");
  const elSearchBtn = document.getElementById("btnSearchSessions");
  const elSyncNote = document.getElementById("sidebarSyncNote");
  const elDock = document.getElementById("organDockBar");
  const elStage = document.getElementById("organStagePanel");

  if (elIngestNav) elIngestNav.classList.toggle("hidden", isGuest);
  if (elEvoNav) elEvoNav.classList.toggle("hidden", isGuest);
  if (elBtnComposerKb) elBtnComposerKb.classList.toggle("hidden", isGuest);
  if (elGuestNav) elGuestNav.classList.toggle("hidden", isGuest);
  if (elFolderHead) elFolderHead.classList.toggle("hidden", isGuest);
  if (elSidebarFolderList) elSidebarFolderList.classList.toggle("hidden", isGuest);
  if (elHistoryHead) elHistoryHead.classList.toggle("hidden", isGuest);
  if (elSearchBtn) elSearchBtn.classList.toggle("hidden", isGuest);
  if (elSyncNote) elSyncNote.classList.toggle("hidden", isGuest);
  if (isGuest && elDock) elDock.classList.add("hidden");
  if (isGuest && elStage) elStage.classList.add("hidden");
  if (isGuest && elSessionSearchWrap) elSessionSearchWrap.classList.add("hidden");

  if (isGuest) {
    resetLuminaTheme();
    sessionsCache = [];
    renderSessionList();
  } else if (!adminLocalRestored) {
    adminLocalRestored = true;
    sessionsCache = readLocalSessions();
    const activeId = localStorage.getItem(ACTIVE_SESSION_KEY);
    if (!chatHistory.length && activeId && sessionsCache.some((s) => s.id === activeId)) {
      loadSession(activeId, { closeDrawer: false });
    } else {
      renderSessionList();
    }
  }
}

async function refreshStatus() {
  try {
    const res = await apiFetch("/api/status");
    const data = await res.json();
    hideAuthGate();
    applyRoleUI(data.role || "admin", data);
    if (data.is_live_llm) {
      elEngineBadge.textContent = `真实模型 · ${data.model}`;
      elEngineBadge.classList.add("live");
      if (elComposerModelText) elComposerModelText.textContent = data.model || "Lumina";
    } else {
      elEngineBadge.textContent = "离线 Mock";
      elEngineBadge.classList.remove("live");
      if (elComposerModelText) elComposerModelText.textContent = "离线 Mock";
    }
    syncFolderSelectors(isGuestRole() ? [] : (data.folders || []));
    allowKeyUpdate = !isGuestRole() && data.allow_key_update !== false;
    const keyBtn = document.getElementById("btnOpenKey");
    if (keyBtn) keyBtn.classList.toggle("hidden", !allowKeyUpdate);
    const lockBtn = document.getElementById("btnLock");
    if (lockBtn) lockBtn.classList.toggle("hidden", !data.auth_required && !isGuestRole());
    const guestTip = document.getElementById("guestModalStatus");
    if (guestTip && !isGuestRole()) {
      guestTip.textContent = data.guest_configured
        ? "当前状态：✅ 访客通道已开启。访客仅能使用隔离临时页面，无法查看管理员知识库与聊天记录。"
        : "当前状态：⚪ 访客通道未开启。设置下方访客密码后，访客即可在登录页选择「访客」进入。";
    }
    if (!isGuestRole()) {
      pinnedOrgansCache = Array.isArray(data.pinned_organs) ? data.pinned_organs : [];
      syncEvoDraftBadges(Number(data.evolved_draft_count || 0));
      renderOrganDockBar();
      if (data.active_theme && Object.keys(data.active_theme).length) {
        applyLuminaTheme(data.active_theme);
      } else {
        resetLuminaTheme();
      }
    }
    if (!isGuestRole() && !cloudSyncReady) {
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
  const match = renderedHtml.match(/(<\/(?:p|li|h3|h4|blockquote)>|<\/code><\/pre><\/div>|<\/code><\/pre>)\s*$/);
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
    reasoningText: "",
    reasoningStartedAt: 0,
    reasoningMs: 0,
    userThinkToggled: false,
    userThinkOpen: false,
    lastRenderAt: 0,
    renderTimerId: 0,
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
        deep_thinking: deepThinkingEnabled,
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
    if (reqCtx.renderTimerId) {
      clearTimeout(reqCtx.renderTimerId);
      reqCtx.renderTimerId = 0;
    }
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
        const partialReason = reqCtx.reasoningText.trim();
        if (partial || partialReason) {
          const finalPartial = partial || "（思考过程中已手动停止生成）";
          if (viewing && streamState.ui) {
            uiAppendStoppedTag(streamState.ui);
            streamState.ui.bubble.innerHTML = renderReplyWithThinking(finalPartial, partialReason, {
              reasoningMs: reqCtx.reasoningMs,
              openThink: !partial,
            });
          }
          finalizeAssistantReply(streamState, finalPartial, partialReason, reqCtx.reasoningMs);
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
    if (reqCtx.renderTimerId) {
      clearTimeout(reqCtx.renderTimerId);
      reqCtx.renderTimerId = 0;
    }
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

function finalizeAssistantReply(streamState, replyMarkdown, reasoningText = "", reasoningMs = 0) {
  const { reqCtx, sessionId } = streamState;
  if (reqCtx.finalized || streamState.deleted) return;
  reqCtx.finalized = true;
  if (reqCtx.renderTimerId) {
    clearTimeout(reqCtx.renderTimerId);
    reqCtx.renderTimerId = 0;
  }
  if (reqCtx.rafId) {
    cancelAnimationFrame(reqCtx.rafId);
    reqCtx.rafId = 0;
  }
  const cleanReasoning = String(reasoningText || reqCtx.reasoningText || "").trim();
  const cleanReasoningMs = Number(reasoningMs || reqCtx.reasoningMs || 0);
  const assistantMsgId = makeMsgId();
  const assistantMsg = {
    id: assistantMsgId,
    role: "assistant",
    content: replyMarkdown,
    ...(cleanReasoning ? { reasoning: cleanReasoning } : {}),
    ...(cleanReasoning && cleanReasoningMs > 0 ? { reasoningMs: cleanReasoningMs } : {}),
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

  if (isGuestRole()) {
    return;
  }

  // 用户已切到其他对话或新建窗口：将后台生成的完整回复静默写入原会话并同步云端
  const sessions = [...readSessions()];
  const idx = sessions.findIndex((s) => s.id === sessionId);
  const now = Date.now();
  if (idx >= 0) {
    const existing = sessions[idx];
    const nextMsgs = Array.isArray(existing.messages) ? [...existing.messages, assistantMsg] : [assistantMsg];
    const updated = {
      ...existing,
      updatedAt: now,
      rev: Number(existing.rev || 0),
      messages: nextMsgs,
    };
    sessions[idx] = updated;
    sessions.sort((a, b) => (b.updatedAt || 0) - (a.updatedAt || 0));
    writeSessions(sessions.slice(0, MAX_SESSIONS));
    renderSessionList();
    saveSessionToCloud(updated);
  }
}

function flushStreamRenderNow(streamState) {
  const { reqCtx, sessionId } = streamState;
  reqCtx.rafId = 0;
  reqCtx.renderTimerId = 0;
  if (reqCtx.finalized || currentSessionId !== sessionId || !streamState.ui) return;
  reqCtx.lastRenderAt = performance.now();
  const stickBottom = isChatNearBottom();
  const stillThinking = Boolean(reqCtx.reasoningText && !reqCtx.streamedText);
  const keepOpen = reqCtx.userThinkToggled ? reqCtx.userThinkOpen : stillThinking;
  streamState.ui.bubble.innerHTML = renderReplyWithThinking(reqCtx.streamedText, reqCtx.reasoningText, {
    isThinking: stillThinking,
    reasoningMs: reqCtx.reasoningMs,
    openThink: keepOpen,
    withCursor: !stillThinking,
  });
  if (stickBottom) {
    elChatStream.scrollTop = elChatStream.scrollHeight;
  }
}

function scheduleStreamRender(streamState) {
  const { reqCtx, sessionId } = streamState;
  if (reqCtx.rafId || reqCtx.renderTimerId || reqCtx.finalized || currentSessionId !== sessionId) return;
  const elapsed = performance.now() - (reqCtx.lastRenderAt || 0);
  if (elapsed >= STREAM_RENDER_INTERVAL_MS) {
    reqCtx.rafId = requestAnimationFrame(() => flushStreamRenderNow(streamState));
  } else {
    reqCtx.renderTimerId = setTimeout(() => {
      reqCtx.renderTimerId = 0;
      if (reqCtx.finalized || currentSessionId !== sessionId) return;
      reqCtx.rafId = requestAnimationFrame(() => flushStreamRenderNow(streamState));
    }, Math.max(8, STREAM_RENDER_INTERVAL_MS - elapsed));
  }
}

function handleStreamEvent(ev, streamState) {
  const { reqCtx, sessionId } = streamState;
  const viewing = currentSessionId === sessionId;
  const ui = viewing ? streamState.ui : null;

  if (ev.type === "route_decision") {
    const webBadge = ev.web_search ? `<span class="route-tag web">🌐 联网</span>` : "";
    const thinkBadge = ev.deep_thinking ? `<span class="route-tag think">💭 深度思考</span>` : "";
    if (ev.route === "chat") {
      streamState.lastMetaHtml = `<span class="route-tag chat">💬 对话模式</span>${webBadge}${thinkBadge}<span class="muted-text">${escapeHtml(ev.reason)}</span>`;
      if (!reqCtx.streamedText && !reqCtx.reasoningText) {
        streamState.lastBubbleHtml = `<span class="muted-text">${ev.deep_thinking ? "正在启动深度思考…" : (ev.web_search ? "正在联网检索并生成回复…" : "正在生成回复…")}</span>`;
      }
    } else {
      streamState.lastMetaHtml = `<span class="route-tag research">🔬 检索资料</span>${webBadge}${thinkBadge}<span class="muted-text">${escapeHtml(ev.reason)}</span>`;
      if (!reqCtx.streamedText && !reqCtx.reasoningText) {
        streamState.lastBubbleHtml = `<span class="muted-text">${ev.web_search ? "正在启动状态机联合检索知识库与实时互联网…" : "正在启动四节点状态机检索知识库…"}</span>`;
      }
    }
    if (viewing && ui) {
      elGraphStatusText.textContent = ev.reason;
      ui.meta.innerHTML = streamState.lastMetaHtml;
      if (!reqCtx.streamedText && !reqCtx.reasoningText) ui.bubble.innerHTML = streamState.lastBubbleHtml;
    }
  } else if (ev.type === "reasoning_delta") {
    if (ev.delta) {
      if (!reqCtx.reasoningStartedAt) reqCtx.reasoningStartedAt = performance.now();
      reqCtx.reasoningText += ev.delta;
      reqCtx.reasoningMs = Math.max(100, Math.round(performance.now() - reqCtx.reasoningStartedAt));
      if (viewing) scheduleStreamRender(streamState);
    }
  } else if (ev.type === "token_delta") {
    if (ev.delta) {
      if (reqCtx.reasoningStartedAt && !reqCtx.streamedText) {
        reqCtx.reasoningMs = Math.max(100, Math.round(performance.now() - reqCtx.reasoningStartedAt));
      }
      reqCtx.streamedText += ev.delta;
      if (viewing) scheduleStreamRender(streamState);
    }
  } else if (ev.type === "chat_reply") {
    const finalMd = ev.reply_markdown || reqCtx.streamedText;
    const finalReason = ev.reasoning_content || reqCtx.reasoningText;
    const finalReasonMs = ev.reasoning_ms || reqCtx.reasoningMs;
    const toolsHtml = (ev.used_tools || [])
      .map((t) => `<span class="tool-call-badge">🛠 已调用工具: ${escapeHtml(t.name)}</span>`)
      .join("");
    const webBadge = ev.web_search ? `<span class="route-tag web">🌐 联网开启</span>` : "";
    const thinkBadge = finalReason ? `<span class="route-tag think">💭 含思考过程</span>` : "";
    const routeLabel = ev.route === "vision" ? "👁 多模态视觉理解" : "💬 对话模式";
    streamState.lastMetaHtml = `<span class="route-tag chat">${routeLabel}</span>${webBadge}${thinkBadge}${toolsHtml}`;
    if (viewing && ui) {
      ui.meta.innerHTML = streamState.lastMetaHtml;
      ui.bubble.innerHTML = renderReplyWithThinking(finalMd, finalReason, {
        reasoningMs: finalReasonMs,
        openThink: reqCtx.userThinkToggled ? reqCtx.userThinkOpen : false,
      });
    }
    finalizeAssistantReply(streamState, finalMd, finalReason, finalReasonMs);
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
    const finalReason = ev.reasoning_content || reqCtx.reasoningText;
    const finalReasonMs = ev.reasoning_ms || reqCtx.reasoningMs;
    const vCount = (ev.verified_citations || []).length;
    const hCount = (ev.hallucinated_citations || []).length;
    const styleNames = { concise: "精简模式", audit: "审计模式", full: "全量模式" };
    const webBadge = ev.web_search ? `<span class="route-tag web">🌐 含实时联网</span>` : "";
    const thinkBadge = finalReason ? `<span class="route-tag think">💭 含思考过程</span>` : "";
    streamState.lastMetaHtml = `
      <span class="route-tag research">🔬 深度研究 · ${styleNames[currentReportStyle] || "精简模式"}</span>
      ${webBadge}
      ${thinkBadge}
      <span class="v-badge v-ok">已核验真实引用 ${vCount} 处</span>
      <span class="v-badge ${hCount > 0 ? "v-warn" : "v-ok"}">拦截幻觉引用 ${hCount} 处</span>
    `;
    if (viewing && ui) {
      elGraphStatusText.textContent = "研究完成 · 引用已校验";
      ui.meta.innerHTML = streamState.lastMetaHtml;
      ui.bubble.innerHTML = renderReplyWithThinking(finalMd, finalReason, {
        reasoningMs: finalReasonMs,
        openThink: reqCtx.userThinkToggled ? reqCtx.userThinkOpen : false,
      });
      renderEvidences(ev.text_evidences || [], ev.image_evidences || []);
    }
    finalizeAssistantReply(streamState, finalMd, finalReason, finalReasonMs);
  } else if (ev.type === "proposals_ready") {
    if (!isGuestRole() && Array.isArray(ev.proposals)) {
      pendingProposalsCache = ev.proposals;
      syncEvoDraftBadges(ev.proposals.length);
    }
  } else if (ev.type === "organ_evolved") {
    if (ev.organ && !isGuestRole()) {
      refreshStatus();
      if (viewing) {
        openOrganInStage(ev.organ);
      }
    }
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

// Agent 回复下方操作栏 & 代码块一键复制 & 深度思考手动展开记忆
elChatStream.addEventListener("click", async (e) => {
  const thinkSummary = e.target.closest("summary.think-summary");
  if (thinkSummary) {
    const det = thinkSummary.closest("details.think-panel");
    const row = thinkSummary.closest(".msg-row.assistant");
    if (det) {
      det.dataset.userToggled = "1";
      const nextOpen = !det.open;
      const live = currentSessionId ? activeStreams.get(currentSessionId) : null;
      if (live && live.ui && live.ui.row === row) {
        live.reqCtx.userThinkToggled = true;
        live.reqCtx.userThinkOpen = nextOpen;
      }
    }
    return;
  }

  const copyCodeBtn = e.target.closest("[data-copy-code]");
  if (copyCodeBtn) {
    const wrap = copyCodeBtn.closest(".code-block-wrap");
    const codeEl = wrap ? wrap.querySelector("pre.code-block code") : null;
    const ok = await copyTextToClipboard(codeEl ? codeEl.textContent : "");
    if (ok) {
      copyCodeBtn.classList.add("is-copied");
      copyCodeBtn.textContent = "✓ 已复制";
      setTimeout(() => {
        copyCodeBtn.classList.remove("is-copied");
        copyCodeBtn.textContent = "复制代码";
      }, 1800);
    }
    return;
  }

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

function syncDeepThinkButton() {
  if (!elBtnDeepThink) return;
  elBtnDeepThink.classList.toggle("active", deepThinkingEnabled);
  elBtnDeepThink.setAttribute("aria-pressed", deepThinkingEnabled ? "true" : "false");
}
syncDeepThinkButton();

if (elBtnDeepThink) {
  elBtnDeepThink.addEventListener("click", () => {
    deepThinkingEnabled = !deepThinkingEnabled;
    if (!isGuestRole()) {
      localStorage.setItem("lumina-deep-think", deepThinkingEnabled ? "1" : "0");
    }
    syncDeepThinkButton();
  });
}

if (elBtnWebSearch) {
  elBtnWebSearch.addEventListener("click", () => {
    webSearchEnabled = !webSearchEnabled;
    if (!isGuestRole()) {
      localStorage.setItem("lumina-web-search", webSearchEnabled ? "1" : "0");
    }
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


// 管理员 / 访客 双身份验证与访客密码管理
function setAuthGateError(text = "") {
  const msg = document.getElementById("authGateMsg");
  if (!msg) return;
  const clean = String(text || "").trim();
  msg.textContent = clean;
  msg.classList.toggle("hidden", !clean);
}

function syncAuthRoleUI() {
  const input = document.getElementById("authTokenInput");
  const btn = document.getElementById("btnAuthLogin");
  document.querySelectorAll("#authRoleTabs .auth-role-tab").forEach((tab) => {
    const active = tab.getAttribute("data-auth-role") === authGateSelectedRole;
    tab.classList.toggle("active", active);
    tab.setAttribute("aria-selected", active ? "true" : "false");
  });
  if (input) input.placeholder = "输入密码";
  if (btn) btn.textContent = "登录";
  if (authGateSelectedRole === "guest" && !authConfigState.guest_configured) {
    setAuthGateError("未设置访客密码");
    if (btn) btn.disabled = true;
  } else {
    setAuthGateError("");
    if (btn) btn.disabled = false;
  }
}

async function loadAuthConfigAndShowGate(customMessage = "") {
  try {
    const res = await fetch("/api/auth/config", { credentials: "same-origin" });
    if (res.ok) {
      const cfg = await res.json();
      authConfigState = {
        admin_configured: Boolean(cfg.admin_configured),
        guest_configured: Boolean(cfg.guest_configured),
      };
    }
  } catch (_) {}
  showAuthGate(customMessage);
}

function showAuthGate(message = "") {
  const gate = document.getElementById("authGate");
  if (!gate) return;
  gate.classList.remove("hidden");
  syncAuthRoleUI();
  if (message) setAuthGateError(message);
  const input = document.getElementById("authTokenInput");
  if (input) setTimeout(() => input.focus(), 50);
}

function hideAuthGate() {
  const gate = document.getElementById("authGate");
  if (gate) gate.classList.add("hidden");
}

document.querySelectorAll("#authRoleTabs .auth-role-tab").forEach((tab) => {
  tab.addEventListener("click", () => {
    authGateSelectedRole = tab.getAttribute("data-auth-role") === "guest" ? "guest" : "admin";
    const input = document.getElementById("authTokenInput");
    if (input) input.value = "";
    syncAuthRoleUI();
    if (input) input.focus();
  });
});

function wirePasswordEyeToggle(btnId, inputId) {
  const btn = document.getElementById(btnId);
  const input = document.getElementById(inputId);
  if (!btn || !input) return;
  btn.addEventListener("click", () => {
    const nextType = input.type === "password" ? "text" : "password";
    input.type = nextType;
    btn.textContent = nextType === "text" ? "隐藏" : "显示";
    input.focus();
  });
}
wirePasswordEyeToggle("btnToggleAuthPwd", "authTokenInput");
wirePasswordEyeToggle("btnToggleGuestPwd", "guestTokenInput");

async function submitAuthToken() {
  const input = document.getElementById("authTokenInput");
  const btn = document.getElementById("btnAuthLogin");
  const token = (input ? input.value : "").trim();
  if (!token) {
    setAuthGateError("请输入密码");
    return;
  }
  if (btn) {
    btn.disabled = true;
    btn.textContent = "登录中…";
  }
  try {
    const res = await fetch("/api/auth/login", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ role: authGateSelectedRole, token }),
    });
    const data = await res.json().catch(() => ({}));
    if (!res.ok) {
      setAuthGateError(data.detail || "密码错误");
      return;
    }
    location.reload();
  } catch (err) {
    setAuthGateError("登录失败，请重试");
  } finally {
    if (btn) {
      btn.disabled = false;
      btn.textContent = "登录";
    }
  }
}

const elBtnOpenGuestConfig = document.getElementById("btnOpenGuestConfig");
if (elBtnOpenGuestConfig) {
  elBtnOpenGuestConfig.addEventListener("click", () => {
    if (!isGuestRole()) {
      document.getElementById("guestModal").classList.remove("hidden");
    }
  });
}

async function submitGuestTokenUpdate(value) {
  try {
    const res = await apiFetch("/api/config/guest-token", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ guest_token: value }),
    });
    const data = await res.json().catch(() => ({}));
    if (!res.ok) {
      alert(data.detail || "保存访客密码失败");
      return;
    }
    document.getElementById("guestModal").classList.add("hidden");
    const inp = document.getElementById("guestTokenInput");
    if (inp) inp.value = "";
    await refreshStatus();
    alert(data.guest_configured ? "✓ 访客密码已保存生效！访客现在可在登录页选择「访客」进入隔离临时空间。" : "✓ 已关闭访客通道，所有已在线访客会话已立即失效。");
  } catch (err) {
    alert(err.message);
  }
}

const elBtnSaveGuestToken = document.getElementById("btnSaveGuestToken");
if (elBtnSaveGuestToken) {
  elBtnSaveGuestToken.addEventListener("click", () => {
    const val = (document.getElementById("guestTokenInput")?.value || "").trim();
    if (!val) {
      alert("请输入至少 4 位的访客密码");
      return;
    }
    submitGuestTokenUpdate(val);
  });
}
const elBtnDisableGuest = document.getElementById("btnDisableGuest");
if (elBtnDisableGuest) {
  elBtnDisableGuest.addEventListener("click", () => {
    submitGuestTokenUpdate("clear");
  });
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

renderSessionList();
refreshStatus();

// ============================================================================
// 自进化引擎前端控制器：两阶段提案（带真实原网址，感兴趣再制作）+ 主网页动态美化画布 + Iframe 沙箱通信桥
// ============================================================================

const SAFE_HEX_RE = /^#[0-9a-fA-F]{3,8}$/;

function stopAmbientCanvas() {
  if (ambientAnimId) {
    cancelAnimationFrame(ambientAnimId);
    ambientAnimId = 0;
  }
  const cvs = document.getElementById("luminaAmbientCanvas");
  if (cvs) {
    const ctx = cvs.getContext && cvs.getContext("2d");
    if (ctx) ctx.clearRect(0, 0, cvs.width || 0, cvs.height || 0);
    cvs.classList.add("hidden");
  }
  document.body.classList.remove("has-evolved-ambient");
}

function startAmbientCanvas(kind) {
  stopAmbientCanvas();
  if (!kind || kind === "none" || kind === "warm_paper") return;
  const cvs = document.getElementById("luminaAmbientCanvas");
  if (!cvs || !cvs.getContext) return;
  const ctx = cvs.getContext("2d");
  if (!ctx) return;

  cvs.classList.remove("hidden");
  document.body.classList.add("has-evolved-ambient");

  const resize = () => {
    cvs.width = window.innerWidth || 1280;
    cvs.height = window.innerHeight || 800;
  };
  resize();

  const items = Array.from({ length: kind === "rain" ? 55 : 28 }, (_, idx) => ({
    x: Math.random() * (cvs.width || 1280),
    y: Math.random() * (cvs.height || 800),
    r: 1.8 + (idx % 5) * 1.1,
    vx: (Math.random() - 0.5) * 0.45,
    vy: kind === "rain" ? 4.2 + Math.random() * 2.8 : 0.35 + Math.random() * 0.55,
    phase: Math.random() * Math.PI * 2,
  }));

  let t = 0;
  function tick() {
    t += 0.012;
    const w = cvs.width || 1280;
    const h = cvs.height || 800;
    ctx.clearRect(0, 0, w, h);

    if (kind === "aurora") {
      const blobs = [
        { x: w * (0.28 + Math.sin(t) * 0.12), y: h * (0.26 + Math.cos(t * 0.8) * 0.08), r: Math.max(w, h) * 0.38, c: "rgba(0, 113, 227, 0.11)" },
        { x: w * (0.72 + Math.cos(t * 0.7) * 0.12), y: h * (0.34 + Math.sin(t * 0.9) * 0.1), r: Math.max(w, h) * 0.36, c: "rgba(130, 87, 229, 0.09)" },
        { x: w * (0.5 + Math.sin(t * 0.6) * 0.15), y: h * (0.74 + Math.cos(t * 0.5) * 0.08), r: Math.max(w, h) * 0.34, c: "rgba(32, 201, 151, 0.08)" },
      ];
      for (const b of blobs) {
        const g = ctx.createRadialGradient(b.x, b.y, 10, b.x, b.y, b.r);
        g.addColorStop(0, b.c);
        g.addColorStop(1, "rgba(255,255,255,0)");
        ctx.fillStyle = g;
        ctx.fillRect(0, 0, w, h);
      }
    } else if (kind === "rain") {
      ctx.strokeStyle = "rgba(11, 114, 133, 0.18)";
      ctx.lineWidth = 1.1;
      for (const p of items) {
        ctx.beginPath();
        ctx.moveTo(p.x, p.y);
        ctx.lineTo(p.x - 1.5, p.y + 13);
        ctx.stroke();
        p.y += p.vy;
        p.x -= 0.2;
        if (p.y > h) { p.y = -15; p.x = Math.random() * w; }
      }
    } else {
      const color = kind === "sakura"
        ? "rgba(230, 95, 145, 0.22)"
        : kind === "snow"
        ? "rgba(120, 155, 205, 0.26)"
        : "rgba(0, 113, 227, 0.16)";
      ctx.fillStyle = color;
      for (const p of items) {
        ctx.beginPath();
        ctx.arc(p.x + Math.sin(t + p.phase) * 12, p.y, p.r, 0, Math.PI * 2);
        ctx.fill();
        p.y += p.vy;
        p.x += p.vx;
        if (p.y > h + 10) { p.y = -10; p.x = Math.random() * w; }
      }
    }
    ambientAnimId = requestAnimationFrame(tick);
  }
  ambientAnimId = requestAnimationFrame(tick);
}

function applyLuminaTheme(theme) {
  if (!theme || typeof theme !== "object" || isGuestRole()) return;
  const rootStyle = document.documentElement && document.documentElement.style;
  if (rootStyle) {
    if (theme.bg && SAFE_HEX_RE.test(String(theme.bg))) {
      rootStyle.setProperty("--bg", String(theme.bg));
    }
    if (theme.bg2 && SAFE_HEX_RE.test(String(theme.bg2))) {
      rootStyle.setProperty("--bg-2", String(theme.bg2));
    }
    if (theme.accent && SAFE_HEX_RE.test(String(theme.accent))) {
      rootStyle.setProperty("--accent-fill", String(theme.accent));
    }
  }
  if (theme.ambient) {
    if (theme.ambient === "warm_paper" && rootStyle && !theme.bg) {
      rootStyle.setProperty("--bg", "#fbf7ef");
      rootStyle.setProperty("--bg-2", "#f3ede0");
    }
    startAmbientCanvas(String(theme.ambient));
    if (theme.ambient !== "none") {
      document.body.classList.add("has-evolved-ambient");
    }
  }
}

function resetLuminaTheme() {
  const rootStyle = document.documentElement && document.documentElement.style;
  if (rootStyle && rootStyle.removeProperty) {
    rootStyle.removeProperty("--bg");
    rootStyle.removeProperty("--bg-2");
    rootStyle.removeProperty("--accent-fill");
  }
  stopAmbientCanvas();
}

function syncEvoDraftBadges(draftCount) {
  const n = Math.max(0, Number(draftCount || 0));
  for (const id of ["evoDraftBadge", "evoTabDraftCount"]) {
    const el = document.getElementById(id);
    if (el) {
      el.textContent = String(n);
      el.classList.toggle("hidden", n === 0);
    }
  }
}

function renderOrganDockBar() {
  const bar = document.getElementById("organDockBar");
  if (!bar) return;
  if (isGuestRole() || !pinnedOrgansCache.length) {
    bar.classList.add("hidden");
    bar.innerHTML = "";
    return;
  }
  bar.classList.remove("hidden");
  const pillsHtml = pinnedOrgansCache
    .map((o) => {
      const active = activeStageOrganId === o.id ? " active" : "";
      return `<button class="organ-pill${active}" type="button" data-open-organ="${escapeHtml(o.id)}" title="${escapeHtml(o.description || o.title)}"><span>${escapeHtml(o.icon || "🧬")}</span><span>${escapeHtml(o.title)}</span></button>`;
    })
    .join("");
  bar.innerHTML = `${pillsHtml}<button class="organ-pill is-add" type="button" data-open-evo-modal="1" title="打开进化舱">＋ 灵感</button>`;
}

function openOrganInStage(organ) {
  if (!organ || !organ.id || isGuestRole()) return;
  if (organ.theme && Object.keys(organ.theme).length) {
    applyLuminaTheme(organ.theme);
  }
  const stage = document.getElementById("organStagePanel");
  const frame = document.getElementById("activeOrganFrame");
  const titleEl = document.getElementById("organStageTitle");
  const srcLink = document.getElementById("organStageSourceLink");
  if (!stage || !frame) return;

  activeStageOrganId = organ.id;
  activeStageNonce = `n_${Date.now().toString(36)}_${Math.random().toString(36).slice(2, 10)}`;
  if (titleEl) titleEl.textContent = `${organ.icon || "🧬"} ${organ.title}`;
  if (srcLink) {
    const u = String(organ.source_url || "").trim();
    if (/^https?:\/\//i.test(u)) {
      srcLink.href = u;
      srcLink.textContent = "查看原灵感网址 ↗";
      srcLink.classList.remove("hidden");
    } else {
      srcLink.classList.add("hidden");
    }
  }
  stage.classList.remove("hidden");
  frame.style.height = "170px";
  frame.src = `/api/evolution/organs/${encodeURIComponent(organ.id)}/frame?nonce=${encodeURIComponent(activeStageNonce)}&t=${Date.now()}`;
  renderOrganDockBar();
}

function closeOrganStage() {
  const stage = document.getElementById("organStagePanel");
  const frame = document.getElementById("activeOrganFrame");
  activeStageOrganId = null;
  activeStageNonce = "";
  if (frame) frame.src = "about:blank";
  if (stage) stage.classList.add("hidden");
  renderOrganDockBar();
}

window.addEventListener("message", async (ev) => {
  const d = ev.data;
  if (!d || d.__luminaOrgan !== true) return;
  const frame = document.getElementById("activeOrganFrame");
  if (!frame || ev.source !== frame.contentWindow) return;
  if (!activeStageOrganId || d.organId !== activeStageOrganId || d.nonce !== activeStageNonce) return;

  if (d.method === "resize") {
    const h = Math.max(80, Math.min(Number((d.payload && d.payload.height) || 170), 560));
    frame.style.height = `${h}px`;
    return;
  }

  const reply = (result, error = "") => {
    if (!frame.contentWindow) return;
    frame.contentWindow.postMessage(
      {
        __luminaOrganReply: true,
        organId: d.organId,
        reqId: d.reqId,
        result,
        error,
      },
      "*"
    );
  };

  try {
    if (d.method === "call_skill") {
      const res = await apiFetch(`/api/evolution/organs/${encodeURIComponent(d.organId)}/invoke`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ params: (d.payload && d.payload.params) || {} }),
      });
      const json = await res.json().catch(() => ({}));
      if (!res.ok) throw new Error(json.detail || `HTTP ${res.status}`);
      reply(json.result || {});
    } else if (d.method === "set_state") {
      const res = await apiFetch(`/api/evolution/organs/${encodeURIComponent(d.organId)}/state`, {
        method: "PUT",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ state: (d.payload && d.payload.state) || {} }),
      });
      const json = await res.json().catch(() => ({}));
      if (!res.ok) throw new Error(json.detail || `HTTP ${res.status}`);
      reply({ ok: true });
    } else if (d.method === "apply_theme") {
      const themeObj = (d.payload && d.payload.theme) || {};
      applyLuminaTheme(themeObj);
      await apiFetch(`/api/evolution/organs/${encodeURIComponent(d.organId)}/theme`, {
        method: "PUT",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ theme: themeObj }),
      });
      reply({ ok: true });
    } else if (d.method === "reset_theme") {
      resetLuminaTheme();
      await apiFetch(`/api/evolution/organs/${encodeURIComponent(d.organId)}/theme`, {
        method: "PUT",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ theme: {} }),
      });
      reply({ ok: true });
    } else {
      reply(null, "未知的器官 RPC 方法");
    }
  } catch (err) {
    reply(null, err && err.message ? err.message : String(err));
  }
});

function switchEvoTab(tabName) {
  const panes = {
    discover: document.getElementById("evoPaneDiscover"),
    library: document.getElementById("evoPaneLibrary"),
    auto: document.getElementById("evoPaneAuto"),
  };
  Object.entries(panes).forEach(([k, el]) => {
    if (el) el.classList.toggle("hidden", k !== tabName);
  });
  document.querySelectorAll("#evoTabs [data-evo-tab]").forEach((btn) => {
    btn.classList.toggle("active", btn.getAttribute("data-evo-tab") === tabName);
  });
}

async function loadEvolutionOverview() {
  if (isGuestRole()) return;
  try {
    const res = await apiFetch("/api/evolution/overview");
    if (!res.ok) return;
    const data = await res.json();
    allOrgansCache = Array.isArray(data.organs) ? data.organs : [];
    pendingProposalsCache = Array.isArray(data.proposals) ? data.proposals : [];
    pinnedOrgansCache = allOrgansCache.filter((o) => o.status === "active" && o.pinned);
    const draftCount = pendingProposalsCache.length + allOrgansCache.filter((o) => o.status === "draft").length;
    syncEvoDraftBadges(draftCount);
    renderOrganDockBar();
    renderProposalCards();
    renderEvoLibraryList();
    applyAutoConfigToForm(data.auto_config || {});
  } catch (_) {}
}

function renderProposalCards() {
  const box = document.getElementById("evoProposalList");
  if (!box) return;
  if (!pendingProposalsCache.length) {
    box.innerHTML = `<div class="empty-small">点击上方「找新灵感」，仅从近 1 年内的 GitHub / B站新项目中挑选高实用工具与美化方案（附原网址），你感兴趣再制作。</div>`;
    return;
  }
  const catNames = {
    aesthetic: { text: "✨ 网页美化", cls: "cat-aesthetic" },
    utility: { text: "🛠️ 日常实用", cls: "cat-utility" },
    interactive: { text: "⚡ 趣味交互", cls: "cat-interactive" },
  };
  box.innerHTML = pendingProposalsCache
    .map((p) => {
      const catInfo = catNames[p.category] || catNames.utility;
      const platLabel = p.platform === "bilibili" ? "B站" : "GitHub";
      const hasUrl = p.source_url && /^https?:\/\//i.test(p.source_url);
      const urlBar = hasUrl
        ? `
          <div class="evo-prop-url-box">
            <span class="evo-prop-url-label" title="${escapeHtml(p.source_url)}">🔗 ${escapeHtml(platLabel)} 原灵感：${escapeHtml(p.source_title || p.source_url)}</span>
            <a class="evo-prop-url-link" href="${escapeHtml(p.source_url)}" target="_blank" rel="noopener noreferrer">打开原网址看看 ↗</a>
          </div>
        `
        : "";
      return `
        <div class="evo-prop-card" data-prop-card="${escapeHtml(p.id)}">
          <div class="evo-prop-head">
            <span class="evo-prop-title">${escapeHtml(p.icon || "✨")} ${escapeHtml(p.title)}</span>
            <span class="evo-cat-badge ${catInfo.cls}">${catInfo.text}</span>
          </div>
          <div class="evo-prop-what"><strong>这是干什么的：</strong>${escapeHtml(p.what_it_does || "")}</div>
          ${p.effect_preview ? `<div class="evo-prop-effect"><strong>装上后效果：</strong>${escapeHtml(p.effect_preview)}</div>` : ""}
          ${urlBar}
          <div class="evo-prop-actions">
            <button class="btn btn-ghost btn-xs" type="button" data-prop-act="dismiss" data-id="${escapeHtml(p.id)}">不感兴趣</button>
            <button class="btn btn-primary btn-xs" type="button" data-prop-act="build" data-id="${escapeHtml(p.id)}">感兴趣，开始制作</button>
          </div>
        </div>
      `;
    })
    .join("");
}

function applyAutoConfigToForm(cfg) {
  const sw = document.getElementById("evoAutoSwitch");
  const iv = document.getElementById("evoAutoInterval");
  const gh = document.getElementById("evoSrcGithub");
  const bi = document.getElementById("evoSrcBilibili");
  const bd = document.getElementById("evoDailyBudget");
  const st = document.getElementById("evoBudgetStatus");
  if (sw) sw.checked = Boolean(cfg.auto_enabled);
  if (iv && cfg.interval_hours) iv.value = String(cfg.interval_hours);
  if (Array.isArray(cfg.sources)) {
    if (gh) gh.checked = cfg.sources.includes("github");
    if (bi) bi.checked = cfg.sources.includes("bilibili");
  }
  if (bd && cfg.daily_token_budget) bd.value = String(cfg.daily_token_budget);
  if (st) {
    const used = Number(cfg.tokens_today || 0);
    const cap = Number(cfg.daily_token_budget || 12000);
    const drafts = Number(cfg.pending_drafts || 0);
    const note = cfg.last_auto_note ? ` · ${cfg.last_auto_note}` : "";
    st.textContent = `今日自动消耗 ${used.toLocaleString()} / ${cap.toLocaleString()} tokens · 待看灵感 ${drafts}/6${note}`;
  }
}

function renderEvoLibraryList() {
  const box = document.getElementById("evoOrganList");
  if (!box) return;
  if (!allOrgansCache.length) {
    box.innerHTML = `<div class="empty-small">还没有制作过任何器官。先在「发现灵感」挑一个感兴趣的点「开始制作」吧！</div>`;
    return;
  }
  const ordered = [...allOrgansCache].sort((a, b) => (b.updated_at || 0) - (a.updated_at || 0));
  box.innerHTML = ordered
    .map((o) => {
      const isActive = o.status === "active";
      const tagText = isActive ? (o.pinned ? "运行中 · 已置顶" : "运行中") : "已停用";
      const srcHtml = o.source_url && /^https?:\/\//i.test(o.source_url)
        ? ` · <a class="organ-source-link" href="${escapeHtml(o.source_url)}" target="_blank" rel="noopener noreferrer">原灵感网址 ↗</a>`
        : "";
      return `
        <div class="evo-organ-card">
          <div class="evo-organ-top">
            <span class="evo-organ-name">${escapeHtml(o.icon || "🧬")} ${escapeHtml(o.title)}</span>
            <span class="evo-organ-tag">${escapeHtml(tagText)}</span>
          </div>
          <div class="evo-organ-desc">${escapeHtml(o.description || "")}${srcHtml}</div>
          <div class="evo-organ-actions">
            ${isActive ? `<button class="btn btn-primary btn-xs" type="button" data-organ-act="open" data-id="${escapeHtml(o.id)}">打开</button>` : ""}
            ${isActive ? `<button class="btn btn-ghost btn-xs" type="button" data-organ-act="pin" data-id="${escapeHtml(o.id)}">${o.pinned ? "取消置顶" : "置顶"}</button>` : ""}
            <button class="btn btn-ghost btn-xs" type="button" data-organ-act="toggle" data-id="${escapeHtml(o.id)}">${isActive ? "停用" : "启用"}</button>
            <button class="btn btn-ghost btn-xs" type="button" data-organ-act="code" data-id="${escapeHtml(o.id)}">源码</button>
            <button class="btn btn-ghost btn-xs btn-destructive-text" type="button" data-organ-act="delete" data-id="${escapeHtml(o.id)}">卸载</button>
          </div>
        </div>
      `;
    })
    .join("");
}

async function fetchNewProposals({ modeOrigin = "manual", triggerBtn = null } = {}) {
  const hintEl = document.getElementById("evoGoalInput");
  const stepsBox = document.getElementById("evoLiveSteps");
  const btn = triggerBtn || document.getElementById("btnFindProposals");
  const origLabel = btn ? btn.textContent : "";

  const sources = [];
  if (document.getElementById("evoSrcGithub")?.checked !== false) sources.push("github");
  if (document.getElementById("evoSrcBilibili")?.checked !== false) sources.push("bilibili");

  if (btn) {
    btn.disabled = true;
    btn.textContent = "正在逛社区找灵感…";
  }
  if (stepsBox && modeOrigin === "manual") {
    stepsBox.classList.remove("hidden");
    stepsBox.innerHTML = `<div class="evo-step-line">正在从 GitHub 与 B站筛选近 1 年内的实用及美化新项目（约 5~10 秒）…</div>`;
  }

  try {
    const res = await apiFetch("/api/evolution/propose", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        hint: modeOrigin === "manual" ? ((hintEl ? hintEl.value : "").trim()) : "",
        sources: sources.length ? sources : ["github", "bilibili"],
        mode_origin: modeOrigin,
        replace_pending: modeOrigin === "manual",
      }),
    });
    const data = await res.json().catch(() => ({}));
    if (!res.ok) throw new Error(data.detail || `HTTP ${res.status}`);
    if (stepsBox) stepsBox.classList.add("hidden");
    await loadEvolutionOverview();
    switchEvoTab("discover");
  } catch (err) {
    if (stepsBox) {
      stepsBox.classList.remove("hidden");
      stepsBox.innerHTML = `<div class="evo-step-line"><strong>[提示]</strong><span>${escapeHtml(err.message || String(err))}</span></div>`;
    } else {
      alert(err.message || "获取灵感失败");
    }
  } finally {
    if (btn) {
      btn.disabled = false;
      btn.textContent = origLabel;
    }
  }
}

async function startBuildEvolution({ proposalId = "", directGoal = "", triggerBtn = null } = {}) {
  const stepsBox = document.getElementById("evoLiveSteps");
  const origLabel = triggerBtn ? triggerBtn.textContent : "";
  if (triggerBtn) {
    triggerBtn.disabled = true;
    triggerBtn.textContent = "正在写代码制作…";
  }
  if (stepsBox) {
    stepsBox.classList.remove("hidden");
    stepsBox.innerHTML = `<div class="evo-step-line">已确认！正在为你编写前后端代码并执行沙箱自测…</div>`;
  }

  try {
    const resp = await apiFetch("/api/evolution/evolve/stream", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        goal: directGoal,
        proposal_id: proposalId,
        sources: ["github", "bilibili"],
        forage_online: Boolean(!proposalId && directGoal),
      }),
    });
    if (!resp.ok || !resp.body) {
      const errData = await resp.json().catch(() => ({}));
      throw new Error(errData.detail || `HTTP ${resp.status}`);
    }
    const reader = resp.body.getReader();
    const decoder = new TextDecoder("utf-8");
    let buf = "";
    let evolvedOrgan = null;

    while (true) {
      const { value, done } = await reader.read();
      if (done) break;
      buf += decoder.decode(value, { stream: true });
      const parts = buf.split("\n\n");
      buf = parts.pop() || "";
      for (const block of parts) {
        const line = block.trim();
        if (!line.startsWith("data:")) continue;
        const ev = JSON.parse(line.slice(5).trim());
        if (ev.type === "evo_step" && stepsBox) {
          const item = document.createElement("div");
          item.className = "evo-step-line";
          item.innerHTML = `<strong>[${escapeHtml(String(ev.step || "").toUpperCase())}]</strong><span>${escapeHtml(ev.detail || "")}</span>`;
          stepsBox.appendChild(item);
          stepsBox.scrollTop = stepsBox.scrollHeight;
        } else if (ev.type === "evo_complete") {
          evolvedOrgan = ev.organ;
        } else if (ev.type === "evo_error") {
          throw new Error(ev.message || "制作自测未通过");
        }
      }
    }

    if (stepsBox) stepsBox.classList.add("hidden");
    await refreshStatus();
    await loadEvolutionOverview();
    if (evolvedOrgan) {
      const goalEl = document.getElementById("evoGoalInput");
      if (goalEl && directGoal) goalEl.value = "";
      document.getElementById("evoModal")?.classList.add("hidden");
      openOrganInStage(evolvedOrgan);
    }
  } catch (err) {
    if (stepsBox) {
      const failLine = document.createElement("div");
      failLine.className = "evo-step-line";
      failLine.innerHTML = `<strong>[拦截]</strong><span>${escapeHtml(err.message || String(err))}</span>`;
      stepsBox.appendChild(failLine);
    }
  } finally {
    if (triggerBtn) {
      triggerBtn.disabled = false;
      triggerBtn.textContent = origLabel;
    }
  }
}

const elBtnOpenEvo = document.getElementById("btnOpenEvo");
if (elBtnOpenEvo) {
  elBtnOpenEvo.addEventListener("click", async () => {
    if (isGuestRole()) return;
    document.getElementById("evoModal")?.classList.remove("hidden");
    await loadEvolutionOverview();
    switchEvoTab("discover");
  });
}

const elEvoTabs = document.getElementById("evoTabs");
if (elEvoTabs) {
  elEvoTabs.addEventListener("click", (e) => {
    const btn = e.target.closest("[data-evo-tab]");
    if (!btn) return;
    const tab = btn.getAttribute("data-evo-tab");
    switchEvoTab(tab);
    loadEvolutionOverview();
  });
}

const elBtnFindProposals = document.getElementById("btnFindProposals");
if (elBtnFindProposals) {
  elBtnFindProposals.addEventListener("click", () => {
    fetchNewProposals({ modeOrigin: "manual", triggerBtn: elBtnFindProposals });
  });
}

const elBtnDirectBuild = document.getElementById("btnDirectBuild");
if (elBtnDirectBuild) {
  elBtnDirectBuild.addEventListener("click", () => {
    const val = (document.getElementById("evoGoalInput")?.value || "").trim();
    if (!val) {
      alert("若想跳过灵感提案直接制作，请先在左侧输入框写明你要做的具体功能");
      return;
    }
    startBuildEvolution({ directGoal: val, triggerBtn: elBtnDirectBuild });
  });
}

const elEvoProposalList = document.getElementById("evoProposalList");
if (elEvoProposalList) {
  elEvoProposalList.addEventListener("click", async (e) => {
    const btn = e.target.closest("[data-prop-act]");
    if (!btn) return;
    const act = btn.getAttribute("data-prop-act");
    const pid = btn.getAttribute("data-id");
    if (!pid) return;

    if (act === "dismiss") {
      await apiFetch(`/api/evolution/proposals/${encodeURIComponent(pid)}`, { method: "DELETE" });
      await loadEvolutionOverview();
    } else if (act === "build") {
      await startBuildEvolution({ proposalId: pid, triggerBtn: btn });
    }
  });
}

const elOrganDockBar = document.getElementById("organDockBar");
if (elOrganDockBar) {
  elOrganDockBar.addEventListener("click", (e) => {
    const openBtn = e.target.closest("[data-open-organ]");
    if (openBtn) {
      const oid = openBtn.getAttribute("data-open-organ");
      if (activeStageOrganId === oid) {
        closeOrganStage();
        return;
      }
      const found = pinnedOrgansCache.find((x) => x.id === oid) || allOrgansCache.find((x) => x.id === oid);
      if (found) openOrganInStage(found);
      return;
    }
    if (e.target.closest("[data-open-evo-modal]")) {
      document.getElementById("evoModal")?.classList.remove("hidden");
      switchEvoTab("discover");
      loadEvolutionOverview();
    }
  });
}

const elBtnCloseOrganStage = document.getElementById("btnCloseOrganStage");
if (elBtnCloseOrganStage) elBtnCloseOrganStage.addEventListener("click", closeOrganStage);
const elBtnReloadOrganFrame = document.getElementById("btnReloadOrganFrame");
if (elBtnReloadOrganFrame) {
  elBtnReloadOrganFrame.addEventListener("click", () => {
    const cur = pinnedOrgansCache.find((x) => x.id === activeStageOrganId) || allOrgansCache.find((x) => x.id === activeStageOrganId);
    if (cur) openOrganInStage(cur);
  });
}

const elEvoOrganList = document.getElementById("evoOrganList");
if (elEvoOrganList) {
  elEvoOrganList.addEventListener("click", async (e) => {
    const btn = e.target.closest("[data-organ-act]");
    if (!btn) return;
    const act = btn.getAttribute("data-organ-act");
    const oid = btn.getAttribute("data-id");
    const org = allOrgansCache.find((x) => x.id === oid);
    if (!oid || !org) return;

    if (act === "open") {
      document.getElementById("evoModal")?.classList.add("hidden");
      openOrganInStage(org);
    } else if (act === "pin") {
      await apiFetch(`/api/evolution/organs/${encodeURIComponent(oid)}`, {
        method: "PATCH",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ pinned: !org.pinned }),
      });
      await loadEvolutionOverview();
    } else if (act === "toggle") {
      const nextStatus = org.status === "active" ? "disabled" : "active";
      await apiFetch(`/api/evolution/organs/${encodeURIComponent(oid)}`, {
        method: "PATCH",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ status: nextStatus }),
      });
      if (nextStatus === "disabled") {
        if (activeStageOrganId === oid) closeOrganStage();
        if (org.has_theme) resetLuminaTheme();
      }
      await refreshStatus();
      await loadEvolutionOverview();
    } else if (act === "delete") {
      if (!confirm(`确定彻底卸载「${org.title}」？`)) return;
      await apiFetch(`/api/evolution/organs/${encodeURIComponent(oid)}`, { method: "DELETE" });
      if (activeStageOrganId === oid) closeOrganStage();
      if (org.has_theme) resetLuminaTheme();
      await refreshStatus();
      await loadEvolutionOverview();
    } else if (act === "code") {
      const res = await apiFetch(`/api/evolution/organs/${encodeURIComponent(oid)}`);
      if (!res.ok) return;
      const detail = (await res.json()).organ || {};
      const drawer = document.getElementById("evoCodeDrawer");
      const titleEl = document.getElementById("evoCodeTitle");
      const preEl = document.getElementById("evoCodePre");
      if (drawer && titleEl && preEl) {
        titleEl.textContent = `${detail.title || oid} (${detail.slug}.py + UI)`;
        preEl.textContent = `# === Backend Skill (${detail.slug}.py) ===\n${detail.skill_code || "# 无后端代码"}\n\n/* === Frontend JS === */\n${detail.ui_js || ""}`;
        drawer.classList.remove("hidden");
      }
    }
  });
}

const elBtnCloseEvoCode = document.getElementById("btnCloseEvoCode");
if (elBtnCloseEvoCode) {
  elBtnCloseEvoCode.addEventListener("click", () => {
    document.getElementById("evoCodeDrawer")?.classList.add("hidden");
  });
}

const elBtnSaveEvoAuto = document.getElementById("btnSaveEvoAuto");
if (elBtnSaveEvoAuto) {
  elBtnSaveEvoAuto.addEventListener("click", async () => {
    const sources = [];
    if (document.getElementById("evoSrcGithub")?.checked) sources.push("github");
    if (document.getElementById("evoSrcBilibili")?.checked) sources.push("bilibili");
    const res = await apiFetch("/api/evolution/auto/config", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        auto_enabled: Boolean(document.getElementById("evoAutoSwitch")?.checked),
        interval_hours: Number(document.getElementById("evoAutoInterval")?.value || 24),
        sources: sources.length ? sources : ["github", "bilibili"],
        daily_token_budget: Number(document.getElementById("evoDailyBudget")?.value || 12000),
      }),
    });
    const data = await res.json().catch(() => ({}));
    if (res.ok && data.auto_config) {
      applyAutoConfigToForm(data.auto_config);
      elBtnSaveEvoAuto.textContent = "✓ 已保存";
      setTimeout(() => { elBtnSaveEvoAuto.textContent = "保存设置"; }, 1400);
    }
  });
}

const elBtnEvoAutoRunNow = document.getElementById("btnEvoAutoRunNow");
if (elBtnEvoAutoRunNow) {
  elBtnEvoAutoRunNow.addEventListener("click", () => {
    fetchNewProposals({ modeOrigin: "auto", triggerBtn: elBtnEvoAutoRunNow });
  });
}
