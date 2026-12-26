# G1 生命周期模块适配说明（Python 3.12 标准库）


- 全部模块仅使用 Python 3.12 标准库，无第三方依赖，不联网、不安装、不启动服务、不发送消息、不使用模型。
- 除 `release_apply.py --apply` 在“完整证据 + 显式项目外备份目录 + 显式日期”下的隔离事务写入外，其余功能只读；任何模块都不移动、不删除、不归档文件。
- 所有输入显式：项目根目录、回执/请求/基线路径和日期均由参数给出，不读取环境变量、宿主名、本机时钟或自动查找 Vault。
- 所有样例均为独立虚构数据；真实审批编号、真实批次、真实历史文件与生产配置未导入。

## 1. 准备

在解压后的包根目录中运行。测试请使用尚不存在的子目录。

## 2. 模块与直接调用

以下命令均在本工作区根目录执行。日期一律显式给出，便于复核和复现；输出为 JSON。

### 2.1 只读提名 `nomination.py`

输入显式 JSON 事实文件，不写文件。样例 `examples/nomination-input.json`（虚构社区报名，3 个版本、2 个独立后续批次）：

```sh
python -B -X utf8 g1/nomination.py --input g1/examples/nomination-input.json --today 2027-02-01
```

预期：`V1.2` 为“保留”；`V1.1`（1 个后续批次，90 天）与 `V1.0`（2 个后续批次，60 天，含历史追溯引用）在期限届满后为“归档复核候选”；全部条目与顶层 `可移出` 均为 `false`。`--today` 为 `2027-01-29` 时 `V1.1` 仍为“保留”（未满 90 天，复核日 `2027-01-30`），`V1.0` 已于 `2026-11-30` 满 60 天为“归档复核候选”。

### 2.2 临时卡到期只读检查 `temp_cards.py`

显式项目根、显式项目相对 Markdown 回执（可重复，最多 12 份）与显式复核日：

```sh
python -B -X utf8 g1/temp_cards.py --project-root g1/examples/temp-card-project --receipt 回执.md --as-of 2026-12-01
```

预期：`due` 含虚构旧卡，`eligible_on` 为 `2026-12-01`，`action` 为 `review_only`，`can_move` 与 `notify_sent` 均为 `false`。`--as-of 2026-11-30` 不到 30 天无候选。回执中的“临时卡通知”仅用于去重/抑制判断，绝不会发送。

### 2.3 既有同步回执只读核查 `receipt_inspector.py`

```sh
python -B -X utf8 g1/receipt_inspector.py --project-root g1/examples/receipt-project --receipt receipt.json
```

预期：结果只含回执内明确目标；历史旧件受保护（`recorded_historical_keep`），现行入口链接目标受保护（`referenced_by_entry`），`CURRENT.md` 受保护（`current_entry`）；所有条目 `can_move=false`，不发现全库、不访问回执 `Source` 路径。

历史绝对 `Target` 只有在显式提供 `--recorded-root` 时才做映射；省略时固定返回 `recorded_target_not_mapped`，不按当前根猜测。`--path` 只接受规范的项目相对路径。

### 2.4 正式发布查漏 `gap_check.py` 与显式状态持久化 `guard_state.py`

显式知识库根、显式日期；首次基线可只读探测（不写文件）：

```sh
python -B -X utf8 g1/gap_check.py --root g1/examples/gap-check-vault --probe --today 2027-01-01
```

后续以显式基线核查：

```sh
python -B -X utf8 g1/gap_check.py --root g1/examples/gap-check-vault --baseline g1/examples/gap-baseline.json --today 2027-01-01
```

如需由工具将 `next_state` 安全持久化到**库外显式状态文件**并实现异常去重（`new_alert`），使用 `guard_state.py`（端到端串联流程见 [docs/g1-guide.md](../docs/g1-guide.md)）：

```sh
python -B -X utf8 g1/guard_state.py --root g1/examples/gap-check-vault --state-file <库外状态.json> --today 2027-01-01 --init
python -B -X utf8 g1/guard_state.py --root g1/examples/gap-check-vault --state-file <库外状态.json> --today 2027-01-01
```

`--init` 仅允许新建（已有文件拒绝覆盖）；普通检查遇到空基线或新登记项目不会自动建立信任，仅显式 `--enroll <项目名>` 可纳入该单个项目。损坏状态（含嵌套字段非法）或布局不符返回 `STOP`（退出 `2`）并保留原文件不变；发布前失败（`published: false`）保留原文件不变，超限返回 `STATE_TOO_LARGE`；已落盘但发布后回读未核实返回 `PUBLISHED_READBACK_UNVERIFIED`（`state_written: true`、`published: true`、`readback_verified: false`），须保留现场并人工核对，切勿自动重建。`new_alert` 仅表示出现新异常，不表示通知已送达。

预期：`gap_check.py` 示例为 `CHECKED`、无问题、无变更；`state_written` 为 `false`。缺回执、镜像冲突、锚点消失、文件族变化、项目移除/重新加入均保持旧基线失败封闭。

### 2.5 换版只读预检与安全启用路径 `release_apply.py`

默认只读预检（示例目录可直接运行，不会改动任何文件）：

```sh
python -B -X utf8 g1/release_apply.py --root g1/examples/release-project --request g1/examples/release-project/release-request.json --today 2027-01-01
```

预期：`status=CHECKED`、`G1_preview[*].可移出=false`，源文件逐字节不变。预检不等于正式生效。

安全启用路径（`--apply`）只在完整证据下可用：必须显式提供 `--backup-root`（位于项目根目录之外的既有目录），且请求中批准原文唯一、无否定措辞、批准记录已有，新旧文件同族同目录且内部版本头一致，所有将被读写的文件提供与内容一致的预期 SHA-256，`CURRENT.md`/`README.md` 的真实链接锚点覆盖每个文件族。假设**单写入端**，事务顺序为批准记录先写、`CURRENT.md` 最后写；备份/暂存均回读；任何一步失败时按逐文件条件回退（回退暂存刷盘后、替换前再次核对原字节），不覆盖第三方并发更新并明列人工恢复项，不承诺任意并发下的整批原子回退。**不要对示例目录直接执行 `--apply`**；如需演练，请把 `examples/release-project` 复制到包目录内隔离临时目录并准备项目外备份目录后运行，结束后清理该临时目录。示例演练只证明适配实现行为，不构成生产写入授权。

### 2.6 合成恢复/副本完整性预检 `rehearsal.py`

```sh
python -B -X utf8 g1/rehearsal.py --root g1/examples/rehearsal-project --target "版本/说明 V1.0.md" --copy g1/examples/rehearsal-copy.md --scope-confirmed
```

预期：`status=CANDIDATE`、`reason=synthetic_human_review_only`、`can_move=false`；只表示人工复核候选，不授权任何移动。副本必须位于项目根目录之外且与目标逐字节一致；回执被篡改、副本不一致、范围未确认、依赖未核实或路径越界均返回 `REVIEW`。

## 3. 显式输入与安全边界

- 根目录/文件路径均由调用参数给出；拒绝绝对路径、`..`、盘符、反斜杠、`:`、`?`、`#`、`%`、NUL、尾点/尾空格、重定向/别名与非普通文件。
- 日期必须为 `YYYY-MM-DD` 并由调用者提供；不读取系统时钟或时区设置。
- 不读取环境变量、不按脚本位置寻找 Vault、不扫描未登记目录、不联网、不安装依赖、不启动服务或后台任务、不发送通知。
- 任何路径下均不移动或删除文档；`release_apply.py --apply` 是唯一写入路径，且只修改显式项目内被批准记录/现行入口文件，写入前强制库外备份与指纹校验。

## 4. 虚构样例

`examples/` 内全部为独立虚构数据，与真实活动、人员、设备、路径无关：

- `nomination-input.json`：3 个版本、2 个独立后续批次的只读提名输入。
- `temp-card-project/`：旧/新临时任务卡与虚构接替回执。
- `receipt-project/`：现行入口、历史旧规则、虚构回执 JSON（相对 Target）。
- `gap-check-vault/` + `gap-baseline.json`：符合登记结构的虚构查漏库与首次候选基线。
- `release-project/` + `release-request.json`：虚构同族新旧规则与只读预检请求；仅用于预检或在复制副本中演练。
- `rehearsal-project/` + `rehearsal-copy.md`：虚构版本链、回执、回查与离库副本。

## 5. 测试

测试位于 `g1/tests/test_g1.py`，使用标准库 `unittest`，显式要求包目录内临时目录：

```sh
python -B -X utf8 g1/tests/test_g1.py --workdir g1-test-run
```

测试覆盖：30/60/90 天与同日批次边界、完整替代与引用角色、日期缺失/未来/非法、回执完整性指纹（SHA-256/字节数/重复字段）、冲突与撤回、失败保全（CURRENT 写入失败回滚、预检失败、锁冲突、备份位置）、路径逃逸与重定向、临时卡 30 天边界及通知状态、查漏基线保护与新增/移除/重加项目、合成恢复预检、虚构样例只读调用，以及模块静态检查（无网络/环境变量/子进程/自动发现）。测试自建 `case-*` 子目录并在每个用例后清理。

## 6. 项目布局与多次换版

在包根目录运行下列只读示例。预期 community 从 v0.1 核到 v0.2，状态 CHECKED，未写状态，不可移出。

    python -B -X utf8 g1/gap_check.py --layout community --root vault --baseline g1/examples/community-baseline.json --today 2026-03-15

默认 classic 使用 10-项目 与 Sentinel_ 编号。community（及其别名 legacy、legacy-public）使用 projects、D- 加 3–8 位数字及 DECISIONS.md；v2 使用 02-Projects-项目。`gap_check.py` 与 `guard_state.py` 均支持 `--layout {classic,community,legacy,legacy-public,v2}`，检测到新旧项目根并存时直接报 `DUAL_PROJECT_ROOTS` 阻断。换版请求 JSON 可设置 `"layout"`（如 `"community"` 或 `"v2"`），仅允许 CURRENT、README 与 DECISIONS 三个 Markdown 入口。同步回执检查器通过 --entry 选择入口，需另有同步回执，决策记录不能充当同步证据。示范库仅演示已批准的历史切换，不授权再次换版。

批准行使用「- 明确批准」或「- 用户明确批准」开头，批号在批准行中唯一，回执按时间先后追加。每次完整接替须在同一二级标题下先写明确批准行，包含精确批号及新旧相对路径，再写对应通用发布回执。逐级核对文件族、版本头、唯一前后关系、批号与日期。同日不同批可按递增版本接替。缺件、歧义、日期倒退或未来日期均保留旧可信状态。不同布局不共用基线。绝不以重新初始化消除报警。

所有盘符均为虚构占位。未提供真实同步、客户端扩展、自动归档或删除。测试仅验证本地样例。

### 批准记录自身换版

例如从 V1.0 查到 V1.3，先在现行批准记录中核完整链，再向 V1.1、V1.2 原件分别核对该版生效时的回执和同节批准原文。只有版本头、回执内容不同或批准原文不同均报警。起始版本不需要记载未来的批准。每条批准证明只允许一个批号，同一批可以覆盖多份文件。失败时保留可信基线，查漏不写文件、不授权移出。
