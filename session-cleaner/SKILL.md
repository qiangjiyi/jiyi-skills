---
name: session-cleaner
description: >
  AI Agent 会话安全清理助手（先同步共享上下文，再无界面一键清理）。在执行任何清理前，先通过
  agent-autoloop 触发「共享上下文·收集」把各 Agent 新增对话和记忆安全落盘并推进增量水位线，收集成功
  后自动清理所有已安装 Agent 的「界面已删残留」以及「界面没有删除能力」的命令行/已归档会话（agy CLI、
  ZCode、Cursor 已归档与 CLI、Claude 命令行与已归档 btw、Codex 命令行与侧栏不可见），绝不自动删任何
  界面可删 Agent 的存活会话，也永不删记忆文件。默认无界面直接完成并在对话里输出简洁清理报告；需要点名
  删单条或细查时支持按需打开网页报告。
  务必在以下场景使用：用户说"清理会话""会话清理""清理 AI 会话残留""会话删了还有残留""删得不彻底"
  "agy 会话怎么删""会话太多""session cleaner""session cleanup""清理各个 Agent 的会话"
  "Codex 侧栏还有旧标题""幽灵条目""打开清理页面"时。
  注意：不是整机磁盘分析（那是 storage-analyzer）。
---

# Session Cleaner

**核心原则：先收上下文，再安全清理；默认无界面直出报告，网页版按需备用。**

## 默认执行流程（对话内一键「先收再清」）

> 所有命令用 `bash scripts/run.sh <脚本>`，`run.sh` 会自动定位 skill 根目录。

### 1. 默认模式：无界面先收再清

执行默认清理时直接运行以下命令，无需预先通读脚本源码。

```bash
bash scripts/run.sh auto_clean.py
```

脚本退出码为 0 时，直接根据脚本输出汇报。发现疑似缺陷时简述现象即可。常规清理会话中禁止自发运行全量单测或展开多轮源码审计。

脚本按顺序执行。

1. **前置上下文收集（fail-closed）**：调用 `agent-autoloop run "共享上下文·收集"` 并等待完成。成功后新增会话与记忆安全落盘，水位线 `_since` 推进。脚本再等待本次收集触发的「共享上下文·整理」。若默认 15 秒宽限期内没有对应任务，则继续清理，旧整理仍在排队或执行时跳过独立 Antigravity CLI。等待上限默认 900 秒，可分别用 `CONTEXT_ORGANIZE_GRACE_SEC` 和 `CONTEXT_ORGANIZE_WAIT_SEC` 配置。整理失败、超时或状态不明时跳过独立 Antigravity CLI，其余 Agent 继续清理。收集失败则**立刻中止清理**。
2. **清理 Claude 全局项目配置**：执行 `cleanup_claude_config.py`（fail-closed）。
3. **自动清理残留**：清理全部已安装 Agent 的「界面已删后的残留」（运行中的 App 与当前宿主自动跳过，不强杀；guard 拦截的自动跳过）。
4. **自动清理「界面删不到」的会话**：
   - **界面有删除能力的 Agent**（Claude Code 桌面、Codex App 侧栏、Antigravity App、WorkBuddy、T3 Code、豆包、Grok Bot）：**绝不自动删存活会话**，即使超过 3 天也不碰，只清界面删后的残留。
   - **界面删不到的会话**（`agy` CLI、ZCode、Cursor 已归档/草稿与 CLI、Claude 命令行与已归档 btw、Codex 命令行与侧栏不可见）：自动清理，跳过 10 分钟内活跃会话与对应 App 正在运行的库会话。
5. **输出精简 Markdown 报告**：包含同步结果、水位线、清理条数、移除的数据大小和跳过原因。SQLite 记录按移除的内容大小计量，数据库可复用释放的页。

若用户明确要求「先预览不真删」，加 `--dry-run`：

```bash
bash scripts/run.sh auto_clean.py --dry-run
```

吉义明确授权使用 `--skip-sync` 时，水位线之后有改动或时间不明的会话会被保护。水位线不可读时，跳过无界面会话。两种模式都无需等待中台整理。

## 备用模式：按需打开网页报告（精细排查 / 点名删单条）

仅当用户明确说「打开清理页面」「我要点名删某条」「看网页报告」时才执行原网页链路：

```bash
bash scripts/run.sh scan.py --json-out /tmp/session_scan.json
bash scripts/run.sh cleanup_claude_config.py /tmp/session_scan.json
nohup bash scripts/run.sh server.py /tmp/session_scan.json </dev/null >/tmp/session-analyzer-server.log 2>&1 &
disown
```

读取 `/tmp/session-analyzer-server.log` 中的 `http://127.0.0.1:<port>/` 转告用户。

## 铁律

- **先收后清，收集失败即停**：严禁在未同步上下文且未获明确跳过授权时执行清理。
- **记忆文件永远保留**：各 Agent 的记忆与身份文件不在任何清理链路内。
- **硬删不备份**：文件与数据库行直接删除，不移废纸篓、不写 `.bak`。
- **运行门禁与宿主不自杀**：运行中的 App 自动跳过，不强杀；绝不关闭当前宿主 App。
- **不暴露敏感内容**：不打印密钥、凭据、提示词或 `~/.claude.json` 具体键值。
