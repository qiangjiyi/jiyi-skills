<div align="center">

# 🧹 jiyi-skills

**个人 AI Agent Skills 仓库**

一组可复用、可迭代的 AI Agent Skills，遵循 `SKILL.md` 约定，
面向 Claude Code、Codex 等支持 skills 的 Agent。

已开源：[**`skill-updater`**](skill-updater) — Skill 与插件更新同步 ·
[**`lark-doc-copy`**](lark-doc-copy) — 飞书文档完整复制 ·
[**`wx-video-downloader`**](wx-video-downloader) — 视频号/抖音等内容下载 ·
[**`skill-doctor`**](skill-doctor) — Skill 工作流诊断 ·
[**`wechat-article-production`**](wechat-article-production) — 公众号文章生产 ·
[**`xhs-card-publisher`**](xhs-card-publisher) — 小红书知识卡生成 ·
[**`jiyi-little-dancer-illustrations`**](jiyi-little-dancer-illustrations) — 小舞伴 IP 配图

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
├── skill-updater/                    # ✅ 已开源
├── lark-doc-copy/                    # ✅ 已开源
├── wx-video-downloader/              # ✅ 已开源
├── skill-doctor/                     # ✅ 已开源
├── wechat-article-production/        # ✅ 已开源
├── xhs-card-publisher/               # ✅ 已开源
├── jiyi-little-dancer-illustrations/ # ✅ 已开源
└── README.md
```

> 每个 skill 直接放在仓库根目录下，一个目录一个 skill，不再额外嵌套 `skills/` 层。

> 这是我个人长期维护的 skills 仓库，会逐步沉淀更多 skill。目前已开源 `skill-updater`、`lark-doc-copy`、`wx-video-downloader`、`skill-doctor`、`wechat-article-production`、`xhs-card-publisher` 和 `jiyi-little-dancer-illustrations`，其余仍在本地迭代。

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
