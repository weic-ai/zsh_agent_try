"""内置高清晰度矢量技术示意图 (SVG)，供多模态图像检索卡片在前端直接渲染与放大预览."""

from __future__ import annotations

SVG_ASSETS: dict[str, str] = {
    "hybrid_rag_rrf": """<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 760 320" fill="none">
  <rect width="760" height="320" rx="16" fill="#0B1120"/>
  <rect x="16" y="16" width="728" height="288" rx="12" stroke="#1E293B" stroke-width="1.5"/>
  <text x="36" y="48" fill="#E2E8F0" font-family="system-ui,sans-serif" font-size="16" font-weight="700">Hybrid RAG 双路召回与 RRF (k=60) 倒数秩融合架构</text>
  <rect x="36" y="126" width="120" height="68" rx="10" fill="#1E293B" stroke="#38BDF8" stroke-width="1.8"/>
  <text x="96" y="156" text-anchor="middle" fill="#F8FAFC" font-family="system-ui,sans-serif" font-size="13" font-weight="600">User Query</text>
  <text x="96" y="176" text-anchor="middle" fill="#94A3B8" font-family="system-ui,sans-serif" font-size="11">多模态子问题</text>
  <rect x="210" y="74" width="168" height="68" rx="10" fill="#0F172A" stroke="#F59E0B" stroke-width="1.8"/>
  <text x="294" y="102" text-anchor="middle" fill="#FCD34D" font-family="system-ui,sans-serif" font-size="13" font-weight="600">Okapi BM25 稀疏索引</text>
  <text x="294" y="123" text-anchor="middle" fill="#94A3B8" font-family="system-ui,sans-serif" font-size="11">精确错误码 / 专有术语</text>
  <rect x="210" y="178" width="168" height="68" rx="10" fill="#0F172A" stroke="#818CF8" stroke-width="1.8"/>
  <text x="294" y="206" text-anchor="middle" fill="#A5B4FC" font-family="system-ui,sans-serif" font-size="13" font-weight="600">1024维 稠密向量库</text>
  <text x="294" y="227" text-anchor="middle" fill="#94A3B8" font-family="system-ui,sans-serif" font-size="11">跨表述语义同义召回</text>
  <rect x="432" y="120" width="144" height="80" rx="12" fill="#064E3B" stroke="#34D399" stroke-width="1.8"/>
  <text x="504" y="152" text-anchor="middle" fill="#ECFDF5" font-family="system-ui,sans-serif" font-size="13" font-weight="700">RRF 倒数秩融合</text>
  <text x="504" y="174" text-anchor="middle" fill="#6EE7B7" font-family="monospace" font-size="11">Σ 1/(60 + rank)</text>
  <rect x="616" y="120" width="108" height="80" rx="12" fill="#1E1B4B" stroke="#C084FC" stroke-width="1.8"/>
  <text x="670" y="153" text-anchor="middle" fill="#F3E8FF" font-family="system-ui,sans-serif" font-size="13" font-weight="700">Critic 节点</text>
  <text x="670" y="174" text-anchor="middle" fill="#D8B4FE" font-family="system-ui,sans-serif" font-size="11">证据与引用核验</text>
  <path d="M156 148 L210 108" stroke="#38BDF8" stroke-width="2"/>
  <path d="M156 172 L210 212" stroke="#38BDF8" stroke-width="2"/>
  <path d="M378 108 L432 146" stroke="#F59E0B" stroke-width="2"/>
  <path d="M378 212 L432 174" stroke="#818CF8" stroke-width="2"/>
  <path d="M576 160 L616 160" stroke="#34D399" stroke-width="2.2"/>
</svg>""",
    "hnsw_layers": """<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 760 320" fill="none">
  <rect width="760" height="320" rx="16" fill="#0B1120"/>
  <rect x="16" y="16" width="728" height="288" rx="12" stroke="#1E293B" stroke-width="1.5"/>
  <text x="36" y="48" fill="#E2E8F0" font-family="system-ui,sans-serif" font-size="16" font-weight="700">HNSW 分层近邻图导航拓扑 (efSearch 视野调优示意)</text>
  <polygon points="80,95 640,95 690,130 130,130" fill="#1E293B" fill-opacity="0.7" stroke="#38BDF8" stroke-width="1.4"/>
  <text x="42" y="116" fill="#38BDF8" font-family="monospace" font-size="12">L2</text>
  <circle cx="210" cy="112" r="7" fill="#38BDF8"/>
  <circle cx="490" cy="112" r="7" fill="#F43F5E"/>
  <line x1="210" y1="112" x2="490" y2="112" stroke="#F43F5E" stroke-width="2" stroke-dasharray="5 3"/>
  <polygon points="80,165 640,165 690,200 130,200" fill="#1E293B" fill-opacity="0.7" stroke="#818CF8" stroke-width="1.4"/>
  <text x="42" y="186" fill="#818CF8" font-family="monospace" font-size="12">L1</text>
  <circle cx="210" cy="182" r="6" fill="#64748B"/>
  <circle cx="350" cy="182" r="6" fill="#818CF8"/>
  <circle cx="490" cy="182" r="7" fill="#F43F5E"/>
  <circle cx="575" cy="182" r="7" fill="#F43F5E"/>
  <line x1="490" y1="112" x2="490" y2="182" stroke="#F43F5E" stroke-width="2"/>
  <line x1="490" y1="182" x2="575" y2="182" stroke="#F43F5E" stroke-width="2"/>
  <polygon points="80,235 640,235 690,275 130,275" fill="#1E293B" fill-opacity="0.85" stroke="#34D399" stroke-width="1.4"/>
  <text x="42" y="258" fill="#34D399" font-family="monospace" font-size="12">L0</text>
  <circle cx="170" cy="255" r="5" fill="#64748B"/>
  <circle cx="260" cy="255" r="5" fill="#64748B"/>
  <circle cx="350" cy="255" r="5" fill="#64748B"/>
  <circle cx="445" cy="255" r="5" fill="#64748B"/>
  <circle cx="535" cy="255" r="6" fill="#34D399"/>
  <circle cx="575" cy="255" r="6" fill="#F43F5E"/>
  <circle cx="615" cy="255" r="8" fill="#10B981" stroke="#ECFDF5" stroke-width="2"/>
  <line x1="575" y1="182" x2="575" y2="255" stroke="#F43F5E" stroke-width="2"/>
  <line x1="575" y1="255" x2="615" y2="255" stroke="#10B981" stroke-width="2.5"/>
  <text x="470" y="48" fill="#6EE7B7" font-family="monospace" font-size="12">efSearch: 32 -> 128 (+9% Recall)</text>
</svg>""",
    "pcb_defect_sample": """<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 760 320" fill="none">
  <rect width="760" height="320" rx="16" fill="#0B1120"/>
  <rect x="16" y="16" width="728" height="288" rx="12" stroke="#1E293B" stroke-width="1.5"/>
  <text x="36" y="48" fill="#E2E8F0" font-family="system-ui,sans-serif" font-size="16" font-weight="700">工业视觉 PCB 焊点缺陷检测与多模态特征检索样本</text>
  <rect x="52" y="76" width="300" height="196" rx="12" fill="#064E3B" stroke="#10B981" stroke-width="1.6"/>
  <text x="72" y="102" fill="#A7F3D0" font-family="monospace" font-size="12">ROI #01: Normal Solder Joint</text>
  <circle cx="150" cy="178" r="28" fill="#94A3B8" stroke="#E2E8F0" stroke-width="3"/>
  <circle cx="255" cy="178" r="28" fill="#94A3B8" stroke="#E2E8F0" stroke-width="3"/>
  <line x1="90" y1="178" x2="315" y2="178" stroke="#34D399" stroke-width="4"/>
  <rect x="408" y="76" width="300" height="196" rx="12" fill="#1F2937" stroke="#F43F5E" stroke-width="1.8"/>
  <text x="428" y="102" fill="#FDA4AF" font-family="monospace" font-size="12">ROI #02: Cold Solder &amp; Offset [ALERT]</text>
  <circle cx="505" cy="178" r="26" fill="#475569" stroke="#F43F5E" stroke-width="2.5" stroke-dasharray="5 3"/>
  <rect x="470" y="142" width="72" height="72" rx="6" stroke="#FB7185" stroke-width="2"/>
  <text x="472" y="232" fill="#FB7185" font-family="monospace" font-size="11">conf=0.96 | void_defect</text>
  <circle cx="618" cy="164" r="24" fill="#64748B" stroke="#FBBF24" stroke-width="2"/>
</svg>""",
}
