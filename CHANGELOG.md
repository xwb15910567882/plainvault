# 更新日志（CHANGELOG）

本文件记录**本心库（PlainVault）**的重要版本变化、兼容性与实际验收范围。格式参考 Keep a Changelog，版本号遵循语义化版本约定：兼容扩展使用新的版本号，不复用已经发布的标签；破坏性变更另行评估主要版本。

---

## [v1.3.2] - 2026-12-26

本次为新手体验和国际用户入口改进（不修改 v1.3.1 核心代码、正式示例资料和规则）。

- 新增中文与英文快速试用、两种语言的离线交互演示、英文项目简介与贡献指南，以虚构项目解释跨助手接续、个人偏好共享、版本核对和审批边界。
- 补齐跨助手接续、个人档案按需共享、离线候选整理三份可复现演练，并新增双语反馈模板，普通使用者也可直接报告卡点。不收集真实隐私资料。
- [实操演示视频](https://github.com/xwb15910567882/plainvault/releases/download/v1.3.2/PlainVault-demo-bilingual.mp4)采用实际浏览器点击、真实公开示例原件核对和实际 CLI 输出的动态回放（英文旁白及中英双语字幕），不是实际三端客户端录像。
- 不需要 AI、Python 或 Obsidian 即可阅读第一套虚构试用示例；可选工具另有依赖。实际国内外真人首次试用、真实客户端版本、完整软件本地化仍待验证，原版本可继续使用。

**English summary:** Bilingual onboarding, an English project overview, an interactive walkthrough, a subtitled practical demo and bilingual feedback templates. Core tools and sample records remain unchanged from v1.3.1. This is not full software localization or real-client compatibility validation.

---

## [v1.3.1] - 2026-12-26

本轮针对已公开 v1.3.0 的上手路径、文案和代码审查发现的问题做兼容修补。以下为正式修复范围，以代码、合成回归和独立复核结果为准；建议旧版用户升级至 v1.3.1，旧标签与下载包仍保留。

- 三端首次筛选要求由用户明确选择起点（从所选会话头开始，或准确的较早收工记录），不把缺标记当作默许从头。书签证明缺失、旧消息或来源改变时停止受影响会话；首次及回补确认绑定所选消息快照 SHA，避免确认后同大小/时间戳内容改写混入。单次明确回补不自动取消旧人工决定或重复出件。新增只读来源观察（最多 200 条最新定位），审核原话时附最多 20 条来源定位及待复核提示，不读取其他原话或更改旧决定。
- 待补来源等审核恢复、既有工作数据库兼容及数据库内候选原话/出处与审批绑定加强；旧审批缺核验时人工重审，已出件不自动复活。两份隔离出件须实际回读后才标记完成；出件不会自动重读原会话。
- 统一隐私规则和来源身份前置门、模型筛选前复核、可信本机 Node 和模型服务提示；本机读取与外发分别授权。更长的不透明 DSH 标识虽可发现，但计划/筛选前停止，不显示原话、不写候选。旧桌面未获严格原生核验的 Codex line: 记录只可明确忽略或待补来源，拒绝批准/出件；保留旧数据库和离线核心，另核原件后才可安全迁移。选中且通过前置门的有界日志完整在本机解析，书签仅控制增量筛选，不等于文件级局部读取，隐私规则不保证识别全部敏感资料。
- 修正 init 两种布局产生的入口导航、公开新手路线、CURRENT 的只读提醒阈值说明、Windows AppData/默认临时目录测试限制以及既有发布说明。旧库无需强制重新 init；完整手册与工具仍在原下载包。
- 保留原默认离线核心、Markdown 文件与旧下载包的可用方式。Windows 隔离虚构资料统一回归 313 项全部通过（extras 90、ops 125、G1 50、独立 offline 3、closeout 45）；lint 0 FAIL/WARN/UNKNOWN，2/2 技能文件核验通过，客户端实际加载未知。未使用真实私人会话、未做真实用户日常试用，实际客户端版本、真实本机模型、物理跨设备同步与独立备份介质恢复仍需分别验收。

---

## [v1.3.0] - 2026-12-26

- 可选桌面扩展：不默认探测任何客户端目录，按本人选定的已知结构会话根只列元数据，确认选中后读取真实用户原话；兼容 Codex、Antigravity、DSH 已知格式。DSH zstd 需显式本机 Node。
- 延续现有书签与去重，首次可从最近一次准确收工处开始；新增可选原子记录排除指纹/定位/原因、核验原话抽查、安全漏筛恢复、核对后批量审核及仅新批准条目的隔离出件。
- 默认离线工具和现行布局兼容；不后台读取或自动写档、不复制私人配置，不放宽原核心允许路径。Windows 虚构样例和窗口组件测试与真实客户端日常交互验收区分；243 项自动化测试通过（225 基线与18 新专项），只读门禁及技能校验通过；个别既有 Windows 子进程字符解码提示不影响断言结果。作为可选试用扩展发布；旧标签、下载包、默认离线核心不变。

---

## [v1.2.0] - 2026-12-26

- **公开介绍（文档完善）**：首页从“项目交接”拓展为由用户掌控的本地个人 AI 知识库，说明长期个人资料、半自动候选整理、跨助手与跨设备接续、按需检索、版本历史和独立恢复六项用途，并保留原有虚构项目故事与使用入口。
- **个人档案入口（兼容扩展）**：在原有“工作语言与输出偏好”“常用工作节奏”“长期关注主题”三项之外，新增“非敏感个人背景”“AI使用习惯”“工作方式与协作偏好”。仍只允许固定白名单与文件内明确登记的 L1 标题双重精确匹配；旧三项原样有效，旧档案不自动扩展。新装模板可提供六项占位，不要求真实身份或敏感资料。加强标题地图结构核验，拒绝重复、缺失、隐藏伪声明或嵌套敏感祖先等含糊情况；不承诺自动判断正文中的真实敏感信息。
- **新接力口径（规则与指南）**：首次接入、更换助手时若本人明确要求了解背景，或其他已授权任务确需背景，才按需查看标题地图，再选一至两个必要栏目；普通问答不自动加载，无读取权限时退回最小脱敏人工上下文。半自动候选整理仍以经本人主动导出的资料为输入、人工逐项复核后隔离出件，不自动收集聊天或写回档案。
- **发布边界**：Windows 隔离环境五套自动化回归测试共 225 项通过，并通过 lint、技能校验和独立审核。已发布 v1.1.0 标签及下载包保留不变，仍只有原三项 L1 栏目。没有新增后台服务、常驻模型、自动入库、自动归档、同步、备份或系统定时任务；没有新的跨设备或平台实机验收承诺。

---

## [v1.1.0] - 2026-12-26

本轮在不破坏 `v1.0.0` 默认行为与历史数据兼容性的前提下，新增可选 V2 双语净空布局、受监督迁移、共享安全 I/O 底座、统一日常只读门禁 `ops lint`、受控读取/检索、库内单件暖归档与只读冷归档盘点、Windows 进程锁预检以及 V2 升级与双端接续手册。

### 新增（Added）
- **V2 双语净空布局与统一布局解析（`ops/layout.py`）**：
  - `ops init --target <空目录> --layout v2`（显式选择 `01-Profile-个人档案`、`02-Projects-项目`、`03-Inbox-收件箱`、`04-Archive-归档`、`05-System-系统`；默认 `--layout legacy` 保持兼容不变）。
  - 统一解析 `legacy` / `legacy-public`、`classic`、`v2`，识别冻结项目、单页项目、自动发现登记项目，遇到新旧双根并存直接报错阻断。
- **共享安全底座与受控覆写（`ops/__init__.py`、`ops/safe_io.py`、`ops safe-write`）**：
  - 逐段拒绝 UNC/混合网络路径、盘相对、设备路径、符号链接/Windows 联接点/重解析点、外来硬链接（`st_nlink > 1`）与非普通文件；`os.walk(..., followlinks=False)` 遍历后二次归属校验。
  - `ops safe-write` 默认预检；`--apply` 需显式 `--expected-sha256`、`--expected-source-sha256` 与库外 `--backup-dir`，执行独占备份、同目录暂存刷盘、提交前重核原摘要、原子替换、回读与条件回退。
- **统一日常只读门禁（`ops/lint.py`、`ops lint`）**：
  - 单入口整合根/项目结构与登记检查、现行入口链接与裸 `[[wikilink]]` 歧义（`AMBIGUOUS_WIKILINK`）、多跳版本接替链纯校验、已知历史断链基线（含 `STALE_BASELINE_ENTRY` 死基线提示）、收件箱候选 JSON `status` 状态感知与散件检查（`STALE_CANDIDATE` / `INVALID_CANDIDATE_JSON` / `INBOX_ROOT_STRAY_FILE`）、规则文件截断水位线（`>20,000 B WARN`、`>23,500 B FAIL`）、`CURRENT.md` 软水位提醒（`>16 KiB` / `>120 行`）、临时卡回执 30 日只读检查与同步冲突扫描。
  - 禁止全库散列；退出码严格区分 `PASS=0`、`WARN/UNKNOWN=1`、`FAIL/参数错=2`；支持 `--gate`、`--quiet`、`--baseline`、`--json-out`（库外原子写入与 `report_sha256` 回读校验）与 `--run-id`。
- **受控档案读取、标题切片与活跃区字面检索（`ops/profile.py`、`ops/reader.py`）**：
  - `ops read-user` 默认只读 L1 标题地图；指定 `--section` 须精确匹配固定白名单与文件地图双重校验，严禁模糊匹配与 L2 输出；V2 缺 `USER.md` 直接 `FAIL`（禁回退旧根，仅显式 `--legacy-only` 兼容纯旧布局）。
  - `ops outline`（忽略围栏代码块 `#`）、`ops read-section`（精确标题匹配，无前缀兜底）与 `ops search`（活跃项目区纯标准库字面扫描，天然命中中文双字词，排除历史/个人/超限文件，默认上限 5 MB / 64 KiB / 50 命中 / 240 字）。
- **受监督归档与只读锁预检（`ops/archive.py`、`ops/locks.py`）**：
  - `ops archive-old` 支持单件库内暖归档（默认预览，`--apply` 需库外备份与 SHA-256），内置覆盖全部已登记活跃项目核心入口的跨项目有界 BFS 依赖保护（≤4 跳、1024 节点上限，支持 URL 编码、锚点、别名、嵌入与无后缀 `[[wikilink]]`）。
  - `ops archive-plan` 生成库外只读冷归档盘点 JSON（恒 `can_move: false`，证据不足标 `UNKNOWN`，不开发批量冷归档 `apply`）。
  - `ops check-locks --json` 在 Windows 下只读计数 `Obsidian.exe`、`syncthing.exe`、`codex.exe`（非 Windows 或失败报 `UNKNOWN`，恒 `directory_lock_verified: false`，绝不终止进程）。
- **受监督迁移工具（`ops/refactor.py`、`ops refactor-tree`）**：
  - 支持 `--dry-run`（默认）、`--apply`、`--verify`、`--rollback` 四互斥模式，将明确识别的纯旧布局分两批（Batch 1 搬移与定向改写、Batch 2 `--retire-empty-legacy-roots` 清退严格空旧根）受监督迁移至 V2；绑定 `plan_sha256`、库外工作目录/备份目录与持久化 journal；`--verify` 联动 `ops lint` 核验，`--rollback` 逐项按 `ROLLBACK_MOVE_INTENT` 逆序条件回退不覆盖第三方修改。
- **G1 布局同步适配**：
  - `g1/gap_check.py` 与 `g1/guard_state.py` 支持 `--layout {classic,community,legacy,legacy-public,v2}`，拒绝双根并存（`DUAL_PROJECT_ROOTS`）与跨布局状态复用。
- **规则、技能与文档**：
  - 新增 [docs/upgrade-v2.md](docs/upgrade-v2.md)（新装 V2、受监督迁移、设备 A `H1–H6`、设备 B `C1–C3` 只接收不重迁、第三棒 / R4 冷接手与独立恢复验收）与本 `CHANGELOG.md`。
  - 更新 `docs/sync-and-schedule.md`（`.stignore` 易变缓存加固，覆盖 `.obsidian/workspace*.json` 并保留 `.obsidian/app.json` 与 `.obsidian/templates.json`、`ops check-locks` 预检、直接调度与 C03/R3 证据包装分离、多平台边界说明）、`docs/cold-archive.md`、`docs/recovery.md`、`docs/g1-guide.md`、`g1/README.md` 与 `README.md`。
  - 规则与技能对齐（本地直读优先、三层四要素经验模板、唯一 `CURRENT.md` 五要素、不可信数据防线与双技能触发去重）。

### 兼容性承诺（Compatibility）
- **零破坏性变更**：默认 `ops init`（`legacy`）、`ops doctor`（`WARN` 退出码 `0`）、`ops brief` 四命令、`offline/offline.py`、`g1/` 独立入口、`closeout/` 隔离整理、`extras/` P2 扩展均完整保留既有接口与数据契约。
- **不强制迁移**：既有英文或经典布局可继续原样使用；新用户推荐显式使用 `--layout v2`。

### 明确非目标与未实机验证边界
- **明确不包含**：默认客户端 Hooks（按试点未通过结论不部署）、后台聊天自动抓取、自动入库、批量冷归档 `apply`、永久删除、内置同步/备份引擎、自动注册系统定时任务、分词 `.dll` / 向量库 / 常驻文件监视器、对 GUI 客户端后台 CLI 的依赖。
- **尚未实机验收（已发布版本的实机证据边界）**：macOS / Linux / Android 实机环境、真实 Syncthing 守护进程与跨物理设备接收、真实 Kopia/restic/7-Zip 加密备份介质与异机恢复、外部桌面客户端自动加载规则/技能、真实本机 LLM 推理服务、Tkinter 窗口人工点击交互。

---

## [v1.0.0] - 2026-12-24

- **首个公开稳定基线**（`main` / `v1.0.0`，`8406cacfcbf2e9e609cd83d3648eb8f2ea362131`，120 份文件，MIT 许可证）。
- 包含：纯虚构最小知识库骨架（`vault/`）、通用协同与治理技能（`skills/`、`SKILLS-INDEX.md`）、`ops/`（体检、恢复字节对账、镜像、G2 预览、冲突巡检、技能校验、初始化）、`offline/`、`g1/`、`closeout/` 零网络候选整理核心、`extras/` P2 可选扩展与操作手册。
