const NODES = ["planner", "executor", "critic", "reporter"];

let currentAgentMode = localStorage.getItem("lumina-workspace-mode") === "research" ? "research" : "chat";
let currentReportStyle = localStorage.getItem("lumina-report-style") || localStorage.getItem("deepsight-report-style") || "concise";
let chatHistory = []; // [{ role: "user"|"assistant", content: "..." }]
let currentSessionId = null;
let allowKeyUpdate = true;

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
const elKbBadge = document.getElementById("kbBadge");
const elQueryInput = document.getElementById("queryInput");
const elRetrievalMode = document.getElementById("retrievalMode");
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
const elAppShell = document.getElementById("appShell");
const elSessionOverlay = document.getElementById("sessionOverlay");
const elSidebarKbCount = document.getElementById("sidebarKbCount");
const elSessionCountMeta = document.getElementById("sessionCountMeta");
const elSessionSearchWrap = document.getElementById("sessionSearchWrap");
const elSessionSearchInput = document.getElementById("sessionSearchInput");
let sessionSearchQuery = "";

function setWorkspaceMode(mode, persist = true) {
  const next = mode === "research" ? "research" : "chat";
  currentAgentMode = next;
  if (persist) localStorage.setItem("lumina-workspace-mode", next);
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

// ---------------- 历史会话管理（localStorage） ----------------
const SESSION_LIST_KEY = "lumina-sessions";
const ACTIVE_SESSION_KEY = "lumina-active-session";
const MAX_SESSIONS = 30;

function readSessions() {
  try {
    const raw = JSON.parse(localStorage.getItem(SESSION_LIST_KEY) || localStorage.getItem("deepsight-sessions") || "[]");
    if (!Array.isArray(raw)) return [];
    return raw.filter((s) => s && s.id && Array.isArray(s.messages));
  } catch (err) {
    return [];
  }
}

function writeSessions(sessions) {
  localStorage.setItem(SESSION_LIST_KEY, JSON.stringify(sessions));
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
  if (!chatHistory.length) return;
  const sessions = readSessions();
  const firstUser = chatHistory.find((m) => m.role === "user");
  const title = (firstUser ? firstUser.content : "新会话").replace(/\s+/g, " ").trim().slice(0, 22) || "新会话";
  if (!currentSessionId) {
    currentSessionId = `s-${Date.now()}-${Math.random().toString(36).slice(2, 7)}`;
  }
  const record = {
    id: currentSessionId,
    title,
    updatedAt: Date.now(),
    messages: chatHistory.map((m) => ({ role: m.role, content: m.content })),
  };
  const idx = sessions.findIndex((s) => s.id === currentSessionId);
  if (idx >= 0) sessions[idx] = record;
  else sessions.unshift(record);
  sessions.sort((a, b) => (b.updatedAt || 0) - (a.updatedAt || 0));
  writeSessions(sessions.slice(0, MAX_SESSIONS));
  localStorage.setItem(ACTIVE_SESSION_KEY, currentSessionId);
  renderSessionList();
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
    const metaTitle = `${s.title || "未命名会话"} (${formatSessionTime(s.updatedAt)} · ${turns} 轮)`;
    return `
      <div class="session-item${active}" data-session-id="${escapeHtml(s.id)}" role="button" tabindex="0" title="${escapeHtml(metaTitle)}">
        <div class="session-item-main">
          <div class="session-title">${escapeHtml(s.title || "未命名会话")}</div>
        </div>
        <button class="session-del" type="button" data-delete-session="${escapeHtml(s.id)}" title="删除对话" aria-label="删除对话">🗑</button>
      </div>`;
  }).join("");
}

function appendAssistantBubble(text) {
  const row = document.createElement("div");
  row.className = "msg-row assistant";
  row.innerHTML = `
    <div class="msg-meta">Lumina Agent</div>
    <div class="msg-bubble md-content">${renderMarkdown(text)}</div>
  `;
  elChatStream.appendChild(row);
  syncEmptyState();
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

function loadSession(id) {
  const session = readSessions().find((s) => s.id === id);
  if (!session) return;
  currentSessionId = id;
  chatHistory = session.messages.map((m) => ({ role: m.role, content: m.content }));
  elChatStream.innerHTML = "";
  for (const msg of chatHistory) {
    if (msg.role === "user") appendUserBubble(msg.content);
    else appendAssistantBubble(msg.content);
  }
  if (!chatHistory.length) showWelcome();
  updateMemoryCounter();
  resetDagUI();
  resetEvidencePanel();
  localStorage.setItem(ACTIVE_SESSION_KEY, id);
  renderSessionList();
  closeSessionDrawer();
}

function startNewSession() {
  persistCurrentSession();
  currentSessionId = null;
  chatHistory = [];
  localStorage.removeItem(ACTIVE_SESSION_KEY);
  updateMemoryCounter();
  resetDagUI();
  resetEvidencePanel();
  showWelcome();
  renderSessionList();
  closeSessionDrawer();
}

function deleteSession(id) {
  if (!confirm("删除该历史会话？此操作无法撤销。")) return;
  const sessions = readSessions().filter((s) => s.id !== id);
  writeSessions(sessions);
  if (currentSessionId === id) {
    currentSessionId = null;
    chatHistory = [];
    localStorage.removeItem(ACTIVE_SESSION_KEY);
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
  // 支持报告内直接渲染 ![标题](/uploads/xxx.png) 图片陈列
  s = s.replace(/!\[([^\]]*)\]\(((?:\/uploads\/|\/assets\/)[A-Za-z0-9_./-]+)\)/g, (_, alt, url) => {
    return `<img class="inline-report-img" src="${url}" alt="${alt}" />`;
  });
  s = s.replace(/`([^`]+)`/g, "<code>$1</code>");
  s = s.replace(/\*\*([^*]+)\*\*/g, "<strong>$1</strong>");
  s = s.replace(/~~([^~]+)~~/g, "<del>$1</del>");
  s = s.replace(/\[((?:DOC|IMG|USR)-[A-Za-z0-9_#-]+)\]/g, (_, cid) => {
    return `<span class="cite-pill" data-cid="${cid}" title="点击定位右侧证据卡片">[${cid}]</span>`;
  });
  return s;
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
  const turns = Math.floor(chatHistory.length / 2);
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
    const kbText = `${data.text_chunk_count} 文本 · ${data.image_chunk_count} 图像`;
    elKbBadge.textContent = kbText;
    if (elSidebarKbCount) elSidebarKbCount.textContent = kbText;
    allowKeyUpdate = data.allow_key_update !== false;
    const keyBtn = document.getElementById("btnOpenKey");
    if (keyBtn) keyBtn.classList.toggle("hidden", !allowKeyUpdate);
    const lockBtn = document.getElementById("btnLock");
    if (lockBtn) lockBtn.classList.toggle("hidden", !data.auth_required);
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
    elTextEvidenceList.innerHTML = textEvs.map((ev) => `
      <div class="ev-card" id="ev-${escapeHtml(ev.chunk_id)}">
        <div class="ev-top">
          <span class="ev-id">[${escapeHtml(ev.chunk_id)}]</span>
          <div class="rank-pills">
            <span class="r-pill r-rrf">RRF ${Number(ev.score).toFixed(5)}</span>
            <span class="r-pill">BM25 #${ev.bm25_rank ?? "-"}</span>
            <span class="r-pill">Vec #${ev.vector_rank ?? "-"}</span>
          </div>
        </div>
        <div class="ev-content">${escapeHtml(ev.content)}</div>
      </div>
    `).join("");
  }
}

function appendUserBubble(text, images = [], docNames = []) {
  const row = document.createElement("div");
  row.className = "msg-row user";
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
    ${imgs}
    ${docs}
    ${bubble}
  `;
  elChatStream.appendChild(row);
  syncEmptyState();
  elChatStream.scrollTop = elChatStream.scrollHeight;
}

// ---------------- 附件上传：点击 / 拖拽 / 粘贴 ----------------
let pendingAttachments = []; // [{file_id, kind, url, filename, ingested}]
const elAttachBar = document.getElementById("attachBar");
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

async function sendMessage() {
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

  elQueryInput.value = "";
  autoResizeTextarea();
  resetDagUI();
  const attachmentIds = [...imageAtts, ...docAtts].map((a) => a.file_id);
  const historyUserLabel = query || `[发送附件: ${[...imageAtts, ...docAtts].map((a) => a.filename).join(", ")}]`;
  const forceMode = docAtts.length ? "research" : currentAgentMode;
  if (forceMode === "research" && currentAgentMode !== "research") {
    setWorkspaceMode("research");
  }
  appendUserBubble(
    query,
    imageAtts.map((a) => a.url),
    docAtts.map((a) => a.filename)
  );
  pendingAttachments = [];
  renderAttachBar();
  const assistantUI = createAssistantPlaceholder();

  elBtnRun.disabled = true;
  elBtnRun.classList.add("loading");

  try {
    const resp = await apiFetch("/api/agent/stream", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        query,
        agent_mode: forceMode,
        retrieval_mode: elRetrievalMode.value,
        report_style: currentReportStyle,
        max_iterations: 2,
        history: chatHistory.slice(-12),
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
        handleStreamEvent(payload, historyUserLabel, assistantUI);
      }
    }
  } catch (err) {
    assistantUI.bubble.innerHTML = `<span class="muted-text">请求异常: ${escapeHtml(err.message)}</span>`;
  } finally {
    elBtnRun.disabled = false;
    elBtnRun.classList.remove("loading");
    elChatStream.scrollTop = elChatStream.scrollHeight;
  }
}

function handleStreamEvent(ev, userQuery, ui) {
  if (ev.type === "route_decision") {
    elGraphStatusText.textContent = ev.reason;
    if (ev.route === "chat") {
      ui.meta.innerHTML = `<span class="route-tag chat">💬 对话模式</span><span class="muted-text">${escapeHtml(ev.reason)}</span>`;
      ui.bubble.innerHTML = `<span class="muted-text">正在结合上下文生成回复...</span>`;
    } else {
      ui.meta.innerHTML = `<span class="route-tag research">🔬 检索资料</span><span class="muted-text">${escapeHtml(ev.reason)}</span>`;
      ui.bubble.innerHTML = `<span class="muted-text">正在启动四节点状态机检索知识库...</span>`;
    }
  } else if (ev.type === "chat_reply") {
    const toolsHtml = (ev.used_tools || [])
      .map((t) => `<span class="tool-call-badge">🛠 已调用工具: ${escapeHtml(t.name)}</span>`)
      .join("");
    const routeLabel = ev.route === "vision" ? "👁 多模态视觉理解" : "💬 对话模式";
    ui.meta.innerHTML = `<span class="route-tag chat">${routeLabel}</span>${toolsHtml}`;
    ui.bubble.innerHTML = renderMarkdown(ev.reply_markdown);

    chatHistory.push({ role: "user", content: userQuery });
    chatHistory.push({ role: "assistant", content: ev.reply_markdown });
    updateMemoryCounter();
    persistCurrentSession();
  } else if (ev.type === "node_start") {
    const nodeEl = document.getElementById(`node-${ev.node}`);
    if (nodeEl) {
      nodeEl.classList.remove("done");
      nodeEl.classList.add("running");
    }
    elGraphStatusText.textContent = `Step ${ev.step_index} · ${ev.node}`;
    ui.bubble.innerHTML = `<span class="muted-text">状态机运行中 -> 当前节点: <strong>${escapeHtml(ev.node.toUpperCase())}</strong> ...</span>`;
  } else if (ev.type === "node_end") {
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
  } else if (ev.type === "final_report") {
    const vCount = (ev.verified_citations || []).length;
    const hCount = (ev.hallucinated_citations || []).length;
    const styleNames = { concise: "精简模式", audit: "审计模式", full: "全量模式" };
    elGraphStatusText.textContent = "研究完成 · 引用已校验";
    ui.meta.innerHTML = `
      <span class="route-tag research">🔬 深度研究 · ${styleNames[currentReportStyle] || "精简模式"}</span>
      <span class="v-badge v-ok">已核验真实引用 ${vCount} 处</span>
      <span class="v-badge ${hCount > 0 ? "v-warn" : "v-ok"}">拦截幻觉引用 ${hCount} 处</span>
    `;
    ui.bubble.innerHTML = renderMarkdown(ev.report_markdown);
    renderEvidences(ev.text_evidences || [], ev.image_evidences || []);

    chatHistory.push({ role: "user", content: userQuery });
    chatHistory.push({ role: "assistant", content: ev.report_markdown });
    updateMemoryCounter();
    persistCurrentSession();
  } else if (ev.type === "error") {
    ui.bubble.innerHTML = `<span class="muted-text">服务端报错：${escapeHtml(ev.message)}</span>`;
  }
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

// 输入框内快捷按钮：知识库 & 模型设置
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

// 点击报告角标自动切到「检索资料」模式并高亮右侧证据卡片
document.addEventListener("click", (e) => {
  const pill = e.target.closest(".cite-pill");
  if (pill) {
    const cid = pill.getAttribute("data-cid");
    setWorkspaceMode("research");
    const target = document.getElementById(`ev-${cid}`);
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
elBtnRun.addEventListener("click", sendMessage);
elQueryInput.addEventListener("keydown", (e) => {
  if (e.key === "Enter" && !e.shiftKey) {
    e.preventDefault();
    sendMessage();
  }
});

setWorkspaceMode(currentAgentMode, false);
syncEmptyState();

// 文档管理：列出 / 删除已上传与内置示例文档
async function loadUploadList() {
  const box = document.getElementById("uploadList");
  const countEl = document.getElementById("docListCount");
  const restoreBtn = document.getElementById("btnRestoreSeeds");
  if (!box) return;
  box.innerHTML = `<div class="empty-small">加载中…</div>`;
  try {
    const res = await apiFetch("/api/uploads");
    const data = await res.json();
    if (!res.ok) throw new Error(data.detail || "加载失败");
    const items = data.items || [];
    countEl.textContent = items.length;
    if (restoreBtn) {
      restoreBtn.classList.toggle("hidden", !data.has_deleted_seeds);
    }
    if (!items.length) {
      box.innerHTML = `<div class="empty-small">当前知识库为空（0 文本 · 0 图像），可上传文件或点击右上「恢复示例」</div>`;
      return;
    }
    box.innerHTML = items.map((it) => {
      const icon = it.kind === "image" ? "🖼" : "📄";
      const source = it.type === "file" ? "文件上传" : (it.type === "seed" ? "内置示例" : "文本导入");
      const lookupId = it.doc_id || it.file_id || "";
      return `
        <div class="upload-item" data-view-id="${escapeHtml(lookupId)}" role="button" tabindex="0" title="点击查看内容">
          <span class="upload-icon">${icon}</span>
          <div class="upload-item-main">
            <div class="upload-item-name" title="${escapeHtml(it.filename || "")}">[${escapeHtml(it.doc_id || "")}] ${escapeHtml(it.filename || "未命名")}</div>
            <div class="upload-item-meta">${source} · ${Number(it.chunks) || 0} 块</div>
          </div>
          <div class="upload-actions">
            <button class="upload-view-btn" type="button" data-view-id="${escapeHtml(lookupId)}" title="查看内容">查看</button>
            <button class="upload-del" type="button" title="删除该文档"
              data-del-type="${it.type}" data-file-id="${escapeHtml(it.file_id || "")}"
              data-doc-id="${escapeHtml(it.doc_id || "")}">🗑</button>
          </div>
        </div>`;
    }).join("");
  } catch (err) {
    countEl.textContent = "0";
    box.innerHTML = `<div class="empty-small">加载失败：${escapeHtml(err.message)}</div>`;
  }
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
  idEl.textContent = lookupId;
  metaEl.textContent = "正在读取知识库内容…";
  linkEl.classList.add("hidden");
  bodyEl.innerHTML = `<div class="empty-small">加载中…</div>`;

  try {
    const res = await apiFetch(`/api/documents/${encodeURIComponent(lookupId)}`);
    const data = await res.json();
    if (!res.ok) throw new Error(data.detail || "读取失败");

    const sourceLabel = data.type === "file" ? "文件上传" : (data.type === "seed" ? "内置示例" : "文本导入");
    titleEl.textContent = data.title || data.doc_id || "文档预览";
    idEl.textContent = data.doc_id || lookupId;
    metaEl.textContent = `${sourceLabel} · 分类: ${data.category || "default"} · 共 ${data.chunk_count || 0} 个知识块`;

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
            (c) => `
          <div class="preview-chunk-card">
            <div class="preview-chunk-head">
              <span class="ev-id">[${escapeHtml(c.chunk_id)}]</span>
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
  document.getElementById("ingestModal").classList.remove("hidden");
  loadUploadList();
});

document.getElementById("btnRefreshDocs").addEventListener("click", loadUploadList);

document.getElementById("btnClearAllDocs").addEventListener("click", async () => {
  if (!confirm("确定清空知识库中的全部文档（含内置示例与上传文件）？当前对话也会自动开启新会话以彻底隔离旧文件上下文。")) return;
  const btn = document.getElementById("btnClearAllDocs");
  btn.disabled = true;
  try {
    const res = await apiFetch("/api/kb/clear", { method: "POST" });
    const data = await res.json();
    if (!res.ok) throw new Error(data.detail || "清空失败");
    startNewSession();
    await loadUploadList();
    await refreshStatus();
  } catch (err) {
    alert(err.message);
  } finally {
    btn.disabled = false;
  }
});

document.getElementById("btnRestoreSeeds").addEventListener("click", async () => {
  const btn = document.getElementById("btnRestoreSeeds");
  btn.disabled = true;
  try {
    const res = await apiFetch("/api/kb/restore-seeds", { method: "POST" });
    const data = await res.json();
    if (!res.ok) throw new Error(data.detail || "恢复失败");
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
    openDocumentPreview(viewTarget.getAttribute("data-view-id"));
  }
});

elUploadListBox.addEventListener("keydown", (e) => {
  if (e.key === "Enter" || e.key === " ") {
    const item = e.target.closest(".upload-item[data-view-id]");
    if (item && !e.target.closest("[data-del-type]")) {
      e.preventDefault();
      openDocumentPreview(item.getAttribute("data-view-id"));
    }
  }
});

// 点击预览弹窗遮罩或按 Esc 关闭预览弹窗
const elDocPreviewModal = document.getElementById("docPreviewModal");
if (elDocPreviewModal) {
  elDocPreviewModal.addEventListener("click", (e) => {
    if (e.target === elDocPreviewModal) {
      elDocPreviewModal.classList.add("hidden");
    }
  });
}
document.addEventListener("keydown", (e) => {
  if (e.key === "Escape") {
    if (elDocPreviewModal && !elDocPreviewModal.classList.contains("hidden")) {
      elDocPreviewModal.classList.add("hidden");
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
  btn.disabled = true;
  let okCount = 0;
  for (const f of files) {
    hint.textContent = `正在上传并入库: ${f.name} …`;
    const fd = new FormData();
    fd.append("file", f, f.name);
    fd.append("ingest", "true");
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
  hint.textContent = okCount ? `✓ 已成功入库 ${okCount} 个文件` : "支持多选，直接入库不触发对话";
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
