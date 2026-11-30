---
name: session-analyzer
description: >
  AI Agent 会话残留检测与清理助手。用户在各 AI Agent 自己的界面里删掉会话后，自带删除往往删不
  干净（Claude 桌面版只隐藏不删记录、Codex 侧栏状态库留引用、Antigravity CLI 根本没有删除命令）。
  本 skill 自动探测本机装了哪些 Agent（Claude Code、Codex、Antigravity、Antigravity CLI、ZCode、
  WorkBuddy、Cursor、豆包、Grok Bot、T3 Code），只读扫描出「会话已删、数据还在」的残留（数据库行、日志、
  侧栏状态、卫星文件、输出目录、遗留文件、本地缓存），生成带真实 App 图标的网页报告，按 Agent
  一键清理（文件和数据库行都直接删除，不进废纸篓、不留备份；记忆文件永远保留）。Claude Code 命令行、
  Codex 命令行任务、Antigravity CLI、ZCode、Cursor、Antigravity App 的会话会在报告里逐条列出，可以在页面上
  点名删除。
  务必在以下场景使用：用户说"会话删了还有残留""删得不彻底""清理 AI 会话残留""Claude 删了的会话
  还占空间""Codex 侧栏还有旧标题""no rollout found""幽灵条目""agy 会话怎么删""会话太多"
  "清理各个 Agent 的会话""session cleanup""存活数和界面里的对不上""已归档会话在哪"时。
  注意：除上面列出的几类，本 skill 不在网页上删除普通会话——其余 Agent 删会话请回到它自己的界面；
  也不是整机磁盘分析（那是 storage-analyzer）。
---

# Session Analyzer

**定位（v2）**：用户在各 Agent 自己的界面里删会话；本 skill 负责把自带删除没删干净的**残留**找出来，
集中到一个网页上一键清理。

- **存活集合**：每个 Agent「这个会话还在」的权威记录（如 Codex 的 `threads` 表、Claude 的会话 jsonl
  扣掉桌面版删除标记）。
- **残留**：以会话 id 为键、但该 id 已不在存活集合里的数据。

需求、原型、技术方案、接口契约在 `docs/`（本地文档，不进 git）。

## 支持的 Agent

注册表 `scripts/agent_registry.py` 是唯一事实来源；每个 Agent 一个残留 collector（`scripts/residue.py`
的 `COLLECTORS`）。

| Agent | 存活集合 | 主要残留 | 清理前必须退出 | 网页单会话删除 |
|---|---|---|---|---|
| Claude Code | `~/.claude/projects/*/<sid>.jsonl`，扣掉桌面版 `deleted_<id>` 标记 | 桌面版已删会话的 jsonl / 卫星目录 / session-env、父会话已没的已归档 btw 旁支（连同桌面索引）、孤儿卫星、陈旧 `sessions/<pid>.json` | 否 | ✅ 命令行会话（无桌面索引的）、父会话还在的已归档 btw 旁支（10 分钟内活跃的不删） |
| Codex | `state_5.sqlite` 的 `threads` | `.codex-global-state.sqlite` 白名单引用、各库孤儿行、`logs_2` 日志、shell 快照、visualizations、writer lock、旧版遗留文件 | **ChatGPT** | ✅ App 侧栏看不到的会话：`codex exec` 命令行任务、外部客户端（如 Paseo）建的会话、没分到项目的 App 会话（都需先退出 ChatGPT；10 分钟内活跃的不删） |
| Antigravity | 侧栏索引 proto + `conversation_summaries.db`（并上 CLI 存活集合），扣掉父会话已删的子 Agent | 孤儿会话文件、`app_storage.json` 布局键、父会话已删的子 Agent（proto 条目 + 库行） | **Antigravity** | ✅ 全部存活会话逐条列出（含 0 步空会话、只在数据库里的行）；需先退出 Antigravity，子 Agent 随父会话删 |
| Antigravity CLI | `~/.gemini/antigravity-cli/conversation_summaries.db`（并上 App 存活集合） | 孤儿会话文件、30 天前的日志 | 否（`agy` 进程运行中拒删） | ✅ 全部会话 |
| ZCode | `cli/db/db.sqlite` 的 `session` | 孤儿卫星目录 / rollout / 任务索引行 / 消息行 | 否（10 分钟内活跃的不清） | ✅ 全部会话（子 Agent 随父会话删，10 分钟内活跃的不删） |
| WorkBuddy | `workbuddy.db.sessions` ∪ 会话 jsonl | 卫星孤儿、索引孤儿条目、无主临时工作目录 | **WorkBuddy** | ❌ |
| Cursor | `state.vscdb` 的 `composerHeaders` ∪ CLI chats | `cursorDiskKV` 白名单前缀孤儿键、搜索索引行、agent-transcripts | **Cursor**（仅 IDE 库） | ✅ 全部会话：界面会话、已归档会话和已归档草稿（Cursor 界面只能归档、删不掉，已归档列表里也看不到草稿；需先退出 Cursor，数据库行硬删，子 Agent 随父会话删）+ `cursor-agent` 命令行会话；10 分钟内活跃的不删 |
| 豆包 / Grok Bot ☁️ | 无（会话在云端） | 本地工作目录 / 日志 / 缓存 | **对应 App** | ❌ |
| T3 Code | `statev2.sqlite` 的 `orchestration_v2_projection_threads`（`deleted_at IS NULL`） | 已删会话墓碑 / 运行时表行、内置 `antigravity-acp` 孤儿文件、孤儿 provider 日志 / 附件、已轮转全局 trace 日志 | **T3 Code** | ❌ |

- **存活数拆分**：collector 返回 `live_breakdown`，页面显示如「存活 10 个（App 2 · 命令行任务 8）」。Codex 按
  App 侧栏 / 外部客户端 / 侧栏不可见 / 终端 / 命令行任务 / 其他 / 已归档；Claude 按桌面 / btw 旁支 / 命令行 / 已归档；Antigravity 按主会话 / 子 Agent；Cursor 按 IDE / 子 Agent / 已归档 / 已归档草稿 / 命令行（`cursor-agent`），空白窗口的草稿占位 `empty-state-draft` 不计数；T3 Code 按原生会话 / 导入会话 / 已归档。
  界面里看到的会话数和「存活」对不上是正常的：存活数按本地索引 / 数据库行算，界面会按工作区筛、也不列没发过消息的会话。
- **宿主识别**：沿进程祖先链找，命令行带 App 路径片段（`host_markers`）或 argv[0] 是裸程序名（`host_commands`，如经 PATH 启动的 `claude --resume`）都算命中，离自己最近的优先。
- **宿主永不被关闭**：在 ChatGPT / Antigravity / WorkBuddy 等 App 里运行时，那个 Agent 的清理会被拒绝，
  建议换到 ZCode 或 Claude Code 里运行。
- **记忆永远保留**：每个 Agent 的记忆 / 身份文件（报告里 🛡 行）不在任何清理链路里。
- **Agent 图标是真实 logo**：运行时从本机已安装的 App 提取（`scripts/app_icons.py`，缓存在
  `~/.cache/session-analyzer/icons/`），没装对应 App 时显示名称首字，不用 emoji。

## 铁律

- **扫描只读。** `scan.py` 与各 collector 的 `collect()` 只读文件 / 只读 SQLite（`mode=ro`），绝不修改
  Agent 数据。唯一的写是 `--json-out` 指定的快照（`0600` 原子写）。
- **服务端实时重算。** 点「清理」时，`server.py` 对该 Agent 重新 `collect()`，只清这一次算出来的残留；
  不信任页面或快照里的任何 id / 路径，客户端也传不了。
- **存活记录读不出即停（`guard.py`）。** 只有存活集合本身读不到（数据库被锁、结构不认识）时，该 Agent
  才不允许清理，页面提示原因。存活数下降或归零不拦截、也不要求确认——默认就是用户自己在 App 里删的
  （用户 2026-11-30 决定）；清理成功或网页删除会话后更新基线 `~/.cache/session-analyzer/live_counts.json`。
- **只清白名单。** 每个 collector 只处理确证的结构；结构未确证的（如 Antigravity 事件文件）
  标为「仅报告」，不清理；不认识的一律不碰。App 自己写的删除标记
  （Claude `deleted_<id>`、Codex `codex-writing-block-deleted-thread-v1:<id>`）永远保留。
- **硬删不备份。** 文件 / 目录直接删除，不进废纸篓（吉义 2026-11-30 决定：经访达移废纸篓每个文件响一次，
  批量清理时很吵）；数据库行、索引条目、JSON / SQLite 内的键同样直接硬删，不写
  `.session-analyzer.bak`（吉义 2026-11-27 决定）。页面红色标出「不可恢复」并二次确认。
- **运行门禁。** 需要退出的 App 仍在运行或读不到进程表时一律拒绝；「关闭并清理」只关该 Agent 的 App，
  Cursor 不强杀。
- **Claude 配置清理 fail closed。** `cleanup_claude_config.py` 只以真实 Claude 会话（不含桌面版已删、
  `orphan_dir`）的 cwd 判活，过滤 `~/.claude.json` 顶层 `projects`；快照与实时会话分布不一致、结构异常、
  并发变化时立即停止。报告入口校验它的 `0600` 成功标记。
- **路径、命令、id 原文展示。** 不读取、不展示密钥 / 凭据 / 提示词内容；错误只报通用类别。

## 执行流程

固定三步，不用 AskUserQuestion 询问；用户主动要求偏离（如「只要只读报告」）时才调整。

> 命令都用 `bash scripts/run.sh <脚本>`：agent 的 cwd 是用户项目目录，`run.sh` 自定位 skill 根。

### Step 1 只读扫描

```bash
bash scripts/run.sh scan.py --json-out /tmp/session_scan.json
```

stderr 会打出自检行，例如 `[scan] residues=120 residue_size=1166263 guard_blocked=[]` 和
`[scan] agents=9 sessions=24 ...`，末行 `✓ DONE`。单个 Agent 扫描或 collector 出错只标注、不拖垮整体
（collector 出错按「读不到存活集合」处理，guard 会拦截）。

### Step 2 清理 Claude 全局项目配置（固定执行）

```bash
bash scripts/run.sh cleanup_claude_config.py /tmp/session_scan.json
```

成功后转述 `removed=N`，绝不转述项目键或配置值。退出非零时**立即停止**，
只报通用失败类别并建议从 Step 1 重试。

若所有 Agent 的 `residue_count == 0` 且没有 `cli_sessions`，直接跳到 Step S，不起报告。

### Step 3 起残留报告

`server.py` 是常驻服务，必须脱离 agent 的输出管道在后台运行（macOS 无 `setsid`，用 `nohup` + `disown`；
端口监听可能被沙箱拦，需关沙箱跑）：

```bash
nohup bash scripts/run.sh server.py /tmp/session_scan.json </dev/null >/tmp/session-analyzer-server.log 2>&1 &
disown
```

另起一条命令读 `/tmp/session-analyzer-server.log` 拿 URL（`http://127.0.0.1:<port>/`）转告用户；pid:port
写在 `/tmp/session-analyzer-server.lock`，用完让用户 `kill <pid>`。服务单实例，重复起会接管旧实例。

页面上：
- 每个 Agent 一个分区：真实图标、存活会话数、残留按类别折叠、「清理全部残留」。
- App 运行中时显示提示条和「关闭并清理」；存活记录读不出时显示原因（存活数下降不再拦截，也不需要确认）。
- Claude Code / Codex / Antigravity CLI / ZCode / Cursor / Antigravity 分区底部有可删会话列表（Antigravity 列出全部存活会话，标题标明「子 Agent / 仅数据库 / 空会话」，并显示步数和创建来源；Cursor 含已归档草稿），可逐个删除，也可点标题行的「全部删除」一键删掉该 Agent 列表里的全部会话（只删页面打开时已列出的；10 分钟内有更新的跳过，避免删到正在跑的会话；单条失败不影响其余，结果里报失败数）。要改 App 自己数据库 / 索引的会话（Cursor 界面会话、Codex 侧栏看不到的 App 会话、Antigravity 的全部会话）在 App 运行时会先问一句「退出并删除」，宿主 App 不会被关。
- 顶栏「全部清理」依次清理所有可清理的 Agent，需要退出 App 的会跳过。

只读静态报告（分享 / 留存，无按钮）：

```bash
bash scripts/run.sh build_report.py /tmp/session_scan.json ~/Desktop/session-report.html && open ~/Desktop/session-report.html
```

### Step S 对话里给摘要

结论先行：哪些 Agent 有残留、共多少条多大、最该先清哪个；Claude 配置清理删了几条；
guard 拦截了哪些 Agent 及原因；需要退出哪些 App；宿主不合适时（`host.fit == "avoid"`）建议换到 ZCode
里运行；云端型 Agent 的云端会话需在 App 内删除。不展示 `~/.claude.json` 内容。

**扫描 JSON v2 结构**（`agents` 是 list）：

```jsonc
{
  "schema": 2, "generated_at": 0, "home": "/Users/<user>",
  "host": {"key": "claude", "name": "Claude Code", "fit": "ok", "reason": "...", "recommended": "zcode"},
  "agents": [{
    "key": "codex", "name": "Codex", "installed": true, "kind": "local",
    "icon_bundle_id": "com.openai.codex", "icon_app": "/Applications/ChatGPT.app",
    "must_close": ["ChatGPT", "Codex"], "memory": ["~/.codex/AGENTS.md"],
    "live": {"count": 8, "size": 0},
    "guard": {"ok": true, "reason": null, "previous_count": 8},
    "residues": [{"rid", "agent", "session_id", "title", "category", "location", "size",
                  "reversible", "report_only", "target"}],
    "residue_count": 103, "residue_size": 176568,     // 不含 report_only
    "cli_sessions": [{"id", "title", "cwd", "mtime", "size", "project_id",
                      "steps?", "source?", "created?"}],   // 可删会话；带 ? 的三项目前只有 Antigravity 提供
    "projects": [ /* v1 的项目 → 会话树，只读展示用 */ ]
  }]
}
```

`category` 取值：`db_row` 数据库行、`log` 日志、`ui_state` 侧栏 / 界面状态、`index` 索引条目、
`satellite` 会话卫星文件、`output_dir` 输出目录、`legacy_file` 遗留文件、`local_cache` 本地缓存。

## 已知边界

- **Codex 侧栏里的云端会话**：侧栏会显示账号云端同步的会话（本地没有 threads 行和 rollout），本地清理
  管不到。删除方法：侧栏右键 →「永久删除」（2026-11 起菜单里已有，不必先归档）。
- **Codex 侧栏状态库 settings**：`prompt-history`（输入框 ↑ 翻出的提示词历史，按会话 id 分组）、
  `thread-user-activity-times-v1`（键是 `["local","<id>"]`）、`client-thread-bindings-v1`（值是会话 id）
  按条目清理已删会话。`electron-thread-read-state-v1` 只存哈希身份、`draft-thread-identities-v1` 是未发送
  草稿的 id，两者都不是残留，不处理。
- **Codex 侧栏只列分到项目的会话**：侧栏按 `.codex-global-state.sqlite` 的 `thread-project-assignments`、
  `projectless-thread-ids`、`pinned-thread-ids` 列会话，不在这三处的 App 会话（如 Paseo 经 app-server 建的、
  `thread_source` 为空的会话）App 里看不到也删不掉，只能在报告页删。三个键读不出或结构不认识时按全部可见处理，不列删除。
- **Codex 存储迁移**：2026-11-27 起侧栏状态从 `.codex-global-state.json` 迁到
  `.codex-global-state.sqlite`。旧 json 与 `sqlite/codex-dev.db` 比新库旧 24 小时以上时才列为遗留文件。
  `state_5.sqlite` 的 `projects` 表不自动清理（无法确证 App 的行为）。
- **Antigravity 索引格式**：2026-11 起侧栏索引顶层多了 field2 附加记录（会话 id + 时间戳），解析器已兼容；
  App 与 CLI 会互相引用对方的会话，判残留时两端存活集合合并计算。
- **Antigravity 存活数比界面多**：界面按工作区筛、也不列没发过消息的会话，而存活数按「侧栏索引 ∪ 数据库行」
  算。列表里的「空会话」多半是 ACP 客户端（如 Paseo 的 Antigravity provider 后台探测模型）留下的 0 步会话，
  「仅数据库」是侧栏索引里已经没有、库里还留着的行；两类在界面里都看不到，只能在报告页删。删 App 会话要改
  侧栏索引和库，App 运行时会回写，所以必须先退出。
- **Claude 已归档 btw 旁支**：主会话里点 btw 问完关掉，桌面版会把旁支标成已归档，但归档列表不显示旁支，App 里看不到也删不掉。所有引用索引都是「已归档 + `forkedFromSessionId`」的会话：父会话索引全不在了 → 残留（jsonl、卫星、`local_<id>.json` 一起删除）；父会话还在 → 列进「命令行会话」，标题带「已归档旁支 ·」，单独删除时连同桌面索引一起删。未归档的旁支、普通已归档会话都不动（App 归档列表里能看到）。
- **Cursor 已归档会话在哪看**：Agents 窗口侧栏「Repositories」右边的筛选图标（Customize Sidebar）→ Filters → **Archived**，侧栏就只显示已归档的，条目上有「Unarchive」；筛选菜单里「Reset」恢复默认。经典 IDE 界面则在 Agent 历史列表底部折叠的「Archived (N)」。
- **Claude 桌面版**：一个桌面会话续聊后可能对应多个命令行会话 id，目前按 `cliSessionId` 与
  `lastAssistantCliSessionId` 判活；如果出现其他引用字段，宁可漏报也不误删。

## 文件结构

```text
session-analyzer/
├── SKILL.md
├── scripts/
│   ├── agent_registry.py          # Agent 注册表：探测 / 关闭清单 / 记忆保护 / 宿主判定 / 门禁 / 图标来源
│   ├── residue.py                 # 残留数据模型与 collector 分派（v2 核心契约）
│   ├── guard.py                   # 存活记录读不出即停（存活数下降不拦截）
│   ├── residue_claude.py          # Claude：桌面版删除标记 + 卫星孤儿 + F7 命令行会话删除
│   ├── residue_codex.py           # Codex：各库孤儿行、文件孤儿、遗留文件
│   ├── codex_state_db.py          # Codex 新侧栏状态库（.codex-global-state.sqlite）白名单解析 / 剪除
│   ├── residue_antigravity.py     # Antigravity App 残留 + 存活会话列表与单会话删除
│   ├── agents_agy_cli.py          # Antigravity CLI：扫描 + 残留 + 单会话删除
│   ├── agents_t3code.py           # T3 Code：扫描 + 数据库墓碑 / 内置 Provider / 日志残留清理
│   ├── residue_misc.py            # ZCode / WorkBuddy / Cursor / 豆包 / Grok Bot 残留
│   ├── app_icons.py               # 从已安装 App 提取真实图标
│   ├── scan.py                    # 只读扫描 → v2 JSON
│   ├── cleanup_claude_config.py   # 过滤 ~/.claude.json 顶层 projects
│   ├── server.py                  # 本地服务：/clean /delete /delete-cli-all /guard-ack
│   ├── build_report.py            # 静态只读报告
│   ├── close_agents.py            # 关闭需退出的 App（「关闭并清理」调用；也可命令行单独跑）
│   ├── agyhub_summaries.py        # Antigravity 索引 proto 解析 / 剔除
│   ├── agent_delete.py            # 底层删除原语（硬删、jsonl 重写、空目录收尾等）
│   ├── agent_common.py            # 共用工具（体积、只读 SQLite、JSON 原子写）
│   ├── agents_workbuddy.py / agents_cursor.py / agents_cloud.py   # 各 Agent 的扫描与删除原语
│   └── codex_ui_state.py          # 旧版 Codex 侧栏 json 解析（遗留，兼容用）
├── tests/                         # unittest：python3 tests/<文件>.py
└── assets/
    └── report_template.html       # 报告模板（CFG 为 null 时只读）
```

## 依赖与运行前提

- 纯 **Python 3 标准库**，零第三方依赖；macOS 自带 `osascript`（关 App、提取图标）。
- Windows：未实测；图标提取在非 macOS 上直接返回空，页面显示名称首字。
