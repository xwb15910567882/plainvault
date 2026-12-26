# 本心库（PlainVault）

> 个人 AI 知识库与工作连续性开源入口包 · 一套本地优先、可跨助手与跨设备接续、低维护、可审计的个人知识与工作连续性入口包。

本目录为**独立可复制包**，无需安装脚本，也不依赖特定模型或在线聊天历史。

> 在全新的本地副本中试用。示例均为虚构内容。

## 1. 环境要求与安装方式

- **核心运行要求**：任意支持本地 Markdown 读写的文本编辑器、知识库软件（如 Obsidian）或 AI 编程/文档助手。无需安装脚本，无需联网，无需第三方依赖。
- **Python >= 3.12 标准库（可选）**：仅在后续配合其他可选验证或工具脚本时按需使用；本入口包本身的阅读、接续与模板使用不依赖 Python。
- **安装方式（复制即用）**：
  1. 将整个包完整复制到本机一个**全新的独立目录**（例如 `D:\kb-demo` 或 `~/kb-demo`）。
  2. 确保该目录与任何私人知识库、私人仓库、系统配置或凭据目录物理隔离。
  3. 仅在获准的当前目录内读写，不要在首次体验时指向真实个人资料。

## 2. 目录结构

```text
./
├── ops/                                       # 统一运维门禁 lint、布局解析、安全读写、受控读取/检索、暖归档/冷盘点、锁预检、受监督迁移与初始化（Python 3.12 标准库）
├── offline/
├── g1/                                        # 生命周期提名、查漏、状态持久化包装 guard_state.py 与受控换版
├── closeout/                                  # 零网络候选整理核心（显式导出解析、筛选、人工复核、隔离导出）
├── extras/                                    # P2 可选独立扩展（回环 LLM 适配器、Tkinter 复核 UI、Syncthing 只读状态）
├── SKILLS-INDEX.md                            # 技能元数据、MIT 许可与 SHA-256 校验索引
├── CHANGELOG.md                               # 版本更新日志、兼容性承诺与未实机验证边界
├── README.md                                  # 本文件：包说明与快速开始
├── docs/
│   ├── upgrade-v2.md                          # V2 新装、受监督迁移、设备 A/B 接续与独立恢复指南
│   ├── workflow.md                            # 新用户、G2 分流、跨助手冷启动与权限失败演练手册
│   ├── recovery.md                            # 独立备份、快照报告核查与恢复 SHA-256 对账手册
│   ├── handoff.md                             # 换聊模板、库外持久工作接续与五类隐私演练手册
│   ├── sync-and-schedule.md                   # 多端同步隔离、.stignore 加固、锁预检、冲突巡检与每日 lint 手动参考
│   ├── g1-guide.md                            # G1 端到端串联使用指南
│   └── cold-archive.md                        # 单件暖归档、只读冷归档盘点与人工执行指南
├── skills/
│   ├── knowledge-system-workflow/SKILL.md     # 知识库协同与轻量接力技能（通用适配版）
│   └── project-governance-workflow/SKILL.md   # 既有项目治理优化技能（通用适配版）
└── vault/                                     # 最小可运行知识库骨架（纯虚构示例）
    ├── AGENTS.md                              # 根入口（所有助手冷启动首读）
    ├── CLAUDE.md                              # CLAUDE 薄入口（跳转至同目录三入口）
    ├── COPY_TO_YOUR_AGENT.md                  # 通用客户端可复制提示词入口
    ├── AI-POLICY.md                           # 通用治理、隐私分级与读写边界规则
    ├── AI-INDEX.md                            # 唯一权威导航索引
    ├── inbox/                                 # G2 收件与只读分流示例区
    ├── personal/                              # 个人事实隔离区占位（无真实个人资料）
    ├── projects/
    │   ├── community/                         # 虚构拆分项目：社区活动报名项目
    │   └── reading-plan.md                    # 虚构单页项目：季度共读计划
    └── templates/                             # 单页/拆分项目、日常笔记与个人信息逐项改动单模板
```

## 3. 三步快速开始

1. **打开根入口**：从 [vault/AGENTS.md](vault/AGENTS.md) 进入，按指引依次阅读 [vault/AI-POLICY.md](vault/AI-POLICY.md) 与 [vault/AI-INDEX.md](vault/AI-INDEX.md)。
2. **体验两个虚构项目**：
   - **拆分项目**：阅读 [社区活动报名项目](vault/projects/community/README.md) 与其唯一实时状态 [CURRENT.md](vault/projects/community/CURRENT.md)（已沿用 `<!-- current-brief:start -->` / `<!-- current-brief:end -->` 唯一标记格式，明确核查截止日期仅改草稿）。
   - **单页项目**：阅读 [季度共读计划](vault/projects/reading-plan.md)，体验轻量项目无需强拆三文件的接续方式。
3. **按手册完成演练**：参考 [工作流手册](docs/workflow.md)、[恢复与对账手册](docs/recovery.md) 与 [交接与隐私演练手册](docs/handoff.md) 完成冷启动、G2 收件分流预览、跨助手交接、五类隐私边界推演与权限失败（Fail-Closed）演练。

## 4. 关键边界与已知限制

- **按需读取**：普通问答不加载知识库；任务启动首轮仅按需读取 3–5 份必要文件，不扫描全库。
- **可选工具** 从**包含 `ops/` 的工具包根目录**使用 Python >= 3.12（仅标准库，零第三方依赖；以下 `<...>` 为占位符，含空格路径须加双引号）：
  - **初始化与 V2 布局升级（推荐新用户使用 `--layout v2`）**：
    - `python -B -m ops init --target "<目标包目录>" --layout v2`（初始化的是**目标包目录**，共创建并核验 27 份文件，直接子项为 `vault/`、`skills/`、`SKILLS-INDEX.md`，其中 `05-System-系统/` 初始仅含 `Templates-模板/`；知识库根为 `"<目标包目录>/vault"`，技能核验入口为 `"<目标包目录>"`；默认 `--layout legacy` 保持兼容不变）
    - `python -B -m ops refactor-tree --root "<待迁移vault>" --work-dir "<库外工作目录>" --target-backup "<库外独立备份目录>"`（默认 `--dry-run` 预演；`--apply` / `--verify` / `--rollback`、受限原件重预演与 `VERIFIED_COMPLETE` 判据详见 [V2 升级与双端接续指南](docs/upgrade-v2.md)）
  - **统一日常只读门禁（推荐）**：`python -B -m ops lint --root "<目标包目录>/vault" --gate`（注意 `--root` 传 **vault** 而非包根；支持 `--layout {auto,legacy,legacy-public,classic,v2}`、`--quiet`、`--baseline "<历史基线.json>"`、`--json-out "<库外报告.json>"`、`--run-id "<本轮唯一ID>"`、`--today YYYY-MM-DD`；仅 `PASS` 退出码为 `0`、`WARN/UNKNOWN=1`、`FAIL/参数错=2`，直接调度与证据包装契约详见 [同步与定时参考](docs/sync-and-schedule.md)）。
  - **受控写入、档案与活跃区按需读取**：
    - `python -B -m ops safe-write --root <vault> --target <相对路径> --source <库外源文件> --backup-dir <库外备份目录>`（默认预检；`--apply` 需另传 `--expected-sha256` 与 `--expected-source-sha256`）
    - `python -B -m ops read-user --root <vault>`（默认仅返回 L1 标题地图；可加精确 `--section <L1标题>`、`--layout`、`--legacy-only`）
    - `python -B -m ops outline --root <vault> --project <项目ID> --file <项目内相对文件>`
    - `python -B -m ops read-section --root <vault> --project <项目ID> --file <项目内相对文件> --heading <精确标题>`（无前缀兜底，可限 `--max-output-bytes`）
    - `python -B -m ops search --root <vault> --project <项目ID> --query <字面关键词>`（可限 `--max-hits`、`--max-snippet-chars`）
  - **受监督归档与锁预检**：
    - `python -B -m ops archive-old --root <vault> --target <库内相对目标>`（默认预览；单件库内移动需 `--apply --backup-dir <库外备份目录> --expected-sha256 <64位哈希>`，内置跨项目有界 BFS 活跃依赖保护）
    - `python -B -m ops archive-plan --root <vault> --archive-root <库内相对目录> --out <库外JSON路径>`（只读冷归档盘点，恒 `can_move: false`，支持 `--today`、`--media-id`、`--copy-verified`）
    - `python -B -m ops check-locks --json`（Windows 只读进程计数，恒 `directory_lock_verified: false`，非 Windows/失败报 `UNKNOWN`）
  - **既有兼容命令（完整保留）**：`ops doctor --root vault`（`PASS/WARN=0`、`FAIL/UNKNOWN=1`）、`ops brief {show,compare,sync,confirm}`、`ops verify-restore --source <冻结源> --restored <独立恢复目录>`、`ops triage-preview --root vault --target-dir <目标目录> --ref-scope <范围文件>`、`ops conflicts --root vault`、`ops check-skills --root .`（详见 [恢复与对账](docs/recovery.md)、[工作流手册](docs/workflow.md)、[G1 串联指南](docs/g1-guide.md) 与 [更新日志](CHANGELOG.md)）。
  - **专项工具**：先读 [离线接续](offline/README.md)、[版本管理](g1/README.md)、[候选整理](closeout/README.md)、[P2 可选扩展](extras/README.md) 或 [受监督冷归档指南](docs/cold-archive.md)，按需选择。
- **支持平台口径**：当前主验收环境为 **Windows + Python 3.12+**；代码保持跨平台标准库兼容，macOS / Linux / Android 尚未完成实机验收。
- **验收与证据口径**：
  - **已在 Windows + Python 3.12+ 隔离虚构环境验证**：`ops`、`g1`、`offline`、`closeout`、`extras` 五套自动化测试、真实 Windows 联接拦截、Tkinter 窗口组件构建冒烟及全新目录隔离演练。
  - **尚未完成真机/外部验收（不得视为已通过）**：真实本机 LLM 推理服务、真实 Syncthing 守护进程、真实 Kopia/restic/7-Zip 加密备份介质、跨物理设备实际接收与回读、外部桌面客户端自动加载规则/技能、Tkinter 人工点击交互验收，以及 macOS / Linux / Android 实机。
- **测试环境说明**：运行 `ops`、`offline`、`closeout` 测试套件需要当前工作目录允许创建和清理临时目录（`g1` 须显式指定 `--workdir`）。若在受限 Windows 沙箱中遇到临时目录 ACL 拒绝（`WinError 5`），请记录为环境权限阻断，不要降低安全检查或修改断言。
- **同步不是备份**：多端同步仅传输文件变更，无法替代独立快照与恢复验证。
- **支持本地直读优先**：日常直接读取 `CURRENT.md` 与项目正本，**不要求例行维护执行单镜像**；旧 `ops brief` / `offline/offline.py` 镜像命令保留为显式可选兼容工具。
- **不挂载默认客户端 Hooks**：按 A8 试点未通过结论，本包不提供也不默认注册任何客户端 Hook 或后台自动注入；安全底线由最小规则、确定性工具校验与客户端/系统原生权限承担。
- **检索与生态边界**：不预装分词 `.dll`、向量库或常驻文件监视器；后台维护与 Agent 脚本不依赖运行中的图形客户端 CLI；`.base` 等视图文件仅限用户前台自用，不作权威状态源。

## 5. 能力范围

| 模块 | 已包含 | 未包含 |
|---|---|---|
| 知识库与技能 | 虚构项目、五红线根入口（`AGENTS`≤30行）、多端薄入口（`CLAUDE`/`COPY_TO_YOUR_AGENT`）、`SKILLS-INDEX.md`、恢复/交接/隐私/同步/G1/冷归档指南、三层四要素模板与改动单 | 自动安装、客户端自动加载证明、默认 Hooks、跨端同步、后台采集 |
| 运维体检、门禁、迁移与治理（`ops`） | 布局解析（`legacy`/`classic`/`v2` 与双根阻断）、统一每日只读 `lint`（含原子报告与 `report_sha256`）、共享安全 I/O 与 `safe-write`、精确 L1 `read-user`、`outline`/`read-section`/`search`、单件暖归档 `archive-old`（跨项目 BFS 保护）、只读冷盘点 `archive-plan`、`check-locks` 预检、受监督迁移 `refactor-tree`、兼容 `doctor`/`brief`/`verify-restore`/`triage-preview`/`conflicts`/`check-skills`/`init` | 备份执行、同步引擎、批量冷归档 `apply`、云端自动上传、定时注册、自动脱敏保证、跨设备实机同步证明 |
| G1 | 批准链查漏、显式状态持久化与异常去重（`guard_state.py`）、换版预检、显式授权换版（单写入端前提下的逐文件条件回退，不承诺任意并发整批原子性）、端到端指南 | 自动归档、删除、通知发送、无人值守调度 |
| 离线工具 | 摘要比对、快照报告检查 | 备份执行、恢复证明 |
| 候选整理 | 本地显式导出解析、离线筛选、人工复核声明、库外隔离导出 | 后台采集、自动入库、客户端 Hook、核心内置 LLM/GUI |
| P2 可选扩展（`extras/`） | 独立于核心的字面量回环 OpenAI 兼容 LLM 适配器、标准库 Tkinter 复核界面（无图形自动提示回退 CLI）、Syncthing 回环只读状态适配器、受监督冷归档指南 | 自动采集、自动归档、永久删除、自动注册任务、内置同步/备份引擎、自动上传、公网模型调用 |

命令中的盘符仅为占位符。可选工具要求 Python >= 3.12，使用标准库。

[更新日志（CHANGELOG）](CHANGELOG.md) · [V2 升级与双端接续指南](docs/upgrade-v2.md) · [MIT 许可证](LICENSE) · Copyright (c) 2026 Xwb
