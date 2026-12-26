# 多端同步隔离与定时任务手动配置参考

本包**不内置同步引擎**，也**不自动注册任何后台定时任务、唤醒或守护进程**。本文提供外部同步隔离配置（`.stignore` 加固）、多平台边界说明、进程占用只读预检（`ops check-locks`）、同步冲突巡检，以及单一每日只读维护（`ops lint`）的手动配置与 C03/R3 证据一致性契约。

---

## 1. 多端同步隔离原则与平台边界

1. **同步不是备份**：多端同步会同步误删与误改，独立加密快照与恢复对账见 [recovery.md](recovery.md)。
2. **严禁同步的内容**：本机专属状态文件（如 `g1` 的 `--state-file`、`ops lint` 最新报告与维护回执、迁移 `work-dir`/journal）、候选整理 SQLite 数据库与隔离导出目录、临时 `.part`/`.tmp` 文件、运行态缓存、本机设备身份/日志/备份目录与 API Key/口令/凭据（L3）。
3. **可同步的最小验收证据**：仅完全脱敏、不含本机绝对路径/凭据/个人私密内容的跨端验收回执可按需共享；本机运行态不得因为 V2 布局存在 `05-System-系统/State-状态/` 目录就进入同步。
4. **冲突文件保留原则**：发现 `*sync-conflict*` 文件时一律先保留双方副本，人工比对差异后再决定合并或留档，绝不自动覆盖或删除。

### 多平台、手机中转与交替写说明

| 场景 / 平台 | 当前口径 | 注意事项 |
|---|---|---|
| **Windows + Python 3.12+** | 主验收环境 | 仍需逐设备实测真实 Syncthing 守护进程与跨机接收 |
| **macOS / Linux** | 代码标准库兼容，**尚未实机验收** | 外部同步客户端与 `launchd`/`cron` 仅作参考；`ops check-locks` 返回 `UNKNOWN` |
| **Android（外部客户端/手机中转）** | **尚未实机验收** | 按实际客户端兼容性自选；仅作中转或只读查看时，须等对端核验哈希后才确认收到 |
| **专属平台（如鸿蒙 NEXT 等）** | **不作适配承诺** | 本包不提供平台专属同步插件或适配 |

- **同步空闲 ≠ 对端收到**：本机 Syncthing 显示“空闲”或“无冲突”，**不能**单独证明对端已完成接收。双机交替写入或经手机中转时，请按 [upgrade-v2.md](upgrade-v2.md) §4 在目标端独立核对文件哈希与布局。

### Syncthing `.stignore` 推荐加固示例（C08 / R10）

```text
// 1. 操作系统元数据与临时文件
(?d).DS_Store
(?d)Thumbs.db
(?d)desktop.ini
*.tmp
*.part
.tmp-*

// 2. Obsidian 易变运行态与缓存（禁止一刀切忽略整个 .obsidian/）
.obsidian/workspace.json
.obsidian/workspace-mobile.json
.obsidian/cache/
.obsidian/graph.json
// 有意受控同步项：请保留 .obsidian/app.json 与 .obsidian/templates.json，不要写入排除
// 其余插件配置（.obsidian/plugins/ 等）请按是否含本机状态或密钥逐项判断

// 3. Python 与通用工具缓存
/.cache
__pycache__/
*.pyc

// 4. 严禁进入同步的本机状态、日志、备份与凭据（优先直接放在同步根之外）
*.local-state.json
*.env
*credentials*
*.key
```

> **重要提醒**：`.stignore` **本身不随 Syncthing 同步**！每一台参与同步的设备都必须**独立配置并核验 `.stignore` 实际生效**，同时确保迁移 `--work-dir`、`--target-backup`、`closeout/` 数据库、凭据与日常维护报告直接存放在同步根之外。

---

## 2. 进程占用只读预检（`ops check-locks`）

在执行受监督迁移（`ops refactor-tree`）或受监督归档前，可运行只读辅助预检：

```sh
python -B -m ops check-locks --json
```

- 仅在 Windows 下按精确进程名计数 `Obsidian.exe`、`syncthing.exe`、`codex.exe`；**不输出命令行、文件路径或账号信息，绝不自动终止任何进程**。
- 非 Windows 平台或查询快照失败时返回 `UNKNOWN`（绝不伪报 `PASS`）。
- 返回结果恒含 `"directory_lock_verified": false` 与 `"manual_confirmation_required": true`。
- **关键边界**：零进程计数**不证明**目标目录无文件锁，非零也不证明占用了目标目录；**不可替代人工停写与同步静止确认**。

---

## 3. 同步冲突只读巡检（`ops conflicts`）

仅扫描声明根目录下的**文件名**（绝不读取文件正文），识别含 `sync-conflict`（不区分大小写）的项：

```sh
python -B -m ops conflicts --root vault
```

如需排除已确认保留的历史冲突，可在 **Vault 之外**维护一个纯文本忽略清单（每行一个库内相对 POSIX 路径，`#` 开头为注释）：

```sh
python -B -m ops conflicts --root vault --ignore-file <库外历史冲突清单.txt>
```

- 零新增冲突返回 `PASS / NO_CONFLICTS_IN_SCOPE`（exit `0`）。
- 存在新增冲突返回 `WARN / SYNC_CONFLICT_DETECTED`（exit `0`），请人工比对处理。
- 发现符号链接/Windows 联接点返回 `FAIL / UNSAFE_LINK_DETECTED`（exit `1`）；不可读目录返回 `UNKNOWN / UNREADABLE_DIR`（exit `1`）。
- **边界声明**：未检出冲突**不证明**跨端同步已完成。

---

## 4. 单一每日只读维护参考（`ops lint`，不自动注册）

确有每日检查需求时，仅在**常用的一台设备**上手动注册**一条**只读维护命令（日常**不再**强制单独定时运行 `g1/guard_state.py` 或例行执行 `mirror`）。升级替换旧任务时，必须**先导出备份旧任务定义**，确认权限并获批准后再停用旧任务，同时排查 `AtLogOn` 等登录触发器是否仍指向旧路径（防止重建旧根幽灵目录）。建议本机使用薄启动器从显式配置读取已批准 Vault 路径。

### `ops lint` 与 `ops doctor` 退出码差异（务必区分）

| 命令 | 退出码 `0` | 退出码 `1` | 退出码 `2` |
|---|---|---|---|
| `ops lint`（新统一门禁） | **仅 `PASS`** | `WARN` 或 `UNKNOWN` | `FAIL` 或参数错误 |
| `ops doctor`（旧只读体检，兼容保留） | `PASS` 或 `WARN` | `FAIL` 或 `UNKNOWN` | 参数错误 |

### C03 / R3 报告包装与证据一致性契约

任何定时包装脚本或人工维护回执在调用 `ops lint --json-out` 时，必须遵守以下防假绿契约：

1. **不可用必降级**：若 `ops lint` 未运行、不可用、超时、异常退出或未产出可核验报告，**必须**标记为 `WARN`/`UNKNOWN` 或 `FAIL`，**严禁**伪报 `PASS` 或将任意退出码 `0` 视作通过。
2. **报告 schema 与指纹绑定**：每轮由调用方传入唯一 `--run-id`（或使用工具生成的 `run_id`）及库外 `--json-out` 路径。报告固定含 `schema_version`（`1`）、`run_id`、`helper_version`、`checked_at`（UTC 带时区）、`layout`、`status`、`exit_code`、`warn_count`、`fail_count`、`unknown_count`、`checks` 与 `report_sha256`（仅针对排除 `report_sha256` 后的规范报告 JSON 计算，**绝不散列全库**）。
3. **原子临时提交与回读**：每轮先写独占临时报告，校验结构、`schema_version`、`helper_version`、本次启动至完成时间窗、`run_id`、明细计数、最严重状态、实际退出码与 `report_sha256` 完全一致后，再同目录原子替换最新报告并回读；主维护回执中必须绑定同一个 `run_id`（`lintRunId`）与 `report_sha256`。
4. **失败不覆盖最后成功证据**：中断、损坏、版本漂移或指纹不符时，保留上一次有效报告并单报本次 `UNKNOWN`/`FAIL`，禁止改写旧报告时间戳充当新通过；合法的 `WARN`/`FAIL` 可作为最新检查状态，但不得覆盖最后成功证据。多设备维护状态完全独立，严禁同步复用。

### Windows 任务计划程序（手动配置参考）

- 操作程序：本机 Python 3.12+ 路径（如 `python.exe`）
- 参数示例：`-B -m ops lint --root "<你的独立vault路径>" --gate --json-out "<库外报告路径\lint-report.json>" --run-id "<本轮唯一ID>"`
  - 若需同时核查外部加密快照报告新鲜度，可按需附加独立运行：`python -B -m ops doctor --root "<你的独立vault路径>" --snapshot-report "<库外快照报告.json>" --source "<来源标签>" --snapshot-days 7`（见 [recovery.md](recovery.md)）。
- 起始于：`<本包根目录>`
- 建议选项：普通交互用户权限、**不唤醒计算机**、实例运行中忽略新实例、超时 5 分钟。

### macOS `launchd`（`~/Library/LaunchAgents/` plist 参考片段）

```xml
<!-- 手动确认路径与权限后再自行加载；本平台尚未完成实机验收 -->
<key>ProgramArguments</key>
<array>
  <string>/usr/bin/env</string>
  <string>python3</string>
  <string>-B</string>
  <string>-m</string>
  <string>ops</string>
  <string>lint</string>
  <string>--root</string>
  <string>/path/to/your/vault</string>
  <string>--gate</string>
  <string>--json-out</string>
  <string>/path/to/local-state/lint-report.json</string>
  <string>--run-id</string>
  <string>daily-manual-id</string>
</array>
<key>WorkingDirectory</key>
<string>/path/to/package</string>
<key>StartCalendarInterval</key>
<dict><key>Hour</key><integer>20</integer><key>Minute</key><integer>30</integer></dict>
```

### Linux `cron`（参考行，尚未实机验收）

```text
30 20 * * * cd /path/to/package && python3 -B -m ops lint --root /path/to/your/vault --gate --json-out /path/to/local-state/lint-report-$(date -u +\%Y\%m\%dT\%H\%M\%SZ).json --run-id run-$(date -u +\%Y\%m\%dT\%H\%M\%SZ)
```

> **支持平台口径**：当前主验收环境为 **Windows + Python 3.12+**；macOS / Linux / Android 示例仅作参考，尚未在本轮完成实机验收。
