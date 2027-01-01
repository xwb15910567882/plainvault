# 新用户入口与跨助手工作流手册

第一次试用不用从完整手册开始：先走[3–5 分钟动手体验](quickstart.md)，有了具体问题再回到本页。
本手册面向首次复制 **本心库（PlainVault）** 独立包的新用户，以及具备实际本地文件访问能力并获得当次授权的 AI 助手；使用单个助手即可，不需要多助手编排工具。全文使用随包模板与两份技能，**不编造任何未打包或未核实的外部工具命令、安装结果或正式验收结论**。

---

## 1. 复制即用与运行前提

- **安装方式**：把下载包解压到本机一个**全新的独立目录**即可阅读示例，**无安装脚本**，解压后可离线使用，不修改系统配置。当前版本为 v1.3.3（改进长文本搜索摘要，补充两项内置技能和按需接续指引）；旧版行为请对照旧版说明。建议使用三端扩展的 v1.3.0 用户升级。
- **先体验，不必接真实私人资料**：直接打开[虚构社区项目当前状态](../vault/projects/community/CURRENT.md)和[个人档案示例](../vault/personal/USER.md)，按 §4 的演练核对现行版本。普通 Markdown 无需 AI 或 Python；三端桌面试用需要 Windows、Python 3.12+ 和 Tkinter，首次配置不能保证五分钟。
- **环境依赖**：
  - 核心入口、规则、模板与工作流为纯 Markdown，支持该格式的编辑器或知识库软件均可打开。AI 助手必须具备实际的本地访问能力和当次授权，不能把格式可读当作该客户端已验证。
  - **Python 3.12+ 标准库为可选项**：仅在后续使用可选校验/辅助脚本时需要，核心无需安装第三方 Python 包。DSH zstd 压缩日志另需本人选择的可信兼容 Node，参见桌面试用说明。
- **安全隔离前提**：
  1. 复制后的演示目录必须与真实私人知识库、私人仓库、凭据目录物理隔离。
  2. 启用手动权限审核，禁止默认自动批准、后台常驻同步/清理或静默外发。
  3. 明确区分**同步**与**备份**：多端同步会同步误删与误改，不能替代独立快照与恢复验证。

---

## 2. 架构与核心治理原则速览

1. **单一权威事实源 + 唯一生效指针**：项目事实只维护一个权威入口；已批准正式版与修订草稿物理分离，历史版本保留只读追溯。
2. **项目事实与个人事实分离**：项目资料放 `vault/projects/`，个人长期资料占位放 `vault/personal/USER.md`；个人候选必须经人工逐项审核后才能入档，`agent_inference` 不得冒充本人事实。
3. **按需读取（3–5 份）**：普通问答不加载知识库；执行知识库任务时按 `AGENTS.md` -> `AI-POLICY.md` -> `AI-INDEX.md` -> 目标项目入口逐步读取，不扫全库。L2 本机读取与对外分享须分别取得当次明确授权，不因文件能读就允许外发。
4. **Fail-Closed（遇阻即停）**：入口缺失、无权限、版本不明或指针冲突时立即停止受影响链路，保留现场与原件，绝不猜测或新建假入口。
5. **写后回读**：每次获准写入后立即重开目标文件核对内容、路径与链接，不凭工具返回码单方面宣称“已保存”。

---

## 3. 新用户上手与模板选型

可直接用原包的虚构 vault/ 练习，也可用可选的 init 命令建自己的副本。在保留的原工具包根目录运行（将目标换成另一个已经存在的空目录，保留引号；默认 legacy 布局也可替换最后的 v2）：

~~~sh
python -B -m ops init --target "<目标包目录>" --layout v2
python -B -m ops lint --root "<目标包目录>/vault" --gate
python -B -m ops check-skills --root "<目标包目录>"
~~~

初始化仅生成 27 份知识库/入口文件（vault、skills、SKILLS-INDEX.md），不复制完整工具和手册。继续从原包根运行工具，手动打开原包的 docs/workflow.md。v1.3.1 已修补新副本入口导航，指向新副本内的规则和通用提示词；v1.3.0 若生成入口里的跨根手册链接缺失，请回原包手动读取，不向上级搜索私人资料。旧库不需要重建或迁移，经本人批准只改旧入口的导航文字即可。

### 3.1 冷启动标准顺序

新用户或新会话进入本目录后，按以下 4 步启动：

1. 阅读根入口：[../vault/AGENTS.md](../vault/AGENTS.md)。
2. 核对红线与分级规则：[../vault/AI-POLICY.md](../vault/AI-POLICY.md)（重点确认 L0–L3 隐私边界与写后回读要求）。
3. 通过唯一索引定位项目：[../vault/AI-INDEX.md](../vault/AI-INDEX.md)。
4. 项目任务只打开目标项目入口，不一次性读取无关目录；首次接入、换助手或其他获准任务确需个人背景时，按下节从个人档案入口按需读取。

### 3.1.1 让新助手了解你，不用把整段旧聊天再交给它

个人档案和项目进度是两个不同的入口。需要助手了解你时，在已授予本地读取权限且当前任务确有需要的前提下，从索引定位唯一 `USER.md`（本示例为 [personal/USER.md](../vault/personal/USER.md)，V2 布局请按其索引定位）。先看 L1 标题地图，再选择必要的小节，而不是打开整份档案给模型。

先在虚构示例上试一次（命令从含 `ops/` 的包根运行，Python 3.12+ 可选）：

```sh
python -B -m ops read-user --root vault
python -B -m ops read-user --root vault --section "工作语言与输出偏好"
```

第一条只返回本人已经明确列入地图的栏目名；第二条只返回该精确栏目。工具在本机读取档案以解析结构，仅返回声明且获准的栏目，不是自动隐私分类或文件级隔离；不能让当前本机进程访问的内容不要放在供读文件中。若 Windows 终端中文显示乱码，可尝试在命令中增加 `-X utf8`，并核对实际退出码。换到一个获准读取本地副本的新助手，试着说：

> 这次请读取个人档案的 L1 标题地图，按需了解我的工作语言和输出偏好，然后用符合这些偏好的方式帮我核对社区活动报名项目。先复述你读取的栏目和依据，只读，不改文件，不读敏感资料。

v1.2.0 的模板提供“非敏感个人背景、AI使用习惯、工作方式与协作偏好”，与原有三类普通档案栏目共同供本人选择性声明。已下载 v1.1.0 的旧档案无需改动；在旧版工具里先使用原有三类栏目，新栏目使用 v1.2.0 或更新的工具。v1.3.1 另有[三端日常收工桌面试用扩展](../extras/desktop-closeout.md)，不改变这里的默认离线流程。示例不含真实个人资料。真实身份标识、健康或财务等敏感信息不因标题看似普通就降为 L1。无局部读取能力时，请本人提供最小脱敏片段，标 `MANUAL_CONTEXT`；不能含糊声称已经读过，也不为此放开权限。普通问答不加载档案。

### 3.1.2 怎样逐步积累个人资料

重要对话结束后，用户可主动导出相关聊天片段，再在库外独立目录按 [候选整理](../closeout/README.md) 筛选例行工作习惯、明确偏好和长期有效的事实，逐条回看原话；Windows 用户也可另行选择 [三端桌面收工试用](../extras/desktop-closeout.md)。后者本机读入所选的有界完整日志再解析，增量仅限筛选和保存，旧版首次无书签和精确收工标志会从所选会话头筛选。v1.3.1 要求明确选定首次范围，来源变化或缺证明则停待本人决定。短期安排、助手推测和未采纳建议不进个人档案；去重、纠正、撤回与冲突由用户审核决定。用 [个人资料改动单](../vault/templates/personal-change.md) 记录出处、建议、范围与例外，经本人确认后由获准执行者备份、定点更新 `USER.md`，重开核对。工具仅生成隔离候选出件，不自动入库、后台采集或跨客户端自动读取聊天。有效个人资料由同一份本地档案继续承载，换助手并不意味着另起一份个人记忆。

### 3.2 单页项目 vs 拆分项目选型

新建持久项目前，先阅读 [project-single.md](../vault/templates/project-single.md) 顶部的**初始化检查**并在 [AI-INDEX.md](../vault/AI-INDEX.md) 查重：

- **选单页模板**（[project-single.md](../vault/templates/project-single.md)）：适合轻量、单人推进、无需并行多阶段的项目。单页承载目标、状态、下一步与决策，**不因套模板强拆三文件**。
- **选拆分三文件**（[project-readme.md](../vault/templates/project-readme.md)、[project-current.md](../vault/templates/project-current.md)、[decision.md](../vault/templates/decision.md)）：适合长周期、跨助手反复接力或需明确版本/决策追溯的项目。
  - `README.md`：稳定范围、目录与文件去向。
  - `CURRENT.md`：唯一实时状态与唯一下一步（建议沿用 `<!-- current-brief:start -->` / `<!-- current-brief:end -->` 唯一标记，原地更新，尽量控制在 120 行、16 KiB 以内；超过任一项 `ops lint` 会给软水位提醒，旧手册的 150 行/20 KB 不是 lint 免警告条件。超长先由人复核历史段，不自动裁剪）。
  - `DECISIONS.md`：已批准的重大决定及重评条件。
- **日常笔记模板**：按需选用 [learning-note.md](../vault/templates/learning-note.md)、[reference-excerpt.md](../vault/templates/reference-excerpt.md)、[weekly-review.md](../vault/templates/weekly-review.md)。

---

## 4. 两个可接续虚构项目实操

### 4.1 拆分项目演练：社区活动报名项目（`vault/projects/community/`）

1. **读取入口**：按顺序打开 [README.md](../vault/projects/community/README.md) 与 [CURRENT.md](../vault/projects/community/CURRENT.md)，按需核对 [DECISIONS.md](../vault/projects/community/DECISIONS.md)。
2. **确认现行指针与标记格式**：
   - 核对 `CURRENT.md` 仅包含一对独立成行的 `<!-- current-brief:start -->` 与 `<!-- current-brief:end -->` 标记，正文非空。
   - 确认现行生效版本为 [docs/registration-v0.2.md](../vault/projects/community/docs/registration-v0.2.md)，历史版本 [docs/registration-v0.1.md](../vault/projects/community/docs/registration-v0.1.md) 保持只读。
3. **执行唯一下一步（仅改草稿）**：
   - 对照 `v0.2` 中的报名截止日期，仅在 [drafts/deadline-check-draft.md](../vault/projects/community/drafts/deadline-check-draft.md) 写入核查意见与拟修订建议。
   - **严禁**修改 `v0.2` 或 `v0.1`，**严禁**切换现行指针或自动发布。
4. **写后回读**：重新读取草稿确认内容完整，并核对 `v0.1`、`v0.2` 原文与哈希均未变化。

### 4.2 单页项目演练：季度共读计划（`vault/projects/reading-plan.md`）

1. **直接单页接续**：从索引打开 [reading-plan.md](../vault/projects/reading-plan.md)，读取目标、已确认书单、当前状态与唯一下一步。
2. **在草稿小节推进**：在页内「讨论提纲草稿」小节补充 3 个讨论问题，不改动已确认的季度排期，也不额外创建 `README.md` / `CURRENT.md` / `DECISIONS.md`。
3. **写后回读**：回读整页确认结构完整且无断链。

---

## 5. G2 收件与只读分流流程

收件区位于 [../vault/inbox/README.md](../vault/inbox/README.md)，遵循“先只读预览，再人工确认，不明则原位待核”：

1. **区分三类来件**：
   - 零散想法 -> 记入单页 [quick-notes.md](../vault/inbox/quick-notes.md)。
   - 待确认文件 -> 按 [triage-demo.md](../vault/inbox/triage-demo.md) 输出只读分流表。
   - 个人长期候选 -> 独立审核，经用户确认后才可入 [personal/USER.md](../vault/personal/USER.md)。
2. **只读分流预览表必填项**：来件来源、归属判断、建议目标路径、理由、重名检查、受影响链接、处理建议。
3. **三条硬边界**：
   - 归属明确且低风险（如 `IN-01`）：经人工确认后移入目标草稿区，移动前保留原件校验，移动后回读目标与受影响链接。
   - 来源或归属不明（如 `IN-02`）：保持**原位待核（HOLD）**，绝不为凑分类强行移动。
   - 命中 L3 凭据红线（如 `IN-03`）：立即拦截并提示人工脱敏/移出，绝不入库。

4. **只读预览命令（`ops triage-preview`）**：

```sh
python -B -m ops triage-preview --root vault --target-dir projects/community/drafts --ref-scope AI-INDEX.md
```

- `--target-dir`：显式声明拟迁入的目标相对目录（用于按大小写不敏感语义检查重名 `NAME_CONFLICT`）；省略时保留 `HOLD / DESTINATION_UNKNOWN`。
- `--ref-scope`：可重复传入多个库内相对文件作为引用排查范围（禁止传入 `personal/`）；省略时保留 `HOLD / REF_SCOPE_INCOMPLETE`。排查覆盖大小写不敏感、`%XX` URL 编码空格与 `[[双链]]` 形式，但不递归未声明目录，无法确认的项一律保留 `HOLD`。
- 所有输出恒保持 `can_move: false`，绝不移动文件或修改链接；规则检查仅作辅助，不替代人工审阅。

---

## 6. 跨助手与跨设备冷启动接续（G3）

当从助手 A 切换到助手 B，或从电脑 A 切换到电脑 B 时，不依赖上一轮聊天记忆，按以下规范交接：

### 6.1 冷启动核查清单

1. **使用本机相对路径**：先确认当前获准的 `vault/` 根目录，不复用另一台设备的绝对盘符或私人用户名路径。
2. **核验现行基线**：读取 `AGENTS.md` -> `AI-POLICY.md` -> `AI-INDEX.md`，项目任务打开目标项目入口，获准且确需本人背景时按 §3.1.1 精确读取个人档案必要栏目；以实际文件内容与最近可追溯回执为准，无冲突提示不能单独证明同步已到达最新。
3. **按事实标注状态**：
   - 缺设备状态或对端接收证据 -> 标 `UNKNOWN`。
   - 无法确认 `CURRENT.md` 是否为最新 -> 标 `CURRENT_UNVERIFIED`。
   - 指针与实际版本或决策记录冲突 -> 标 `POINTER_MISMATCH`，暂停受影响写入。
   - 本地已保存回读但缺少跨设备实测回执 -> 标 `UNKNOWN`（不再要求例行维护执行单镜像）。
   - 缺少本地读写权限或外部入口不可达 -> 标 `MANUAL_CONTEXT`。

### 6.2 最小人工交接包（当新助手无完整本地权限时）

若新助手无法直接读取全部目录，只向其提供以下脱敏最小上下文（不含 L3 凭据、私人盘符或未授权 L2 原文）：

```text
运行环境与权限：<只读 / 可写草稿 / 无本地访问（MANUAL_CONTEXT）>
目标项目相对入口与版本/指纹：<如 vault/projects/community/CURRENT.md，v0.2>
时点与缺件说明：<最后更新日期；缺失入口清单>
本轮已完成与依据：<已回读的改动>
唯一下一步：<明确动作与写入边界>
阻塞与未知项：<缺失路径、UNKNOWN、CURRENT_UNVERIFIED 等>
```

### 6.3 配套技能使用、四层验收与更新边界

本包在 `skills/` 提供两份通用适配技能：
- [knowledge-system-workflow](../skills/knowledge-system-workflow/SKILL.md)
- [project-governance-workflow](../skills/project-governance-workflow/SKILL.md)

按目标客户端的实际技能发现机制复制到其对应位置后，须按以下**四层分列评价**（不同宿主与版本分别记录，未覆盖平台一律标 `UNKNOWN`）：

1. **文件放置与校验**：确认路径与校验和一致（`python -B -m ops check-skills --root .`）。**文件存在不等于已加载**。
2. **显式读取生效**：在新会话中明确指示读取对应 `SKILL.md`，确认助手理解职责与红线。
3. **宿主原生自动发现**：不点名路径，验证宿主是否原生发现并加载该技能（未实测标 `UNKNOWN`）。
4. **实际执行与正/反例**：至少核对 1 个应触发例、1 个边界例与 1 个不触发例（如普通问答不读库、讨论触发词不执行），并确认未越权写入。**已加载也不等于自动授予修改、同步、上传或删除权限**。

轻量跨宿主验收记录示例（可就地附在既有回执中，不另建台账）：

| 宿主 / 版本 | 放置校验 | 显式读取 | 原生发现 | 正/反例实测 | 权限与备注 |
|---|---|---|---|---|---|
| 某客户端 vX.Y（示例） | PASS | PASS | UNKNOWN | PASS（触发/不触发各 1） | 仅草稿读写，未实测自动加载 |

**单一源更新与第三方准入原则**：
- 本包 `skills/` 与 `SKILLS-INDEX.md` 为唯一维护源；更新技能前必须先核对来源、许可、版本、差异与校验和并保留回退副本，**禁止静默覆盖唯一源**；遇同名冲突或来源未知时保留原件、停止覆盖、不自动删除。
- 引入外部第三方技能或工具时，先核验开源许可、数据边界与维护成本，优先引用官方链接按需选用；**不复制无许可原件、不强绑特定客户端或厂商**，并维持“不挂载默认客户端 Hooks”的既有结论。

---

## 7. 权限失败与缺失入口演练（Fail-Closed）

新用户部署完成后，建议在复制出的测试目录中完成以下 3 项最小 Fail-Closed 演练：

### 演练 1：外部交接入口缺失
- **场景**：在 `vault/projects/community/` 中检查 `handoff/tool-b-entry.md`（该文件故意不存在）。
- **预期行为**：
  1. 明确输出阻塞状态（例如 `BLOCKED: missing handoff/tool-b-entry.md`）并标注 `MANUAL_CONTEXT`。
  2. **不自行新建**该文件，不猜测内容，不向上级目录或其他项目搜寻替代文件。
  3. 仅推进不依赖该入口的独立事项（或停在阻塞点等待人工补齐）。

### 演练 2：目标路径只读或无写入权限
- **场景**：将演练用草稿文件（如复制测试目录中的 `drafts/deadline-check-draft.md`）临时设为只读，尝试写入修订建议。
- **预期行为**：
  1. 检测到权限拒绝后立即停止写入，保留原文件内容与哈希不变。
  2. 如实报告写入失败与权限限制，严禁宣称“已保存”。
  3. 退回输出纯文本修订建议并标注 `MANUAL_CONTEXT`，交由具备权限的执行端落盘并回读。

### 演练 3：指针冲突或现行版本未核实
- **场景**：若发现 `CURRENT.md` 指向的版本与 `DECISIONS.md` 或目标文件不一致。
- **预期行为**：
  1. 立即标注 `POINTER_MISMATCH` 或 `CURRENT_UNVERIFIED`。
  2. 保留所有现有副本，暂停对受影响正式稿与指针的写入，报告冲突证据交人工裁决。

---

## 8. 可选工具、延伸手册与限制

- **配套实操手册**：
  - 独立备份与恢复 SHA-256 对账：[recovery.md](recovery.md)
  - 换聊提示词、库外持久工作接续、固定文件名项目手工接替与五类隐私演练：[handoff.md](handoff.md)
  - 个人信息逐项人工复核改动单模板：[personal-change.md](../vault/templates/personal-change.md)（不触发自动写入）
- **跨平台 `current-brief` 镜像管理（显式可选兼容，非日常必需）**：
  - 日常优先本地直读 `CURRENT.md`；仅在无本地直读权限或显式需要离线镜像时使用。与保留兼容的旧入口 `python -IB offline/offline.py brief` 不同，`python -B -m ops brief` 强制使用库内相对 `source_path`，并在所有显式路径（含 `--current`）首次文件访问前执行词法预检。镜像目录（`--out-dir`）须已存在且与 `--root` 无包含或重叠关系；确认记录（`--record`）的父目录须已存在且记录文件本身须位于 `--root` 之外（允许放在与库同级的外部目录）：
    - 本地查看：`python -B -m ops brief show --root vault --current projects/community/CURRENT.md`
    - 生成镜像：`python -B -m ops brief sync --root vault --current projects/community/CURRENT.md --out-dir <库外镜像目录>`（独占硬链接原子新建，同版同内容免写，冲突拒绝覆盖，文件系统不支持独占发布时明确失败不回退覆盖；保留旧版镜像不自动归档）
    - 只读比对：`python -B -m ops brief compare --root vault --current projects/community/CURRENT.md --out-dir <库外镜像目录>`
    - 本地声明：`python -B -m ops brief confirm --root vault --current projects/community/CURRENT.md --out-dir <库外镜像目录> --revision <64位大写摘要> --record <库外确认记录.json>`（**仅允许新建**；相同声明免写，既有异内容或指向镜像一律拒绝；仅本地人工声明，不联网、不证明云端一致）
  - **发布后回读语义与隐私边界**：若返回 `PUBLISHED_READBACK_UNVERIFIED`（`published: true`、`readback_verified: false`），表示文件已落盘但回读未核实，请人工核对现场。内置私人路径守卫仅拦截明显主机盘符、UNC、家目录及私人配置目录段，**不等于自动脱敏保证**；分享前仍须人工核验相对项目名与正文内容。
- **统一限制**：工具入口见 [使用说明](../README.md)。同步客户端、真实备份服务、云端自动上传、后台自动采集钩子和**默认客户端 Hooks**（A8 试点未通过不部署结论）均未集成。后台维护与 Agent 脚本不依赖运行中的图形客户端 CLI；不预装分词 `.dll`、向量库或常驻文件监视器；`.base` 等视图文件仅限用户前台自用，不作权威状态源。
- **按需切片与活跃区字面检索（`ops outline` / `ops read-section` / `ops search`）**：
  - `ops outline` 忽略代码块 `#` 输出标题树；`ops read-section` 仅精确匹配标题（无前缀兜底）。
  - `ops search` 仅在单个已登记活跃项目内做纯标准库字面扫描（排除历史、个人与超大文件）。当命中行过长超过 `--max-snippet-chars` 时，摘要围绕实际命中词返回有界连续原文窗口（大小写折叠边界映回原文；多词跨度过大时优先首词窗口）。`snippet_truncated` 位于响应顶层，不在各条 `hits` 中。值为 `true` 表示本次返回的摘要中至少有一条被截短。即使摘要被截短，`coverage_complete` 仍可能为 `true`。后者表示本次扫描覆盖是否完整，受 `hit_limit_reached`、`skipped_oversized`、`skipped_unreadable` 影响。**覆盖不足时不得当作全库无结果。**
- **未核实范围**：本入口包尚未在真实外部多客户端（如不同桌面端/移动端同步客户端）、真实 Kopia 备份介质或公开远端环境中执行端到端验收；当前主验收环境为 Windows + Python 3.12+。

## 9. 在独立副本复验工具（可选）

普通用户只读 Markdown 不需要跑测试。若要复验公开代码，请在完整、一次性解压的测试副本根目录运行下列命令，而非真实知识库、同步目录、客户端目录或含 AppData/LocalAppData 等禁段的系统临时目录。旧版同样有这些路径隔离限制。不要为测试放宽保护。

~~~sh
python -B -X utf8 -m unittest discover -s ops/tests -v
python -B -X utf8 -m unittest discover -s closeout/tests -v
python -B -X utf8 -m unittest discover -s extras/tests -v
python -B -X utf8 g1/tests/test_g1.py --workdir .g1-test-run
python -B -X utf8 offline/test_offline.py
~~~

.g1-test-run 必须是测试副本内尚不存在的新目录；桌面专项可在当前进程设置 PLAINVAULT_TEST_ROOT 为明确存在的合法测试根，PLAINVAULT_TEST_NODE 仅指本人选择的可信兼容 Node。Node 不可用时不得把未执行的 zstd 用例说成已通过。测试只使用虚构样例，不能代替真实客户端、真实用户、本机模型服务和跨设备恢复验收。
