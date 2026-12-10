<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="assets/branding/agent-session-vault-logo-dark.webp" />
    <source media="(prefers-color-scheme: light)" srcset="assets/branding/agent-session-vault-logo.webp" />
    <img src="assets/branding/agent-session-vault-logo.webp" alt="OPL Session Vault logo" width="132" decoding="async" />
  </picture>
</p>

<p align="center"><a href="./README.md">English</a> | <strong>中文</strong></p>

<h1 align="center">OPL Session Vault</h1>

<p align="center"><strong>会话用量统计与可恢复归档。</strong></p>

OPL Session Vault 从已批准的 OPL Fleet 节点生成轻量用量投影，基于本地 SQLite FTS5 提供跨机会话全文检索，并由控制节点向 Tokscale 提交一次聚合结果。Tokscale 读取受管视图。

完整归档逐字节保留原始载荷。Codex 和 Antigravity 全家族支持按会话归档、staging 恢复，以及对符合条件的本机数据进行经审阅的裁剪。Claude Code 与 OpenClaw（`openclaw_root`，支持在线 SQLite 一致性快照）支持归档和 staging 恢复。其他目录可显式配置为 `file_tree` 来源，按原样归档。[归档来源配置](docs/zh/CONFIGURATION.md)

同一文件系统支持硬链接时，快照暂存走零拷贝路径，无法链接时回退到复制。Codex 投影以流式方式读取 `.jsonl.gz` 和 `.jsonl.zst` 压缩会话。

<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="assets/branding/agent-session-vault-overview-dark.webp" />
    <source media="(prefers-color-scheme: light)" srcset="assets/branding/agent-session-vault-overview.webp" />
    <img src="assets/branding/agent-session-vault-overview.webp" alt="OPL Session Vault 会话统计与归档总览" width="100%" decoding="async" loading="lazy" />
  </picture>
</p>

## 职责

| 负责人 | 职责 |
| --- | --- |
| OPL Fleet | 节点清单、网络路由、准入、任务投放与产物传输 |
| OPL Session Vault | 投影语义、导入、stable analytics 副本、Tokscale 执行与完整归档 |
| Tokscale | 下游用量计算与提交 |
| Codex、Gemini CLI、OpenClaw、Antigravity IDE、ZCode | 各自的实时会话目录和 API |

跨机只有一条路径，Tokscale 只有一个受管视图，两者都由本仓负责，不在本机配置中重复维护。

## 安装

应用目录使用正式名称 **OPL Session Vault**（源码仓 `gaofeng21cn/opl-session-vault`）、稳定 Package ID
`agent-session-vault` 和 `opl-package.json` 中的版本。通过 OPL 软件中心或同一
CLI 管理正式 Package：

```bash
opl pack install ghcr.io/gaofeng21cn/one-person-lab-packages/agent-session-vault --json
opl pack inspect agent-session-vault --json
opl pack update agent-session-vault --source ghcr.io/gaofeng21cn/one-person-lab-packages/agent-session-vault --json
```

发行源为 `ghcr.io/gaofeng21cn/one-person-lab-packages/agent-session-vault`。
每个不可变制品绑定 annotated owner 标签。原生插件管理器负责安装字节；卸载保留
配置、会话资料、统计投影与归档。归档、裁剪和提交操作继续使用各自授权。

Package 包含 CLI 源码及 `vault.py` 入口，需要 Python 3.12 或更高版本，Agent 调用
无需另装全局 CLI。终端开发可在显式 checkout 中运行
`uv tool install --python 3.12 --editable .`；这是开发覆盖，不是软件中心发行渠道。
通过 `uv tool uninstall agent-session-vault` 仅卸载这份独立开发 CLI。

创建本机配置：

```bash
mkdir -p ~/.config/agent-session-vault
cp config/agent-session-vault.example.toml \
  ~/.config/agent-session-vault/config.toml
agent-session-vault config --json
```

真实机器路径、归档位置、回执、投影和会话数据都保存在仓库外。

## 日常使用

刷新控制节点和全部已批准的 Fleet 节点：

```bash
agent-session-vault sync fleet --json
```

检查或运行 Tokscale 的官方预览：

```bash
agent-session-vault tokscale env --json
agent-session-vault tokscale exec -- submit -c codex,gemini,openclaw,antigravity,zcode --dry-run
```

执行完整的每日同步与单次提交：

```bash
agent-session-vault ops daily-tokscale --mirror-stable --json
```

归档完整 Codex 会话，但不删除本机源文件：

```bash
agent-session-vault archive init --json
agent-session-vault ops archive-cycle --due-only --deep --json
```

本机裁剪与恢复都必须经过显式计划。执行前请阅读操作手册。

## 当前保证

- Tokscale 只读取受管投影和受管 extras，不读取客户端实时目录。
- 只有控制节点执行一次聚合提交，Fleet 节点不会分别提交。
- 上游节点删除旧文件时，已导入的投影仍保留累计用量历史。
- stable 层用于恢复统计连续性，不参与日常运行读取。
- 完整归档与 stable 统计恢复副本统一采用 `restic` 提供去重加密快照、catalog、
  深度校验（`restic check --read-data`）、staging 恢复与受控裁剪。
- 云同步目录或 NAS 只是存储位置，不是客户端实时目录。

## 文档

- [文档职责与生命周期](docs/README.md)
- [中文操作手册](docs/zh/OPERATIONS.md)
- [中文配置参考](docs/zh/CONFIGURATION.md)
- [中文架构说明](docs/zh/ARCHITECTURE.md)
- [Operations guide](docs/en/OPERATIONS.md)
- [Configuration reference](docs/en/CONFIGURATION.md)
- [Architecture](docs/en/ARCHITECTURE.md)
- [Primary Agent Skill](skills/agent-session-vault/SKILL.md)

## 验证

```bash
ruff check .
python3 -m pytest
```

本项目采用 [Apache License 2.0](LICENSE)。
