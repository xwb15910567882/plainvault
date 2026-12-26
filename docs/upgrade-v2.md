# 本心库（PlainVault）V2 布局安装、受监督迁移与双端接续指南

本指南说明两类互相独立的路径：**全新安装 V2 双语布局**，以及**将既有纯旧布局知识库受监督迁移至 V2 布局**（含设备 A 施工清单 `H1–H6`、设备 B 只接收清单 `C1–C3`，以及跨助手冷接手与独立恢复验收“第三棒 / R4”）。

> **口径与授权声明**：
> 1. 本文档中的命令示例与验收分组均为**公开虚构夹具口径**；**不得**将私有设备历史测试当作本公开仓的实机验证结论。
> 2. **任何真实个人知识库的迁移、清退旧根或定时任务替换，均须由用户另行逐库明确批准**；工具输出 `PASS`、清单文件存在或退出码为 `0` 均不替代人工批准。
> 3. **新装与迁移分离**：默认 `ops init` 仍保持 `--layout legacy` 兼容不变，绝不强制改名或迁移已有知识库。
> 4. **路径占位符规则**：以下所有 `<...>` 均为占位符，执行前须替换为本机真实路径；**含空格的路径必须用双引号包裹**。

---

## 1. 路径 A：全新安装 V2 布局（推荐新用户）

从**包含 `ops/` 的工具包根目录**执行（要求 Python >= 3.12 标准库，零第三方依赖），目标 `<目标包目录>` 必须是**已存在的空目录**：

```sh
python -B -m ops init --target "<目标包目录>" --layout v2
```

- 默认 `--layout legacy` 保留既有 V1.0.0 英文骨架（`personal/`、`projects/`、`inbox/`、`templates/`）不变，确保旧脚本与教程兼容。
- `init --layout v2` 初始化的是**目标包根目录**（创建并核验 **27 份**文件），直接子项为：
  - `"<目标包目录>/vault"`（**知识库根**）
  - `"<目标包目录>/skills"`（通用技能目录）
  - `"<目标包目录>/SKILLS-INDEX.md"`（技能元数据与校验和索引）
- **区分“初始实际创建目录”与“按需规划目录”**：
  - **初始实际创建**（位于 `<目标包目录>/vault/` 下）：
    - `01-Profile-个人档案/`（个人事实隔离区，含示例 `USER.md`，默认禁止通用读取）
    - `02-Projects-项目/`（已登记虚构示例项目：`community/` 拆分项目与 `reading-plan.md` 单页项目）
    - `03-Inbox-收件箱/`（含空目录 `Candidates-候选/`、`Pending-待确认/triage-demo.md` 与 `收集箱/` 下的 `README.md` / `quick-notes.md`）
    - `04-Archive-归档/`（含空子目录 `History-历史版本/`、`Deploy-系统部署/`、`受限历史/`）
    - `05-System-系统/Templates-模板/`（**`05-System-系统/` 初始仅生成 `Templates-模板/`**）
  - **按需规划（初始不预建，后续使用到才按需创建）**：
    - `05-System-系统/` 下 `scripts/`、`schemas/`、`sync/`、`State-状态/`、`Acceptance-验收/`、`LongTerm-长期信息档案/`
- **初始化后只读自检**（注意 `lint` 的 `--root` 传**知识库根**，`check-skills` 的 `--root` 传**目标包目录**）：

```sh
python -B -m ops lint --root "<目标包目录>/vault" --gate
python -B -m ops check-skills --root "<目标包目录>"
```

  - `ops lint --root "<目标包目录>/vault" --gate` 仅当 `status=PASS` 时退出码为 `0`；**若误传 `"<目标包目录>"`（包根而非 `vault`），将返回 `1 / UNKNOWN`**。

---

## 2. 路径 B：既有旧库受监督迁移（`ops refactor-tree`）

`ops refactor-tree` 仅支持**明确识别的纯旧布局 → V2 布局**，遇到新旧双根混合、冲突、越界或未授权受限内容一律停机。工具包、`<库外工作目录>` 与 `<库外独立备份目录>` **必须**全部位于被迁移 Vault 与外部同步目录之外，工作目录与备份目录**须预先创建好且互不重叠**。

> **重要提醒**：`--dry-run`、`--apply`、`--verify`、`--rollback` 四种模式互斥，默认为 `--dry-run` 只读预演。

### 2.1 辅助进程锁预检（不替代人工确认）

```sh
python -B -m ops check-locks --json
```

- 仅只读计数 `Obsidian.exe`、`syncthing.exe`、`codex.exe`，不输出命令行、路径或账号，绝不终止进程。
- 非 Windows 或查询失败返回 `UNKNOWN`；结果恒含 `"directory_lock_verified": false`。
- **锁预检硬门槛**：两批 `--apply` 与 `--rollback` 均要求锁预检为 **`PASS`**，**`WARN` 与 `UNKNOWN` 一律阻断写入/回退**。
- 暂停外部同步**不保证** `syncthing.exe` / `Obsidian.exe` 进程已退出（进程仍在会返回 `WARN` 并阻断）；**非 Windows 平台因锁预检返回 `UNKNOWN`，当前不能按该流程直接执行写迁移**。
- 零进程仍**不证明**目录无文件锁，执行写入前必须人工确认停写与同步静止。

### 2.2 预演（默认，不改源库）

```sh
python -B -m ops refactor-tree \
  --root "<待迁移vault>" \
  --work-dir "<库外工作目录>" \
  --target-backup "<库外独立备份目录>" \
  --dry-run
```

预演仅向预先建好的 `<库外工作目录>` 写入计划 JSON（含 `plan_sha256`、`apply_ready`、逐件 `old → new` 映射、Vault 内入口定向改写清单、可清退空目录列表 `retirable_dirs`、冲突与 `restricted_unapproved`），**不改动源库任何文件**。

> **受限原件批准门槛（极易误踩）**：
> - 默认预演遇到私人、冻结或受限原件时，虽然可返回退出码 `0`（`DRY_RUN_OK`、`conflicts=0`），但会出现 `restricted_unapproved > 0` 且 **`apply_ready: false`**。此时**必须停在预演阶段，不可直接 `--apply`**。
> - 仅在用户明确批准按字节哈希原样搬移上述受限原件后，**重新执行带 `--approve-restricted-move` 的 `--dry-run`**：
>
> ```sh
> python -B -m ops refactor-tree \
>   --root "<待迁移vault>" \
>   --work-dir "<库外工作目录>" \
>   --target-backup "<库外独立备份目录>" \
>   --dry-run \
>   --approve-restricted-move
> ```
>
> - 确认新计划 **`apply_ready: true`**、逐项复核新计划内容并绑定**新的 64 位 `plan_sha256`**；**严禁对 `apply_ready: false` 的旧计划仅在 `--apply` 时补加 `--approve-restricted-move`**。

### 2.3 第一批应用（搬移与 Vault 内入口定向改写）与核验

```sh
python -B -m ops refactor-tree \
  --root "<待迁移vault>" \
  --work-dir "<库外工作目录>" \
  --target-backup "<库外独立备份目录>" \
  --apply \
  --plan "<work-dir内的plan.json>" \
  --expected-plan-sha256 "<64位plan_sha256>" \
  --confirm-single-writer \
  --confirm-sync-idle \
  --confirm-backup-verified
```

- 执行前提：所绑定计划必须 **`apply_ready: true`**、三项人工确认齐备且锁探测为 **`PASS`**（`WARN`/`UNKNOWN` 均阻断）。若本批计划已于 `--dry-run` 时带 `--approve-restricted-move` 生成并获批，可按同一计划指纹一致执行。
- 执行顺序：先备份至库外独立目录并回读校验，再逐件搬移并持久化写入库外 journal，最后仅定向改写 **Vault 内的现行入口**（如 `AI-INDEX.md`、项目入口与模板引用；**库外 `skills/` 不属于 Vault 迁移范围**）。历史正文与历史链接原样保全，隐含目录（`.obsidian/`、`.agents/`、`.stfolder/`、`.stversions/`、`.trash/`）不动。

第一批完成后执行核验：

```sh
python -B -m ops refactor-tree \
  --root "<待迁移vault>" \
  --work-dir "<库外工作目录>" \
  --target-backup "<库外独立备份目录>" \
  --verify \
  --plan "<work-dir内的plan.json>" \
  --expected-plan-sha256 "<64位plan_sha256>"
```

### 2.4 第二批应用（清退严格空旧根）与最终核验

确认第一批核验无异常、无残留文件/隐藏项/联接且已另行批准清退空旧根后执行（同样须三项人工确认且锁探测 **`PASS`**）：

```sh
python -B -m ops refactor-tree \
  --root "<待迁移vault>" \
  --work-dir "<库外工作目录>" \
  --target-backup "<库外独立备份目录>" \
  --apply \
  --plan "<work-dir内的plan.json>" \
  --expected-plan-sha256 "<64位plan_sha256>" \
  --retire-empty-legacy-roots \
  --confirm-single-writer \
  --confirm-sync-idle \
  --confirm-backup-verified
```

随后再次执行 `--verify`（可附加 `--today YYYY-MM-DD` 固定自然日供内部 `ops lint` 核验）：

```sh
python -B -m ops refactor-tree \
  --root "<待迁移vault>" \
  --work-dir "<库外工作目录>" \
  --target-backup "<库外独立备份目录>" \
  --verify \
  --plan "<work-dir内的plan.json>" \
  --expected-plan-sha256 "<64位plan_sha256>" \
  --today YYYY-MM-DD
```

- **`--verify` 完成判据（勿只看退出码）**：`--verify` 返回 `WARN` 时退出码仍可能为 **`0`**（例如第一批后仍留严格空旧根，或 `classic` 布局缺 `USER.md` 均不算迁移完成）。**绝不能仅凭退出码 `0` 宣布完成**；必须同时核对输出 JSON 中 **`"reason": "VERIFIED_COMPLETE"`** 与 **`"migration_complete": true`**，且内部 `ops lint` 通过。

### 2.5 逆向回退（`--rollback`）

若迁移中断、核验未通过或决定取消升级（同样须三项人工确认且锁探测 **`PASS`**）：

```sh
python -B -m ops refactor-tree \
  --root "<待迁移vault>" \
  --work-dir "<库外工作目录>" \
  --target-backup "<库外独立备份目录>" \
  --rollback \
  --plan "<work-dir内的plan.json>" \
  --expected-plan-sha256 "<64位plan_sha256>" \
  --confirm-single-writer \
  --confirm-sync-idle \
  --confirm-backup-verified
```

- **条件回退边界**：按持久化 journal 逆序仅撤回仍与本批记录匹配的已验证动作；若遇到第三方修改、路径被占用或持久化状态未知，立即冻结关联组并保留双方文件与备份，**绝不整库覆盖**。

---

## 3. 迁移与接收前共同前置条件（设备 A & B）

在设备 A 启动施工或设备 B 启动接收之前，两端都必须先完成：

1. **保全旧定时任务与本机状态**：导出备份现行定时任务定义（含 `AtLogOn` 登录触发器）、薄启动器配置与本机状态文件（保存在同步根之外）。
2. **获批暂停旧写端与登录触发**：经批准暂停所有指向旧目录的定时任务、登录触发脚本与自动写入端，防止迁移窗口内旧任务重新创建旧根幽灵目录。
3. **接收前先完成 `.stignore` 配置与核验**：设备 B 必须在**首次启用或恢复同步接收前**，按 [sync-and-schedule.md](sync-and-schedule.md) §1 独立配置并核验 `.stignore`（覆盖 `.obsidian/workspace*.json` 等易变缓存并保留 `.obsidian/app.json`、`.obsidian/templates.json`），**不可等接收完成后再首次检查**。

---

## 4. 设备 A 施工清单（H1–H6）

主施工设备 A 必须逐项完成并留痕（每项独立核对，不得合并略过）：

- **H1 独立保全与备份**：在迁移前完成 Vault 的库外独立加密备份，并实际抽样恢复验证可用；确保预先建好的 `<库外工作目录>` 与 `<库外独立备份目录>` 均位于 Vault 与同步根之外、互不重叠，且与正式库保留独立副本。
- **H2 库外暂存与版本核对**：将本心库工具包放在被迁移库之外运行，避免 Windows 目录句柄自锁；核对 Python >= 3.12 与工具包版本一致，避免用旧脚本混跑新计划。
- **H3 停写、锁预检与同步静止**：在已完成“暂停旧写端与登录触发”前置条件下，人工关闭编辑器、AI 助手与后台脚本，暂停外部同步并确认静止；运行 `python -B -m ops check-locks --json` 确认 **`PASS`**（注意：暂停同步不保证进程退出，非 Windows 或 `WARN`/`UNKNOWN` 会阻断后续写入；`directory_lock_verified` 恒为 `false`）。
- **H4 预演审阅与指纹绑定**：执行 `--dry-run`，逐项审查 `old → new` 映射、Vault 内入口定向改写、冻结/单页/例外与受限原件；若存在 `restricted_unapproved`，停在预演，获批后重跑带 `--approve-restricted-move` 的 `--dry-run` 并确认 **`apply_ready: true`**，记录并绑定**新的 `plan_sha256`**。
- **H5 分批应用、回读核验与交付摘要记录**：严格按第一批（搬移与 Vault 内入口改写）→ `--verify` → 第二批（`--retire-empty-legacy-roots`）→ `--verify` 执行；同时核对 **`reason: "VERIFIED_COMPLETE"`** 与 **`migration_complete: true`**、历史原件 SHA-256 零修改、现行入口零新增断链；记录本批交付文件摘要（SHA-256）与现行入口指针供 B 端核对。若中途中断或异常，先据 journal 与摘要判定实际状态（未知不盲目重放），必要时用 `--rollback` 逆序回退并冻结冲突项。
- **H6 旧任务最终替换与重启复查**：迁移核验通过且解除观察冻结后，将此前已暂停的旧定时任务（或旧 `g1/guard_state.py` 调度）按批准最终替换为单一每日只读 `ops lint`（见 [sync-and-schedule.md](sync-and-schedule.md)）；在重启或重新登录后复查无旧根幽灵目录；**不删除历史备份，不跨设备复制本机运行态**。

---

## 5. 设备 B 只接收清单（C1–C3）

设备 A 交付摘要与现行指针并解除同步暂停后，协同设备 B 按下列严格顺序执行：

- **C1 前置版本与 `.stignore` 就绪 → 同版接收核验**：
  1. **先**确认设备 B 已完成 §3 前置（旧写端与登录触发已暂停、本机 `.stignore` 已在接收前生效）；
  2. **先**将设备 B 的工具包升级并核对至与设备 A **完全相同版本**（**旧工具不得作为新布局验收依据**）；
  3. 若经手机或移动设备中转，**单列中转核验记录**（核对中转前后文件数、关键哈希与无冲突）；
  4. 接收后对设备 A 交付清单中的**同一组文件**核对 SHA-256、V2 目录结构与现行入口指针，确认无旧根幽灵与 `*sync-conflict*` 冲突文件，再使用**同版**工具运行 `python -B -m ops lint --root "<vault>" --gate`。
- **C2 重绑薄启动器与客户端入口、交接唯一写端**：在 C1 全部核验通过后，更新设备 B 本机薄启动器显式配置与桌面/CLI 客户端授权项目路径绑定，复查无指向旧目录的启动脚本或登录触发任务；确认两端状态一致后，才正式交接唯一写端。
- **C3 只接收不重迁与安全降级**：**严禁在设备 B 再次执行 `ops refactor-tree --apply`**；若设备 B 处于离线、依赖手机中转尚未落地、存在同步冲突、或工具版本落后于设备 A，必须保持**只读**并将接收状态如实标记为 **`UNKNOWN`**，暂停写入直至条件一致。

---

## 6. 第三棒 / R4：跨助手冷接手与独立恢复验收

迁移与双端接收完成后，用**同一虚构项目**执行一次独立冷接手与恢复对账，并将**虚构夹具演练**与**另行获准的一次真实任务**分列记录：

1. **按端记录只给项目名冷启动接手**：重启或切换新会话/另一助手，仅告知项目名，按端分别记录以下全部指标：
   - 规则入口发现情况；
   - 自动加载情况 vs 手动读取情况（未实测自动加载时如实标 `UNKNOWN`）；
   - 本地读写权限与缺件拒绝行为（只读不假报已写入，缺权限标 `MANUAL_CONTEXT`）；
   - 获准写入草稿时的实际字节差异与写后回读结果（正式历史原件零改动）；
   - 能否准确命中现行版本、`CURRENT.md`（或单页）与唯一下一步；
   - **补讲路径或纠正次数**与**耗时**。
2. **独立新结构快照恢复对账**：从设备 A 完成迁移后的**新结构独立快照**中，选取代表性项目的 `README.md`、`CURRENT.md` 与关联成果，恢复到**全新库外空目录**，使用只读工具逐字节对账：

```sh
python -B -m ops verify-restore --source "<冻结源样本目录>" --restored "<库外全新恢复样本目录>"
```

   - **结构校验与内容恢复分开记录**：`ops lint`（结构/链接/规则检查）PASS 不替代 `ops verify-restore`（逐字节内容一致），反之亦然。
   - 若当前缺少第二台物理设备、手机中转环境、独立物理备份介质或真实任务授权，必须在验收记录中明确标为**待实机验收**，**切勿**为制造覆盖而构造真实同步冲突或把虚构演练冒充实机结论。
