<div align="center">

# 🧹 jiyi-skills

**个人 AI Agent Skills 仓库**

一组可复用、可迭代的 AI Agent Skills，遵循 `SKILL.md` 约定，
面向 Claude Code、Codex 等支持 skills 的 Agent。

已开源：[**`session-analyzer`**](session-analyzer) — 会话分析与清理 ·
[**`skill-updater`**](skill-updater) — Skill 与插件更新同步 ·
[**`lark-doc-copy`**](lark-doc-copy) — 飞书文档完整复制 ·
[**`wx-video-downloader`**](wx-video-downloader) — 视频号/抖音等内容下载 ·
[**`skill-doctor`**](skill-doctor) — Skill 工作流诊断 ·
[**`wechat-article-production`**](wechat-article-production) — 公众号文章生产 ·
[**`xhs-card-publisher`**](xhs-card-publisher) — 小红书知识卡生成 ·
[**`jiyi-little-dancer-illustrations`**](jiyi-little-dancer-illustrations) — 小舞伴 IP 配图 ·
[**`agent-orchestrator`**](agent-orchestrator) — 多 Agent 编排

<br/>

[![License](https://img.shields.io/badge/license-MIT-green.svg)](LICENSE)
[![Python](https://img.shields.io/badge/python-3.x-3776AB.svg?logo=python&logoColor=white)](#)
[![Platform](https://img.shields.io/badge/platform-macOS-555.svg?logo=apple)](#)
[![Dependencies](https://img.shields.io/badge/dependencies-none-brightgreen.svg)](#)
[![Scan](https://img.shields.io/badge/scan-read--only-success.svg)](#)

</div>

---

## 📦 仓库内容

```text
jiyi-skills/
├── session-analyzer/                 # ✅ 已开源
├── skill-updater/                    # ✅ 已开源
├── lark-doc-copy/                    # ✅ 已开源
├── wx-video-downloader/              # ✅ 已开源
├── skill-doctor/                     # ✅ 已开源
├── wechat-article-production/        # ✅ 已开源
├── xhs-card-publisher/               # ✅ 已开源
├── jiyi-little-dancer-illustrations/ # ✅ 已开源
├── agent-orchestrator/               # ✅ 已开源
└── README.md
```

> 每个 skill 直接放在仓库根目录下，一个目录一个 skill，不再额外嵌套 `skills/` 层。

> 这是我个人长期维护的 skills 仓库，会逐步沉淀更多 skill。目前已开源 `session-analyzer`、`skill-updater`、`lark-doc-copy`、`wx-video-downloader`、`skill-doctor`、`wechat-article-production`、`xhs-card-publisher`、`jiyi-little-dancer-illustrations` 和 `agent-orchestrator`，其余仍在本地迭代。

---

## 🧹 session-analyzer

各 AI Agent 自带的删除往往删不干净（Claude 桌面版只隐藏不删、Codex 侧栏状态库留引用、Antigravity CLI 没有删除命令）。本 skill 自动探测本机装了哪些 Agent（**Claude Code / Codex / Antigravity / Antigravity CLI / ZCode / WorkBuddy / Cursor / 豆包 / Grok Bot / T3 Code**），只读扫描出「会话已删、数据还在」的**残留**，在本地网页上按 Agent 一键清理。

**它能做什么**

- 🔍 **只读扫描**：只读文件 / 只读 SQLite，不修改任何 Agent 数据；扫描快照以 `0600` 权限原子写入。
- 🧹 **配置同步**：依据最新 Claude Code 会话分布，安全清理 `~/.claude.json` 中无真实会话的项目配置。
- 🧩 **残留分类**：数据库行、日志、侧栏状态、索引条目、卫星文件、输出目录、遗留文件、本地缓存，按 Agent 分区折叠展示，带本机 App 的真实图标。
- 🛡️ **存活集合异常即停**：读不到存活记录、存活数归零或骤降时，该 Agent 不允许清理，需用户确认。
- 🗑️ **服务端实时重算**：点「清理」时服务端重新扫描，只清当次算出的残留；文件进废纸篓，数据库行 / 索引条目直接硬删（页面红字二次确认）；记忆文件永远保留。
- 🧾 **自带删不掉的会话**：Claude Code / Codex / Antigravity CLI 的命令行会话、ZCode 与 Cursor 的全部会话，可在页面上逐个或一键删除（10 分钟内活跃的不删）。
- 📄 **静态报告**：可选导出无按钮的只读 HTML，便于分享留存。

**快速开始**

```bash
cd session-analyzer

# 1. 只读扫描 → 私有 JSON 快照
bash scripts/run.sh scan.py --json-out /tmp/session_scan.json

# 2. 清理无真实会话的 Claude 全局项目配置
bash scripts/run.sh cleanup_claude_config.py /tmp/session_scan.json

# 3. 起本地服务看报告 / 在网页上清理（Ctrl+C 停）
bash scripts/run.sh server.py /tmp/session_scan.json

# 可选：导出一份只读静态报告
bash scripts/run.sh build_report.py /tmp/session_scan.json ~/Desktop/session-report.html
```

**依赖**：纯 Python 3 标准库，零第三方依赖。macOS 开箱即用；Windows 代码已写但未实测（见 [SKILL.md](session-analyzer/SKILL.md)）。

> 详细工作流、删除语义与安全铁律见 [`session-analyzer/SKILL.md`](session-analyzer/SKILL.md)。

---

## 🔄 skill-updater

把本地安装的 skill 和 Claude Code 插件，一键同步到与远端一致的最新版本，并出一份中文汇总报告。skill 越装越多、开源 skill 更新又勤，一个个 `git pull` 很累——这个 skill 把更新固化成一条命令。

**它能做什么**

- 🔗 **三种来源全覆盖**：软链接背后的源仓库、目录自身即 git 仓库的 skill、Claude Code 插件。
- 🧭 **按仓库根去重**：从软链接目标向上回溯到 git 仓库根，多个 skill 指向同一仓库时只 pull 一次。
- 🛡️ **脏仓库自动跳过**：有本地未提交改动、本地领先远端或无 upstream 的仓库一律跳过并警告，绝不动你的改动。
- 🧩 **插件走官方 CLI**：以 `installed_plugins.json` 为准，对每个插件执行 `claude plugin update`。
- 📋 **汇总报告**：清楚列出更新了哪些、跳过了哪些及原因。

**快速开始**

```bash
cd skill-updater

# 直接更新（默认扫 ~/.claude/skills 和 ~/.codex/skills）
python3 scripts/sync.py

# 只预览不更新
python3 scripts/sync.py --dry-run

# 只更新 skill / 只更新插件
python3 scripts/sync.py --skills-only
python3 scripts/sync.py --plugins-only
```

**依赖**：纯 Python 3 标准库 + `git`；插件更新需 `claude` CLI。

> 触发场景、跳过规则与参数详见 [`skill-updater/SKILL.md`](skill-updater/SKILL.md)。

---

## 🧩 Skill 约定

每个 skill 在仓库根目录下独立成一个目录，入口是 `SKILL.md`：

```text
<skill-name>/
├── SKILL.md        # 触发场景、工作流、依赖、注意事项
├── scripts/        # 可执行脚本或辅助程序
├── references/     # 参考资料、规则、schema
└── assets/         # 模板、静态资源、示例文件
```

其中 `SKILL.md` 必需，`scripts/`、`references/`、`assets/` 按需添加。

---

## 📄 License

[MIT](LICENSE) © jiyi
