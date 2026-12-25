"""Lumina 自进化引擎 (Self-Evolving Organ & Skill System).

架构分层：
1. forager.py：零 Token 外部觅食探针（GitHub 热门仓库/README 与 B站科技知识榜/视频拆解）；
2. sandbox.py：AST 静态白名单审计 + 防 SSRF 受限运行时沙箱 + 自动自测校验；
3. engine.py：主动定向进化 (Mode A) + 超低 Token 预算夜间自主进化提案 (Mode B) + 热插拔器官库。
"""
