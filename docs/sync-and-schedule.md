# 多端同步隔离与定时任务手动配置参考

本包**不内置同步引擎**，也**不自动注册任何后台定时任务或守护进程**。本文仅提供外部工具（如 Syncthing）的安全隔离配置建议、冲突巡检工具用法，以及各平台定时检查的手动配置参考。

---

## 1. 多端同步隔离原则

1. **同步不是备份**：多端同步会同步误删与误改，独立加密快照与恢复对账见 [recovery.md](recovery.md)。
2. **严禁同步的内容**：本机专属状态文件（如 `g1` 的 `--state-file`）、候选整理 SQLite 数据库与隔离导出目录、临时 `.part`/`.tmp` 文件、工具缓存、系统配置、API Key/口令/凭据（L3）。
3. **冲突文件保留原则**：发现 `*sync-conflict*` 文件时一律先保留双方副本，人工比对差异后再决定合并或留档，绝不自动覆盖或删除。

### Syncthing `.stignore` 最小参考示例

```text
// 仅忽略本机临时文件与系统元数据，不要忽略正式笔记
(?d).DS_Store
(?d)Thumbs.db
(?d)desktop.ini
*.tmp
*.part
.tmp-*
// 若将工作区放在同盘附近，确认本机状态/候选数据库不在同步根内
```

> 提示：手机中转或双机交替使用时，请确认各端 `.stignore` 规则意图一致，并分别在目标设备核实文件实际到达；“无冲突提示”不能单独证明同步已经完成。

---

## 2. 同步冲突只读巡检（`ops conflicts`）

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

## 3. 定时检查手动配置参考（不自动注册）

确有每日检查需求时，可在**常用的一台设备**上手动注册检查命令：**不要多端重复注册同一个状态写入任务**，也**不要在未验收前开启自动消息发送**。

- **纯只读命令**：`ops doctor`、`ops conflicts` 仅读取或扫描文件名，不写入任何文件。
- **只读 Vault 但写库外状态文件**：`g1/guard_state.py` 对知识库本身只读，但**会写入显式的库外 `--state-file`**；请仅在单机单任务下运行，避免多端同步该状态文件。

### Windows 任务计划程序（PowerShell 示例，仅参考）

- 操作程序：本机 Python 3.12+ 路径（如 `python.exe`）
- 参数示例：`-B -m ops doctor --root "<你的独立vault路径>"`
- 起始于：`<本包根目录>`
- 建议选项：普通交互用户权限、不唤醒计算机、实例运行中忽略新实例、超时 5 分钟。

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
  <string>doctor</string>
  <string>--root</string>
  <string>/path/to/your/vault</string>
</array>
<key>WorkingDirectory</key>
<string>/path/to/package</string>
<key>StartCalendarInterval</key>
<dict><key>Hour</key><integer>20</integer><key>Minute</key><integer>30</integer></dict>
```

### Linux `cron`（参考行，尚未实机验收）

```text
30 20 * * * cd /path/to/package && python3 -B -m ops doctor --root /path/to/your/vault >/path/to/local-log/doctor.json
```

> **支持平台口径**：当前主验收环境为 **Windows + Python 3.12+**；macOS / Linux 示例仅作参考，尚未在本轮完成实机验收。
