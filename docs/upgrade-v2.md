# 本心库（PlainVault）V2 布局安装、受监督迁移与双端接续指南

本指南说明两类互相独立的路径：**全新安装 V2 双语布局**，以及**将既有纯旧布局知识库受监督迁移至 V2 布局**（含设备 A 施工清单 `H1–H6`、设备 B 只接收清单 `C1–C3`，以及跨助手冷接手与独立恢复验收“第三棒 / R4”）。

> **口径与授权声明**：
> 1. 本文档中的命令示例与验收分组均为**公开虚构夹具口径**；**不得**将私有设备历史测试当作本公开仓的实机验证结论。
> 2. **任何真实个人知识库的迁移、清退旧根或定时任务替换，均须由用户另行逐库明确批准**；工具输出 `PASS`、清单文件存在或退出码为 `0` 均不替代人工批准。
> 3. **新装与迁移分离**：默认 `ops init` 仍保持 `--layout legacy` 兼容不变，绝不强制改名或迁移已有知识库。

---

## 1. 路径 A：全新安装 V2 布局（推荐新用户）

在已存在的**空目录**中初始化 V2 双语净空布局（要求 Python >= 3.12 标准库，零第三方依赖）：

```sh
python -B -m ops init --target <已存在空目录> --layout v2
```

- 默认 `--layout legacy` 保留既有 V1.0.0 英文骨架（`personal/`、`projects/`、`inbox/`、`templates/`）不变，确保旧脚本与教程兼容。
- 显式 `--layout v2` 创建 V2 五个顶层目录：
  - `01-Profile-个人档案/`（个人事实隔离区，默认禁止通用读取）
  - `02-Projects-项目/`（已登记活跃项目；支持三文件拆分项目与单页项目）
  - `03-Inbox-收件箱/`（含 `Candidates-候选/`、`Pending-待确认/`、`收集箱/` 等按需子目录）
  - `04-Archive-归档/`（含 `History-历史版本/`、`Deploy-系统部署/`、`受限历史/` 等按需子目录）
  - `05-System-系统/`（含 `scripts/`、`schemas/`、`sync/`、`State-状态/`、`Acceptance-验收/`、`LongTerm-长期信息档案/`、`Templates-模板/` 等）
- 初始化后执行一次只读自检（仅当 `status=PASS` 时退出码为 `0`）：

```sh
python -B -m ops lint --root <新库目录> --gate
```

---

## 2. 路径 B：既有旧库受监督迁移（`ops refactor-tree`）

`ops refactor-tree` 仅支持**明确识别的纯旧布局 → V2 布局**，遇到新旧双根混合、冲突、越界或未授权受限内容一律停机。工具包、`--work-dir` 与 `--target-backup` **必须**全部位于被迁移 Vault 与外部同步目录之外，且工作目录与备份目录**互不重叠**。

> **重要提醒**：`--dry-run`、`--apply`、`--verify`、`--rollback` 四种模式互斥，默认为 `--dry-run` 只读预演。

### 2.1 辅助进程锁预检（不替代人工确认）

```sh
python -B -m ops check-locks --json
```

- 仅只读计数 `Obsidian.exe`、`syncthing.exe`、`codex.exe`，不输出命令行、路径或账号，绝不终止进程。
- 非 Windows 或查询失败返回 `UNKNOWN`；结果恒含 `"directory_lock_verified": false`。
- 零进程**不证明**目录无锁；执行写入前必须人工确认停写与同步静止。

### 2.2 预演（默认，不改源库）

```sh
python -B -m ops refactor-tree --root <待迁移vault> --work-dir <库外工作目录> --target-backup <库外独立备份目录> --dry-run
```

预演仅向 `--work-dir` 写入计划 JSON（含 `plan_sha256`、逐件 `old → new` 映射、入口定向改写清单、可清退空目录列表 `retirable_dirs`、冲突与例外项），**不改动源库任何文件**。人工逐项审阅并确认冲突为零后，记录 64 位十六进制 `plan_sha256`。

### 2.3 第一批应用（搬移与定向改写）与核验

```sh
python -B -m ops refactor-tree \
  --root <待迁移vault> \
  --work-dir <库外工作目录> \
  --target-backup <库外独立备份目录> \
  --apply \
  --plan <work-dir内的plan.json> \
  --expected-plan-sha256 <64位plan_sha256> \
  --confirm-single-writer \
  --confirm-sync-idle \
  --confirm-backup-verified
```

- 仅当你已明确批准按字节哈希原样搬移私人、冻结或受限原件时，才额外传入 `--approve-restricted-move`。
- 执行顺序：先备份至库外独立目录并回读校验，再逐件搬移并持久化写入库外 journal，最后定向更新索引/技能/模板等现行入口（历史正文与历史链接原样保全，隐含目录如 `.obsidian/`、`.agents/`、`.stfolder/`、`.stversions/`、`.trash/` 不动）。

第一批完成后执行核验：

```sh
python -B -m ops refactor-tree \
  --root <待迁移vault> \
  --work-dir <库外工作目录> \
  --target-backup <库外独立备份目录> \
  --verify \
  --plan <work-dir内的plan.json> \
  --expected-plan-sha256 <64位plan_sha256>
```

> 第一批核验后若仍保留严格空旧根，报告会如实保持 `migration_complete: false`（`WARN`，过渡态），不会误报迁移完成。

### 2.4 第二批应用（清退严格空旧根）与最终核验

确认第一批核验无异常、无残留文件/隐藏项/联接且已另行批准清退空旧根后执行：

```sh
python -B -m ops refactor-tree \
  --root <待迁移vault> \
  --work-dir <库外工作目录> \
  --target-backup <库外独立备份目录> \
  --apply \
  --plan <work-dir内的plan.json> \
  --expected-plan-sha256 <64位plan_sha256> \
  --retire-empty-legacy-roots \
  --confirm-single-writer \
  --confirm-sync-idle \
  --confirm-backup-verified
```

随后再次执行 `--verify`（可附加 `--today YYYY-MM-DD` 固定自然日供内部 `ops lint` 核验）：

```sh
python -B -m ops refactor-tree \
  --root <待迁移vault> \
  --work-dir <库外工作目录> \
  --target-backup <库外独立备份目录> \
  --verify \
  --plan <work-dir内的plan.json> \
  --expected-plan-sha256 <64位plan_sha256> \
  --today YYYY-MM-DD
```

- 仅当所有搬移与改写备份/哈希复核通过、无残留旧根、新 V2 布局有效且内部 `ops lint` 返回 `PASS` 时，结果才会置 `migration_complete: true`（退出码 `0`）。

### 2.5 逆向回退（`--rollback`）

若迁移中断、核验未通过或决定取消升级：

```sh
python -B -m ops refactor-tree \
  --root <待迁移vault> \
  --work-dir <库外工作目录> \
  --target-backup <库外独立备份目录> \
  --rollback \
  --plan <work-dir内的plan.json> \
  --expected-plan-sha256 <64位plan_sha256> \
  --confirm-single-writer \
  --confirm-sync-idle \
  --confirm-backup-verified
```

- **条件回退边界**：按持久化 journal 逆序仅撤回仍与本批记录匹配的已验证动作；若遇到第三方修改、路径被占用或持久化状态未知，立即冻结关联组并保留双方文件与备份，**绝不整库覆盖**。

---

## 3. 设备 A 施工清单（H1–H6）

主施工设备 A 必须逐项完成并留痕（每项独立核对，不得合并略过）：

- **H1 独立保全与备份**：在迁移前完成 Vault 的库外独立加密备份，并实际抽样恢复验证可用；确保 `--work-dir` 与 `--target-backup` 均位于 Vault 与同步根之外、互不重叠，且与正式库保留独立副本。
- **H2 库外暂存与版本核对**：将本心库工具包放在被迁移库之外运行，避免 Windows 目录句柄自锁；核对 Python >= 3.12 与工具包版本一致，避免用旧脚本混跑新计划。
- **H3 停写、锁预检与同步静止**：人工关闭或停写所有编辑器、AI 助手与后台脚本，暂停外部同步并确认当前处于静止状态；运行 `python -B -m ops check-locks --json` 作为辅助提示（注意 `directory_lock_verified` 恒为 `false`）。
- **H4 预演审阅与指纹绑定**：执行 `--dry-run`，逐项审查计划内的全部 `old → new` 映射、入口定向改写、冻结/单页/例外与受限项；确认冲突为零且旧根幽灵情况清晰后，人工记录并绑定 `plan_sha256` 再批准 `--apply`。
- **H5 分批应用、回读核验与逆向回退**：严格按第一批（搬移与定向改写）→ `--verify` → 第二批（`--retire-empty-legacy-roots`）→ `--verify` 执行；确认历史原件 SHA-256 零修改、现行入口零新增断链且 `migration_complete: true`；若中途中断或异常，先据 journal 与摘要判定实际状态（未知不盲目重放），必要时用 `--rollback` 逆序回退并冻结冲突项。
- **H6 旧状态与旧定时任务清退**：若本机此前挂有旧定时任务或 `g1/guard_state.py` 调度，先导出备份旧任务定义与本机状态文件，再经批准替换为单一每日只读 `ops lint`（见 [sync-and-schedule.md](sync-and-schedule.md)）；排查 `AtLogOn` 等旧登录触发器，防止重启后重新创建旧根幽灵目录；**不删除历史备份，不跨设备复制本机运行态**。

---

## 4. 设备 B 只接收清单（C1–C3）

其他协同设备 B 在设备 A 完成迁移并解除同步暂停后，按下列三项顺序执行：

- **C1 接收与哈希/布局核验**：通过外部同步或移动中转接收完成后，不要仅凭“同步空闲”判断已收齐；独立核对代表性关键文件 SHA-256、确认 V2 五顶层目录齐备且无旧根幽灵与 `*sync-conflict*` 冲突文件，并运行 `python -B -m ops lint --root <vault> --gate`；同时确认设备 B 自身的 `.stignore` 已按 [sync-and-schedule.md](sync-and-schedule.md) 独立配置生效（该文件不随库同步）。
- **C2 薄启动器、客户端入口与工具版本一致**：将设备 B 的工具包更新至与设备 A 相同的发行版本；更新本机薄启动器（指向新库或新入口的显式配置）以及桌面/CLI 客户端的授权项目路径绑定；排查是否残留指向旧目录的启动脚本或定时任务。
- **C3 只接收不重迁与安全降级**：**严禁在设备 B 再次执行 `ops refactor-tree --apply`**；若设备 B 处于离线、依赖手机中转尚未落地、存在同步冲突、或工具版本落后于设备 A，必须将接收状态如实标记为 `UNKNOWN`，安全降级为只读核对并暂停写入，待条件一致后再恢复协作。

---

## 5. 第三棒 / R4：跨助手冷接手与独立恢复验收

迁移与双端接收完成后，用**同一虚构项目**执行一次独立冷接手与恢复对账，并分别记录“工具演练”与“真实设备验收”：

1. **只给项目名冷启动接手**：重启或切换新会话/另一助手，仅告知虚构项目名，逐项核查并记录：
   - 规则入口发现与自动/手动加载情况（未验证自动加载时如实标注）；
   - 本地读写权限与缺件拒绝行为（只读不假报已写入，缺权限标 `MANUAL_CONTEXT`）；
   - 能否从 `AI-INDEX.md` 准确命中现行版本、`CURRENT.md`（或单页）与唯一下一步；
   - 若获准写入草稿，写后回读并确认字节差异与正式历史原件零改动；
   - 如实记录用户补讲路径或纠正次数。
2. **独立新结构快照恢复对账**：从设备 A 完成迁移后的**新结构独立快照**中，选取代表性项目的 `README.md`、`CURRENT.md` 与关联成果，恢复到**全新库外空目录**，使用只读工具逐字节对账：

```sh
python -B -m ops verify-restore --source <冻结源样本目录> --restored <库外全新恢复样本目录>
```

   - **结构校验与内容恢复分开记录**：`ops lint`（结构/链接/规则检查）PASS 不替代 `ops verify-restore`（逐字节内容一致），反之亦然。
   - 若当前缺少第二台物理设备、手机中转环境或独立物理备份介质，必须在验收记录中明确标为**待实机验收**，**切勿**为制造覆盖而构造真实同步冲突或把模拟结果冒充实机结论。
