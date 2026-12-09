---
name: session-cleaner
description: >
  AI Agent 会话安全清理助手（先同步共享上下文，再无界面一键清理）。在执行任何清理前，先通过
  agent-autoloop 触发「共享上下文·收集」把各 Agent 新增对话和记忆安全落盘并推进增量水位线，收集成功
  后无界面清理已删残留和界面无法通过菜单删除的会话。支持 Antigravity 无头 CLI、T3 Code 孤儿子代理、
  agy CLI、ZCode、Cursor 已归档会话和草稿及 CLI/ACP/SDK、Claude 命令行与已归档 btw、Codex 命令行与
  侧栏不可见会话。默认直出完整 Markdown 报告。点名删除或细查时可以打开网页备用报告。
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

1. **前置上下文收集（fail-closed）**：调用 `agent-autoloop run "共享上下文·收集"` 并等待完成。成功后新增会话与记忆安全落盘，水位线 `_since` 推进。脚本再等待本次收集触发的「共享上下文·整理」。若默认 15 秒宽限期内没有对应任务，则继续清理，同期仍在排队或执行的旧整理也在等待范围内。等待上限默认 900 秒，可分别用 `CONTEXT_ORGANIZE_GRACE_SEC` 和 `CONTEXT_ORGANIZE_WAIT_SEC` 配置。整理失败、超时或状态不明时保护 Antigravity App 和独立 agy CLI 清理目标，其余 Agent 继续清理。收集失败则**立刻中止清理**。
2. **清理 Claude 全局项目配置**：执行 `cleanup_claude_config.py`（fail-closed）。
3. **自动清理残留**。清理全部已安装 Agent 的界面已删残留，以及本机 T3 Code 无存活父线程的 `thread:subagent:*`、关联数据行、内置 Provider 文件、日志与附件。会话父链能追溯到存活主线程时，只计入存活子代理。T3 Code 清理范围为本机 `statev2.sqlite` 及关联文件。
4. **自动清理界面删不到的会话**。可删除范围为 Antigravity App 数据目录里有明确 CLI 来源的无头会话、独立 agy CLI、ZCode、Cursor 旧版已归档会话与已归档草稿及 CLI/ACP/SDK、Claude 命令行与已归档 btw、Codex 命令行与侧栏不可见会话。界面可以通过菜单删除的存活会话只计入统计，Antigravity App 主会话和 T3 Code 存活主会话也适用。Cursor 新版 `molten` 本地 IDE 会话只计入统计，其关联记录和共享内容块保守保留。当 `composerHeaders` 和 `molten` 都无法识别有效 IDE 会话但检测到内容块时，保留无法确认引用的 IDE 数据，并在报告中提示。
5. **运行状态门禁**。桌面库需要关闭 App 时，非当前宿主且无活跃任务的 App 会自动优雅退出。活跃、退出失败、无法确认状态或当前宿主时跳过需要关闭 App 的项目。无界面会话有 10 分钟活跃保护。独立 `agy` 进程仍在运行且中台整理正常时，允许清理超过 10 分钟未更新的旧会话，残留仍按进程门禁处理。
6. **直出完整 Markdown 报告**。包含前置同步结果、水位线和耗时，列出全部已安装 Agent 的清理后存活分类与占用、本次清理数、释放空间、简短明细和跳过原因。日常无需打开网页。SQLite 记录按移除的内容大小计量，数据库可复用释放的页。

若用户明确要求「先预览不真删」，加 `--dry-run`：

```bash
bash scripts/run.sh auto_clean.py --dry-run
```

吉义明确授权使用 `--skip-sync` 时，水位线之后有改动或时间不明的会话会被保护。水位线不可读时，跳过无界面会话。两种模式都无需等待中台整理。

## 备用模式：按需打开网页报告（精细排查 / 点名删单条）

仅在吉义明确要求打开清理页面、点名删单条或看网页报告时使用。先成功完成前置上下文收集与整理门禁，再打开网页。网页的可勾选区沿用默认清理的会话范围，只提供界面无法通过菜单删除的会话。

```bash
if bash scripts/run.sh auto_clean.py --sync-only &&
   bash scripts/run.sh scan.py --json-out /tmp/session_scan.json &&
   bash scripts/run.sh cleanup_claude_config.py /tmp/session_scan.json; then
  nohup bash scripts/run.sh server.py /tmp/session_scan.json </dev/null >/tmp/session-analyzer-server.log 2>&1 &
  disown
fi
```

读取 `/tmp/session-analyzer-server.log` 中的 `http://127.0.0.1:<port>/` 转告用户。

## 铁律

- **先收后清，收集失败即停**：严禁在未同步上下文且未获明确跳过授权时执行清理。
- **记忆文件永远保留**：各 Agent 的记忆与身份文件不在任何清理链路内。
- **硬删不备份**：文件与数据库行直接删除，不移废纸篓、不写 `.bak`。
- **运行门禁与宿主不自杀**：空闲的非宿主 App 可优雅退出。活跃或退出失败时跳过，当前宿主保持运行。
- **不暴露敏感内容**：不打印密钥、凭据、提示词或 `~/.claude.json` 具体键值。
