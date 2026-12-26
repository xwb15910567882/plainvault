# 受监督冷归档演练与人工执行指南

本指南说明如何在**人工逐批批准、活跃依赖保护与独立可恢复校验**的前提下，对已经完整接替且满足留存期限的历史旧版执行库内暖归档（`ops archive-old`）或只读冷归档盘点（`ops archive-plan`）与人工物理移出。本包**不开发批量冷归档 `apply`，也绝不支持永久删除**。

> **核心前提**：`ops archive-plan`、`g1/nomination.py`、`g1/temp_cards.py` 与 `g1/rehearsal.py` 的所有输出均恒为 `can_move: false` / `可移出: false`。任何文件移出知识库之前，都必须另获精确到文件与批次的人工书面批准。

---

## 0. 操作前预检（建议）

执行受监督归档前，先运行进程占用只读预检并人工确认停写与外部同步静止（详见 [sync-and-schedule.md](sync-and-schedule.md)）：

```sh
python -B -m ops check-locks --json
```

> `directory_lock_verified` 恒为 `false`，非 Windows 或失败返回 `UNKNOWN`，不可替代人工确认停写。

---

## 1. 库内单件受监督暖归档（`ops archive-old`）

`ops archive-old` 仅用于本 Vault 内的**单个已明确批准、非最终依据且无活跃依赖**的旧文件归拢（不等于独立物理介质冷归档）：

- **默认只读预览（不移动文件）**：

```sh
python -B -m ops archive-old --root <vault> --target <库内相对目标文件>
```

- **单件受控移动（必须显式指定库外备份目录与 64 位原文件 SHA-256）**：

```sh
python -B -m ops archive-old \
  --root <vault> \
  --target <库内相对目标文件> \
  --dest-dir <可选库内相对目标目录> \
  --backup-dir <库外备份目录> \
  --expected-sha256 <64位原文件SHA256> \
  --apply
```

- **内置活跃依赖硬保护（C01 / R1）**：
  - 自动从 `AI-INDEX.md` 中**全部已登记活跃项目**核心入口出发，执行广度优先（BFS）依赖追踪；
  - 支持相对 Markdown 链接、URL 编码、锚点、别名、本地嵌入及无后缀 `[[wikilink]]`；
  - 按文件身份去重防环，默认上限 **4 跳（`MAX_BFS_HOPS=4`）、1024 个不同文件（`MAX_BFS_FILES=1024`）**；
  - 若目标被活跃入口依赖、属于冻结/受限/最终决策依据、目标路径碰撞、包含符号链接/联接点，或追踪遇歧义/不可读/预算耗尽，一律 **fail-closed 拒移**。
  - 可配合 `--layout {auto,legacy,legacy-public,classic,v2}` 与 `--legacy-only`（双根并存阻断）。

---

## 2. 只读冷归档盘点（`ops archive-plan`）

对指定库内目录生成**库外只读盘点 JSON**（绝不覆盖已有输出文件，绝不移动源件）：

```sh
python -B -m ops archive-plan \
  --root <vault> \
  --archive-root <库内相对目录> \
  --out <库外盘点JSON路径> \
  --today YYYY-MM-DD \
  --media-id <独立物理介质标识> \
  --copy-verified
```

- 依据显式 `--today` 计算留存账龄（正式旧版按独立后续批次 30 / 60 / 90 天；临时任务卡按直接新版接替 30 天）。
- 缺少日期、接替证据、独立物理介质标识或副本校验确认时，相关状态一律标 `UNKNOWN`；布局双根歧义直接停止。
- 所有输出条目恒含 **`can_move: false`**，**不能**当作移动执行凭证。批量冷归档 `apply` 明确不开发。

---

## 3. 冷归档五步受监督人工流程

### 第 1 步：只读提名与到期核查

结合 `ops archive-plan` 或按项目类型选择 `g1/` 只读检查入口：

```sh
python -B -X utf8 g1/nomination.py --input <提名事实.json> --today YYYY-MM-DD
python -B -X utf8 g1/temp_cards.py --project-root <项目根> --receipt <回执.md> --as-of YYYY-MM-DD
```

- 若存在历史追溯引用、回退口未关闭、或无完整接替链，必须保留原位，**不得移出**。

### 第 2 步：离库副本恢复性预检

在复制出的独立目标副本上运行 `rehearsal.py`，核对字节一致、依赖范围已确认且无未核回执：

```sh
python -B -X utf8 g1/rehearsal.py --root <项目根> --target <库内相对旧版路径> --copy <库外冷归档副本> --scope-confirmed
```

仅当返回 `CANDIDATE` 时，才表示“可提交人工复核”；`REVIEW` 与 `KEEP` 一律原位保留。

### 第 3 步：精确批次人工批准与登记

在项目的 `DECISIONS.md`（或正式批准记录）中追加明确批准条目，写明：

1. 唯一批准批号与日期；
2. 拟归档文件的精确相对路径与 SHA-256 摘要；
3. 独立物理冷归档存放位置（必须位于同步目录与本库之外，同盘另存不释放物理空间）与找回索引路径；
4. 明确声明“**仅归档移出，禁止永久删除**”。

### 第 4 步：外部复制、独立恢复演练与回执（先验证可恢复，再人工移出）

1. 将目标文件**复制**到独立的物理冷归档目录（保留相对目录结构与只读属性），并记录全批 SHA-256 清单与找回索引。
2. **移出前必须完成独立恢复验证**：从冷归档目录将本批文件另行复制到**全新的隔离验证目录**（不得复用源目录或冷归档目录），运行 `ops verify-restore` 对账：

```sh
python -B -m ops verify-restore --source <待归档冻结源目录> --restored <全新独立恢复验证目录>
```

3. 确认 `missing=0`、`extra=0`、`different=0`、`unreadable=0` 且 `status=PASS`，人工抽查恢复副本可读性及可回查入口路径无误，再记录冷归档回执（含日期、批号、源与归档路径映射、恢复验证结果及 SHA-256）。**任何未核实项必须保留原位，不得移出。**
4. 仅在恢复验证通过且回执落盘回读核实后，由人工将原位旧件移入隔离暂存区（观察期结束后再决定清理），并运行 `ops lint --root <vault> --gate`（或 `ops doctor --root <vault>`）检查声明范围内入口。
   > **范围提示**：只读门禁仅检查声明范围，不能单独证明全库或远端设备的所有历史引用均已清除；跨项目或历史文档引用仍须人工核对。

### 第 5 步：回退边界与后续定期抽检

- 若移出后发现仍被引用或存在冲突：立即从冷归档副本**原样拷回**、回读校验 SHA-256 并登记回退记录，**切勿覆盖已产生的新内容**。
- 移出后仍应定期从冷归档目录抽取样本恢复到新临时目录核对可读性与 SHA-256，防止存储介质静默损坏。

---

## 4. 明确排除事项

- **不开发批量冷归档 `apply`、不自动删除**：任何工具均不会按天数或规则自动批量移出或永久删除知识库文件。
- **不替代独立备份**：冷归档只针对已确认退休的单批旧文件；全库容灾请配合 [recovery.md](recovery.md) 的独立加密快照与恢复对账流程。
- **不承诺多端同步已收齐**：移出前须确认各常用设备均已不再依赖该旧版本（见 [sync-and-schedule.md](sync-and-schedule.md)）。
