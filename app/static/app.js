const NODES = ["planner", "executor", "critic", "reporter"];

const elEngineBadge = document.getElementById("engineBadge");
const elKbBadge = document.getElementById("kbBadge");
const elQueryInput = document.getElementById("queryInput");
const elRetrievalMode = document.getElementById("retrievalMode");
const elBtnRun = document.getElementById("btnRun");
const elGraphStatusText = document.getElementById("graphStatusText");
const elSubQueryBox = document.getElementById("subQueryBox");
const elReportContainer = document.getElementById("reportContainer");
const elVerifyBadges = document.getElementById("verifyBadges");
const elTextEvidenceList = document.getElementById("textEvidenceList");
const elImageEvidenceList = document.getElementById("imageEvidenceList");
const elDocCountBadge = document.getElementById("docCountBadge");
const elImgCountBadge = document.getElementById("imgCountBadge");
const elTraceList = document.getElementById("traceList");
const elTraceSummaryTag = document.getElementById("traceSummaryTag");

function escapeHtml(str) {
  return String(str || "")
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;");
}

function formatInline(text) {
  let s = escapeHtml(text);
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
  closeBlocks();
  return html.join("\n");
}

async function refreshStatus() {
  try {
    const res = await fetch("/api/status");
    const data = await res.json();
    if (data.is_live_llm) {
      elEngineBadge.textContent = `真实模型: ${data.provider} (${data.model})`;
      elEngineBadge.classList.add("live");
    } else {
      elEngineBadge.textContent = "离线高仿真引擎 (Mock 双模免 Key)";
      elEngineBadge.classList.remove("live");
    }
    elKbBadge.textContent = `多模态知识库: ${data.text_chunk_count} 文本块 + ${data.image_chunk_count} 图像`;
    if (data.public_demo_locked) {
      document.getElementById("btnOpenKey").classList.add("hidden");
    }
  } catch (err) {
    elEngineBadge.textContent = "服务未连接";
  }
}

function resetDagUI() {
  for (const n of NODES) {
    const card = document.getElementById(`node-${n}`);
    card.classList.remove("running", "done");
    document.getElementById(`time-${n}`).textContent = "--";
  }
  elSubQueryBox.classList.add("hidden");
  elSubQueryBox.innerHTML = "";
  elVerifyBadges.innerHTML = "";
}

function renderEvidences(textEvs, imgEvs) {
  elDocCountBadge.textContent = textEvs.length;
  elImgCountBadge.textContent = imgEvs.length;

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

function renderTrace(trace) {
  if (!trace || !trace.timeline) return;
  elTraceSummaryTag.textContent = `${trace.span_count} Spans · ${trace.total_duration_ms} ms · ${trace.total_tokens} Tokens`;
  const maxMs = Math.max(1, ...trace.timeline.map((s) => s.duration_ms || 0.1));
  elTraceList.innerHTML = trace.timeline.map((s) => {
    const pct = Math.max(6, Math.min(100, Math.round(((s.duration_ms || 0.05) / maxMs) * 100)));
    return `
      <div class="trace-row">
        <span class="trace-name" title="${escapeHtml(s.name)}">${escapeHtml(s.name)}</span>
        <div class="trace-bar-bg"><div class="trace-bar-fill" style="width:${pct}%"></div></div>
        <span class="trace-ms">${s.duration_ms}ms</span>
      </div>
    `;
  }).join("");
}

async function runResearch() {
  const query = elQueryInput.value.trim();
  if (!query) {
    elQueryInput.focus();
    return;
  }

  resetDagUI();
  elBtnRun.disabled = true;
  elBtnRun.textContent = "深度研究中...";
  elGraphStatusText.textContent = "StateGraph 正在流式执行...";
  elReportContainer.innerHTML = `<div class="empty-hint">正在拆解研究子问题并执行 BM25 + 稠密向量双路召回...</div>`;

  try {
    const resp = await fetch("/api/research/stream", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        query,
        retrieval_mode: elRetrievalMode.value,
        max_iterations: 2,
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
        handleStreamEvent(payload);
      }
    }
  } catch (err) {
    elReportContainer.innerHTML = `<div class="empty-hint">请求异常: ${escapeHtml(err.message)}</div>`;
  } finally {
    elBtnRun.disabled = false;
    elBtnRun.textContent = "开始深度研究";
  }
}

function handleStreamEvent(ev) {
  if (ev.type === "node_start") {
    const nodeEl = document.getElementById(`node-${ev.node}`);
    if (nodeEl) {
      nodeEl.classList.remove("done");
      nodeEl.classList.add("running");
    }
    elGraphStatusText.textContent = `Step ${ev.step_index}: 正在执行节点 [${ev.node.toUpperCase()}]`;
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
    elGraphStatusText.textContent = "全部状态机节点执行完毕 · 引用校验通过";
    elReportContainer.innerHTML = renderMarkdown(ev.report_markdown);
    renderEvidences(ev.text_evidences || [], ev.image_evidences || []);
    renderTrace(ev.trace);

    const vCount = (ev.verified_citations || []).length;
    const hCount = (ev.hallucinated_citations || []).length;
    elVerifyBadges.innerHTML = `
      <span class="v-badge v-ok">已核验真实引用 ${vCount} 处</span>
      <span class="v-badge ${hCount > 0 ? "v-warn" : "v-ok"}">拦截幻觉引用 ${hCount} 处</span>
    `;
  } else if (ev.type === "error") {
    elGraphStatusText.textContent = "执行出错";
    elReportContainer.innerHTML = `<div class="empty-hint">服务端报错：${escapeHtml(ev.message)}</div>`;
  }
}

// 点击报告中的 [DOC-xxx] / [IMG-xxx] 角标联动高亮右侧卡片
document.addEventListener("click", (e) => {
  const pill = e.target.closest(".cite-pill");
  if (pill) {
    const cid = pill.getAttribute("data-cid");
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

document.querySelectorAll(".chip").forEach((chip) => {
  chip.addEventListener("click", () => {
    elQueryInput.value = chip.getAttribute("data-q");
    runResearch();
  });
});

elBtnRun.addEventListener("click", runResearch);
elQueryInput.addEventListener("keydown", (e) => {
  if (e.key === "Enter" && !e.shiftKey) {
    e.preventDefault();
    runResearch();
  }
});

// 弹窗交互：导入文档 & API Key 切换
document.getElementById("btnOpenIngest").addEventListener("click", () => {
  document.getElementById("ingestModal").classList.remove("hidden");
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
    const res = await fetch("/api/documents", {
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
    alert(`入库成功！已自动切分为 ${data.added_chunks} 个带面包屑知识块（编号前缀 ${data.doc_id}），现在可以直接提问测试！`);
  } catch (err) {
    alert(err.message);
  } finally {
    btn.disabled = false;
    btn.textContent = "切分并重建双路索引";
  }
});

async function submitApiKey(apiKeyValue) {
  const res = await fetch("/api/config/apikey", {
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

refreshStatus();
