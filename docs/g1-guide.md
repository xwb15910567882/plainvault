# G1 端到端串联使用指南

本指南把 `g1/` 下的独立标准库工具串联成一条完整的“**受控换版 -> 查漏与状态持久化 -> 周期只读复核 -> 离库恢复预检**”工作流。所有工具均**不会自动移动、归档或删除文件**（所有提名输出均保持 `can_move: false` / `可移出: false`）。

> **适用范围提醒**：`g1/` 仅适用于同目录、同文件族且带显式版本号（如 `v0.1` -> `v0.2`）的项目。长期保持固定文件名的轻量项目请使用 [handoff.md](handoff.md) §4 的手工闭环流程，不要强套 `g1` 脚本。

---

## 1. 五步串联流程

### 第 1 步：正式换版预检与受控启用（`release_apply.py`）

默认仅执行只读预检，不改动任何文件（换版请求 JSON 中 `"layout"` 支持 `"classic"`、`"community"`、`"legacy"`、`"legacy-public"`、`"v2"`）：

```sh
python -B -X utf8 g1/release_apply.py --root <项目根> --request <请求.json> --today YYYY-MM-DD
```

仅在真实批准原文已登记、预检返回 `CHECKED` 且已准备**项目外备份目录**时，才可显式加 `--apply` 启用：

```sh
python -B -X utf8 g1/release_apply.py --root <项目根> --request <请求.json> --today YYYY-MM-DD --apply --backup-root <项目外已有备份目录>
```

> **回退边界与前提**：`release_apply.py` 假设**单写入端**，按逐文件替换执行（先写批准记录、最后写 `CURRENT.md`）。若中途失败，在回退暂存完成刷盘后、执行替换前再次核对目标原字节：仅回滚仍等于本次写入字节的目标；若检测到第三方并发更新，绝不覆盖第三方内容，而是将对应文件明列为**人工恢复项**，交人工核对备份。本工具不承诺任意并发下的整批原子回退。

### 第 2 步：首次建立查漏可信基线（`guard_state.py --init`）

状态文件**必须位于知识库根目录之外**，且 `--init` 仅允许新建（已有状态文件一律拒绝覆盖）：

```sh
python -B -X utf8 g1/guard_state.py --root vault --layout community --state-file <库外状态.json> --today YYYY-MM-DD --init
```

*(支持 `--layout {classic,community,legacy,legacy-public,v2}`；经典 `10-项目` 布局默认 `classic`；V2 双语布局使用 `--layout v2` 并定位 `02-Projects-项目`；`legacy` 与 `legacy-public` 等价于 `community`。**若检测到新旧项目根并存将直接报 `DUAL_PROJECT_ROOTS` 阻断；不同布局严禁共用或静默改写同一个状态文件。**)*

> **日常调度说明**：日常维护推荐统一使用单一每日只读 `ops lint`（见 [sync-and-schedule.md](sync-and-schedule.md)）；**不再**强制单独挂载 `guard_state.py` 定时任务，旧任务保留为按需显式调用。

### 第 3 步：日常发布查漏与告警去重（`guard_state.py`）

```sh
python -B -X utf8 g1/guard_state.py --root vault --layout community --state-file <库外状态.json> --today YYYY-MM-DD
```

*(V2 布局请将 `--layout community` 改为 `--layout v2`；`gap_check.py` 同样支持 `--layout {classic,community,legacy,legacy-public,v2}`。)*

- 合法单跳或多跳完整接替链会推进对应健康项目的可信基线。
- 断链、分叉、重复批号、缺批准、日期倒退或未来日期均触发告警并**保留该异常项目旧可信基线**（同库其他健康项目独立推进）。
- `new_alert: true` 仅表示出现未曾记录的新异常，**不代表通知已送达**；同一异常连续运行二次时 `new_alert: false`（去重），修复恢复后再复发会重新置 `true`。
- 状态文件缺失、JSON/结构损坏（含列表元素或可信记录字段非法）或布局不符均返回 `STOP`（退出码 `2`），**保留原状态文件不变，绝不静默重建**。
- 写入前校验序列化结果不超过读取上限（超限返回 `STATE_TOO_LARGE`）。**发布前写入失败**（`published: false`、`state_written: false`）保留原状态文件不变；**已落盘但发布后回读未核实**返回 `PUBLISHED_READBACK_UNVERIFIED`（`state_written: true`、`published: true`、`readback_verified: false`、退出码 `2`），须保留现场并人工核对目标状态文件，**切勿自动删除或重建**。
- 普通检查遇到空基线或新登记项目时**不会自动建立信任**（报 `NEW_SCOPE` 待核提示）；仅在显式指定 `--enroll <项目名>` 时纳入该**单个**指定项目，不顺带批准其他项目。

### 第 4 步：正式旧版与临时任务卡到期只读提名

- **正式旧版（30 / 60 / 90 天按独立后续正式批次计算）**：

```sh
python -B -X utf8 g1/nomination.py --input g1/examples/nomination-input.json --today 2027-02-01
```

- **临时任务卡（直接新版完整接替满 30 天）**：

```sh
python -B -X utf8 g1/temp_cards.py --project-root g1/examples/temp-card-project --receipt 回执.md --as-of 2026-12-01
```

- **既有同步回执只读保护核查**：

```sh
python -B -X utf8 g1/receipt_inspector.py --project-root g1/examples/receipt-project --receipt receipt.json
```

### 第 5 步：离库副本恢复性预检（`rehearsal.py`）

```sh
python -B -X utf8 g1/rehearsal.py --root g1/examples/rehearsal-project --target "版本/说明 V1.0.md" --copy g1/examples/rehearsal-copy.md --scope-confirmed
```

返回 `CANDIDATE` 仍只代表“可提交人工复核”，`can_move` 恒为 `false`。任何实际冷归档移出都必须另获精确批次批准并独立验证可找回路径与恢复结果，禁止永久删除。完整人工流程见 [cold-archive.md](cold-archive.md)。

---

## 2. 安全边界速记

- 仅使用 Python 3.12 标准库，不联网、不读取环境变量或系统时钟。需要日期参数的入口（`release_apply.py`、`gap_check.py`、`guard_state.py`、`nomination.py`、`temp_cards.py`）均要求显式传入日期；`receipt_inspector.py` 与 `rehearsal.py` 不接受日期参数。
- `guard_state.py` 在首次文件访问前统一词法拦截 4 种 UNC 前缀与 Windows 盘根/盘相对路径，并逐段检查中间联接/符号链接。
- 详细参数与样例清单见 [g1/README.md](../g1/README.md)。
