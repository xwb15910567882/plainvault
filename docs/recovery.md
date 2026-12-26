# 独立备份与恢复核验手册

本手册说明如何配合外部加密快照工具（如 Kopia；亦可选 restic 或 7-Zip，本包均**不自动安装或运行**）建立独立备份，并使用本包只读工具 `ops doctor`、`ops lint` 与 `ops verify-restore` 将**仓连接、默认 7 天可配新鲜度、错误记录与独立介质实际恢复**四项分列核验。

## 1. 核心原则

- **同步不是备份**：多端同步会把误删、误改与损坏同步到所有设备，不能替代独立加密快照与恢复验证。
- **四项状态分列核对**：仓连接是否可达、默认 **7 天可配置新鲜度窗口**（`--snapshot-days` 默认 `7`）是否满足、`errorCount=0` 是否成立、以及**独立物理介质实际恢复哈希是否一致**必须分别记录；`RECENT_REPORT` 仅说明单份导出 JSON 报告在窗口期内且 `errorCount=0`，**不证明备份介质在线、快照未损坏或数据可恢复**。
- **失效仅本机告警，不盲切工具**：快照失败、过期或报告不可读时仅在本机提示告警并人工排查，**绝不**在未获批准前盲目切换备份工具或宣称已自动执行快照。
- **结构检查与内容恢复分工**：`ops lint`（参见 [sync-and-schedule.md](sync-and-schedule.md)）负责日常结构/链接/规则只读检查；`ops verify-restore` 仅证明指定的冻结源目录与独立恢复目录在选定文件集合上逐文件 SHA-256 一致，**不证明文件权限、整库业务可用性，也不替你执行备份**。
- **合成演练与真实验收分离**：用本包示例或临时目录跑通对账只算工具演练；真正宣告“已具备恢复能力”必须使用独立介质上的真实快照、恢复到全新目录并留下当次核对结果（V2 升级后的“第三棒 / R4”恢复演练步骤见 [upgrade-v2.md](upgrade-v2.md) §6）。

## 2. 独立备份配置边界（建议节奏）

1. **物理隔离**：备份仓库目录必须位于 Vault 与同步目录之外（理想情况为独立物理磁盘或独立加密远端存储），严禁放在多端同步目录内。
2. **凭据保护**：备份仓库口令、加密密钥与认证凭据属于 **L3**，严禁写入 Vault、Git 仓库、快照报告或普通日志。
3. **检查节奏**：建议每 **7 天**至少完成一次独立快照，并定期抽样恢复到全新目录做字节对账。
4. **Windows 控制台编码避坑**：使用 Windows PowerShell 5.1 调用 Kopia 等 CLI 导出 JSON 快照清单时，默认控制台代码页可能破坏含非 ASCII 路径的 JSON 字符串。导出报告时请显式使用 UTF-8 输出（例如通过重定向/脚本设定 UTF-8 编码写入 `report.json`），再用本包工具解析。

## 3. 分步实操命令

以下示例在包根目录运行，要求 Python >= 3.12（仅使用标准库）。所有路径请替换为你的实际独立目录。

### 3.1 检查知识库健康状态与可选快照报告

仅检查知识库核心入口、项目登记、相对链接与 `current-brief` 标记（不传快照报告）：

```sh
python -B -m ops doctor --root vault
```

附带单设备导出的快照 JSON 报告（报告格式见 [offline/README.md](../offline/README.md)）：

```sh
python -B -m ops doctor --root vault --snapshot-report <快照报告.json> --source <来源标签> --snapshot-days 7
```

回放历史固定时点测试可附加带时区的 `--now`：

```sh
python -B -m ops doctor --root vault --snapshot-report offline/report.json --source 演示 --snapshot-days 7 --now 2020-01-05T00:00:00Z
```

退出码与状态说明：
- **体检范围说明**：
  - 显式路径参数（`doctor` 的 `--root` 与 `--snapshot-report`，以及 `verify-restore` 的 `--source` 与 `--restored`；注意 `doctor --source` 是**来源标签**而非文件路径）在整次调用首次文件系统访问前，先统一做词法预检：拒绝 Windows UNC / 网络共享 / 设备路径（含 `\\`、`//`、`\/`、`/\` 混合分隔符，返回 `UNC_PATH_REJECTED`），并拒绝 Windows 下无盘符单斜杠/单反斜杠或无根斜杠盘相对路径（如 `\vault`、`/vault`、`C:vault`，返回 `UNSUPPORTED_PATH_FORM`），再沿原始路径逐段检查每一级目录（包含中间父目录）是否含符号链接、Windows 联接点或重解析点（`UNSAFE_LINK_DETECTED`）。
  - 拆分项目强制检查 `README.md`、`CURRENT.md`、`DECISIONS.md` 三文件；单页项目检查登记单文件。
  - 公开样板 `AI-INDEX.md` 中确需的 3 条同级包引用（`../docs/workflow.md`、`../skills/knowledge-system-workflow/SKILL.md`、`../skills/project-governance-workflow/SKILL.md`）按精确未经解码的白名单豁免，并在输出 `projects.links.counts.unverified_package_refs` 中明示未核验；其他任何 `../` 或编码路径均报 `PATH_ESCAPE`。
- 聚合优先级：`FAIL > UNKNOWN > WARN > PASS`；未配置的可选项标 `NOT_CONFIGURED`，不参与聚合（若有效检查项为空则返回 `UNKNOWN`）。
- 退出码 `0`：`PASS` 或 `WARN`（例如 `LONG_CURRENT` / `STALE` 提醒）。
- 退出码 `1`：`FAIL` 或 `UNKNOWN`（例如断链、越界路径、链接/联接点、UNC 路径、快照报错、不可读文件）。
- 退出码 `2`：参数错误（例如只传 `--snapshot-report` 未传 `--source`、无效整数或未知参数）；错误输出仅返回固定 JSON 原因码，不回显原始参数值、路径或堆栈。
- 输出 JSON 仅含稳定检查编号、状态、原因码与整数计数，不输出文件正文、真实文件名或绝对路径。

### 3.2 抽样恢复并逐文件 SHA-256 对账

1. 从独立备份介质将选定快照恢复到一个**全新的独立目录**（不能是源目录本身，也不能与源目录互为父子嵌套）。
2. 执行只读字节对账：

```sh
python -B -m ops verify-restore --source <冻结源目录> --restored <独立恢复目录>
```

3. 解读结果计数（`counts`）：
   - `total`：源目录普通文件总数。
   - `matched`：两侧均存在且 SHA-256 完全一致的文件数。
   - `missing`：源目录有、恢复目录缺失的文件数。
   - `extra`：恢复目录多出的文件数。
   - `different`：两侧均存在但字节内容不同的文件数。
   - `unreadable`：扫描或读取时发生权限/IO 异常的项数（绝不静默跳过）。
4. 若 `missing + extra + different > 0` 返回 `FAIL`（退出码 `1`）；否则若 `unreadable > 0` 返回 `UNKNOWN`（退出码 `1`）；全部一致且零异常返回 `PASS`（退出码 `0`）。
5. 核对完成后，仅在你确认不再需要该临时演练副本时手动清理恢复目录；**绝不覆盖原知识库**。

## 4. 常见拒绝原因码

| 原因码 | 含义 | 处理方式 |
|---|---|---|
| `SAME_DIRECTORY` | 源与恢复目录指向同一路径 | 改用独立新目录恢复后再对账 |
| `NESTED_DIRECTORY` | 源与恢复目录互为父子目录 | 移出嵌套关系后重试 |
| `EMPTY_SAMPLE` | 源或恢复目录为空 | 确认恢复步骤是否成功，禁止用空目录冒充对账 |
| `UNSAFE_LINK_DETECTED` | 目录或文件为符号链接、Windows 联接点或重解析点 | 拒绝跟随链接，检查源/恢复目录结构 |
| `RESTORE_MISMATCH` | 存在缺失、多余或字节差异文件 | 保留现场并排查备份/恢复链路，切勿覆盖原件 |
| `UNREADABLE_FILES` | 存在不可读文件或目录 | 检查本机权限后复验 |

## 5. 测试环境说明

运行本包 `ops` 单元测试需要当前工作目录允许创建和清理临时测试子目录：

```sh
python -B -m unittest discover -s ops/tests -v
```

若在受限 Windows 沙箱中遇到临时目录 ACL 拒绝（`WinError 5`），请按“环境权限阻断”如实记录，**不要降低安全检查或修改断言**；在普通可写工作目录中复跑验证。

## 6. 当前未实机验收边界

- 本手册与 `ops` 工具当前主验收环境为 **Windows + Python 3.12+**；代码保持跨平台标准库兼容，macOS / Linux 尚未在本轮完成实机验收。
- 真实外部加密备份介质（Kopia / restic / 7-Zip）与完整异机恢复尚未由本公开包代为执行，请按自身设备条件单独验收并记录证据；V2 升级迁移与双端接续流程见 [upgrade-v2.md](upgrade-v2.md)。
