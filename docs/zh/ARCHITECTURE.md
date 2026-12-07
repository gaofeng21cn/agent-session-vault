# 架构说明

本文档只负责系统职责、数据流、存储域和不变量，不定义配置字段或操作步骤。

## 所有权

| 组件 | 负责 | 不负责 |
| --- | --- | --- |
| OPL Fleet | 已批准节点清单、控制节点身份、路由、准入、任务投放和产物回传 | 投影语义、Tokscale 提交、归档内容 |
| Agent Session Vault | 投影格式和状态、导入的统计历史、受管 Tokscale 环境、stable 恢复副本、多客户端归档生命周期 | Fleet inventory、实时客户端状态、provider 账单真相 |
| Tokscale | 用量计算、官方 preview 和外部提交 | 跨机发现、来源收集、归档生命周期 |
| Codex、Gemini CLI、OpenClaw、Antigravity IDE、ZCode | 各自权威的实时会话目录和 API | 统计投影和 Vault 归档状态 |

每项职责只有一个负责人。Session Vault 只消费 Fleet 和客户端接口，不复制它们的控制状态。

## 应用管理

`opl-package.json`（`opl.package.v2`）持有稳定 Package 身份、显示元数据、版本、
Skill、`app_contribution.py` 贡献处理器与声明式视图。Framework 按已审阅的
owner commit 或发布源管理安装与回读，并投影到统一应用目录。`development_only` 发布状态与软件管理兼容性分开，不表示已有
稳定制品发行。

插件通过 `vault.py` 直接调用同包 CLI owner，不依赖用户 PATH 上的另一版本。
审阅视图继续使用 `app_contribution.py`。安装、更新与卸载由原生插件管理器负责；归档、
裁剪、恢复和提交仍由 Vault 显式操作。卸载软件保留全部外部数据。
运行状态视图只检查 Python、Fleet 和 npx 是否可用，不读取用户配置或执行这些工具。
各功能的依赖状态与节点访问、归档覆盖及提交验收分别展示。

## 运行数据流

```text
控制节点的实时客户端 root
             |
             v
          本机投影 --------+
                           |
已批准 Fleet 节点          |         受管 projection HOME
       |                    |                 +
       v                    v                 |
Fleet 投影任务 -------> 导入投影 + 受管本机 extras
                                           |
                                           v
                                  控制节点的一次 Tokscale 运行
```

`sync fleet` 是唯一跨机路径。Fleet 选择已批准候选节点、执行 fresh admission、投放自包含的
投影任务并回传产物。Session Vault 校验产物后，按稳定 Fleet node identity 导入到 `import_root`。

控制节点本机投影和 Fleet 导入投影都保存在逐机 `.raw/<client>` tree 中。`.raw` 只是存储布局，
不是可选视图；产品只暴露一个受管 Tokscale projection。

## 投影合同

- 支持 Codex、Gemini CLI、OpenClaw、Antigravity IDE 和 ZCode。Gemini 历史在
  Antigravity 更名后仍作为独立 client 保留。
- Antigravity IDE 通过与 submit 相同的当前 Tokscale 包执行官方 `antigravity sync`
  RPC；Vault 只投影生成的 usage cache，IDE language server 不可用时保留旧 cache。
  如果官方 RPC 明确报告 `trajectory not found`，Vault 只处理同一批已确认失效且已陈旧的
  本地 brain、conversation 和索引候选：移动到带 manifest 的可恢复 quarantine，并最多
  重试一次官方同步；近期或无法证明陈旧的会话保持不动。
- OpenClaw 投影支持当前逐 agent SQLite（含 WAL、zstd 压缩事件及数据库内删除/冷归档）、
  旧 JSONL、`.zst`/`.gz` 压缩历史和 agent 自有 Codex rollout。SQLite 通过只读快照读取，
  仅保留模型元数据与用量事件，排除凭据、对话正文和工具输出；统计缓存保留客户端删除的
  历史事件。本机与 Fleet 采集使用同一实现，extra root 的 agent 目录层级满足 Tokscale
  原生 SQLite 发现规则。
- 事件与 fork 去重、Codex rollout 与会话镜像的对齐由原生 Tokscale 负责。Codex 投影保留
  `token_count` 和 `token_usage_record` 的计数、用于归属判断的 response/thread ID，
  以及 Tokscale 读取的模型和服务档位字段。缺少 `token_count` 时，Tokscale 仍可读取
  已记录的单次响应计数。
- ZCode 实时 SQLite 数据库通过 SQLite backup 读取；Vault 只把 model、时间、session
  identity 和 token 计数导出为 JSONL，并与旧 `.zcode/projects` JSONL 历史合并。
- Tokscale 用量预览和提交使用 `projection_home` 作为 `HOME`，并移除 `CODEX_HOME`。
  独立的官方 Antigravity RPC cache 刷新使用真实用户 HOME 访问 IDE，并写入专用的
  `TOKSCALE_CONFIG_DIR`；该步骤不执行统计提交。
- `TOKSCALE_EXTRA_DIRS` 包含本机投影、Fleet 导入投影，以及带 `sync-state.json` 的显式本机
  Codex namespace。
- Workspace `.codex` root 和客户端实时 root 不会直接进入 Tokscale。
- 投影导入保留历史；source 删除不会删除已经导入的用量记录。
- Fleet 投影状态支持首次 full 初始化和后续 validated delta；base snapshot 不匹配时拒绝导入，
  不做猜测。
- 只有控制节点执行一次聚合提交；远端节点只构建并回传投影，不执行提交。

投影数据是可从仍存在来源重建的派生数据，不是完整会话备份。

## 存储域

| 域 | 作用 | 日常 Tokscale 输入 | 破坏性权限 |
| --- | --- | --- | --- |
| 实时客户端 root | 客户端权威状态 | 永不 | 仅客户端 owner |
| 投影 imports | 精简、保留历史的统计输入 | 是 | 可重建；自身不能授权删除实时来源 |
| 受管本机 extras | 显式、只增不减的 Codex 导入 | 是 | 仅限 Vault 管理的 namespace |
| Stable analytics | analytics 与控制文件的 packed、verified 恢复副本 | 否 | 只恢复到独立目标 |
| 可选 stable migration profile | 用于换机的显式实时会话副本 | 否 | 需要客户端静止；不合并到 live root |
| 完整 archive | immutable object、snapshot、catalog、verification 和 receipt | 否 | 只有全部证据成立时才能授权 plan-driven prune |

云同步目录或 NAS 可以承载 stable 或 archive 数据，但存储位置不会因此成为客户端实时 root。

## Stable Analytics

stable 层把投影 imports、受管 extras、Vault 配置和 Tokscale custom pricing 统一备份到加密去重的
`restic` 仓库（`<stable_root>/repo`）。每次成功 mirror 都生成 verified manifest，绑定每项的
`source_manifest_fingerprint` 与 `restic_snapshot_id`；restore 会拒绝缺失、未验证或旧版
`tar-zstd-shards-v1` manifest，并且只写到独立目标。

该层保护统计连续性。可选 live-session profile 只是显式迁移副本，仍与日常 Tokscale 输入和
可检索 archive 分离。

## 完整归档

archive 扫描 Codex 来源的会话和索引文件、显式配置的 Antigravity 来源的对话及 brain 文件、
Claude Code JSONL 文件、显式配置的 OpenClaw 来源，以及显式配置的 file tree。
它用稳定 machine identity 与 source root 标识来源，把全部文件内容存入单一 `restic` 仓库
（`<archive.root>/repo`），由 `restic` 原生提供内容分块去重（CDC）、zstd 压缩、认证加密与并发锁；
Vault 侧发布绑定 `restic_snapshot_id` 的已校验 snapshot manifest，并生成 catalog segment
支持快速离线查询与 staging 恢复。

Antigravity 归档 `conversations/` 下直属的非 symlink 普通文件（`.pb`、`.db`、`.db-wal`、
`.db-shm`），以及 `brain/` 下的非 symlink 普通文件，排除 `brain/tempmediaStorage`。
会话由对话文件名及 `brain/<session-id>/` 标识。`brain/` 下的直属普通文件作为 opaque
记录归档，并保留在本机。Antigravity 从 transcript 日志两端的 `created_at` 提取时间，读取首行
与末尾最多 64 KiB。Claude Code 递归扫描非 symlink 的普通 `.jsonl` 文件，以不带扩展名的文件名为
会话 ID，从 JSONL 首尾提取时间。两者缺少时间时都回退到文件 mtime。

OpenClaw（`openclaw_root`）扫描根目录下的非 symlink 普通文件，排除工具/部署/缓存/锁与临时目录
（顶层 `tools`、`deployment`、`tmp`、`models`、`browser`、`npm`、`cache`、`locks`、`logs`，
以及任意层级的 `node_modules`、`.tmp`、`tmp`、`thread-writer-locks`、`__pycache__`、`.venv`、
`.git`）、`.DS_Store`、SQLite sidecar（`-wal`、`-shm`、`-journal`）和锁/seal/socket 文件。
在线 SQLite 数据库（`.sqlite`、`.sqlite3`、`.db`、`.db3`）通过只读在线 `sqlite3.backup()` 捕获，
转换为 `PRAGMA journal_mode=DELETE` 并执行 fail-closed `PRAGMA quick_check(1)` 校验，确保归档及
恢复后的单文件独立可读、无需 `-wal`/`-shm`。OpenClaw 记录按逻辑单元建立索引（`agents/` 下为
`agent:<name>`、根目录直属文件为 `openclaw:root`，其余为 `openclaw:<顶层目录>`），对
`openclaw-agent.sqlite` 优先提取 `transcript_events` 时间范围并回退到有效文件 mtime。

普通归档周期不重写或删除已有历史。深度校验同时验证已提交 manifest checksum、`restic ls` 成员
存在性与字节长度，以及 `restic check --read-data` 数据包完整性。cycle 回执分别记录逻辑文件复用
与 `restic` 新增数据块统计。

显式仓库整理与保留策略由 `archive compact` 持有，直接委托 `restic prune`（或在提供保留参数时
执行 `restic forget --prune`），随后运行 `restic check --read-data` 并写入不可变回执。

存量 NAS 上已有的旧版 `agent-session-vault-archive-v1` 仓库可通过 `archive legacy-status --json`
只读检测。所有写、初始化、校验、恢复、压缩和裁剪命令遇到旧版 `archive-v1` 都会 fail-closed 拒绝
原地改动，确保操作者可另建 `restic-v2` 归档根并只读保留旧版 v1 数据直至覆盖核验完成。

本机 archive-cycle 锁和库根外的持久 maintenance fence 防止同时维护。fence 存在时，归档写入、
裁剪、整理和恢复均拒绝执行。

恢复计划带 digest，并且始终使用 staging mode。本机裁剪是另一份带 digest 的计划；生成和执行
时都必须同时满足：

- 当前 source identity、metadata 和 checksum 一致；
- 引用的 archive snapshot 已通过 deep verification；
- 普通 Codex JSONL 候选有当前 projection coverage；
- verified stable mirror 覆盖 projection imports；
- 不与 live session 或外部 hard link 共享；
- 删除前后的 Tokscale 官方 preview 保持一致。

Antigravity 按 source 接纳完整会话，删除前再次核对会话成员。Claude Code、OpenClaw 和
file tree 仅支持归档和 staging 恢复。

任何单独的 snapshot、stable mirror、projection 或成功测试都不能授权删除。

## 非目标

- 维护机器 inventory、route 或 artifact transport
- 提供多个可选 Tokscale 视图
- 修改 Tokscale 或客户端上游
- 在当前正式 Tokscale 包支持且 Vault 批准来源格式前，将 Antigravity CLI 或 DeepSeek Harness 纳入 Tokscale 投影
- 把 provider 账单作为 Vault 计算结果
- 直接恢复到客户端实时 root
- 为已退役流程保留兼容命令
