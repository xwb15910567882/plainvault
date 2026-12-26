# 本心库（PlainVault）

**换个 AI 助手，怎么接着上次的工作往下做？**

把项目进度和决定写在自己掌握的本地文件里。下次开新对话，你和助手都能查到三件事：**哪一版算数、为什么这样定、下一步能改什么。**

本心库是一套 Markdown 模板、虚构示例和协作规则。下载后，用文本编辑器或 Obsidian 就能离线读写。需要检查断链、查找资料或核对备份时，再用可选的 Python 工具。

[下载 v1.1.0 示例包](https://github.com/xwb15910567882/plainvault/archive/refs/tags/v1.1.0.zip) · [试用指南](docs/workflow.md) · [版本变化](CHANGELOG.md) · [MIT 许可](LICENSE)

## 试一次交接：报名截止日期要不要改？

在虚构的“邻里开放日”项目里，团队已经批准了报名说明。负责采购的人却发现，物料数量可能要在报名结束前就报上去。换了助手，你想让它核对日期，又不希望它把已经发出去的说明改掉。

1. 将示例包解压到一个全新的独立目录，与私人资料分开。先打开 [知识库入口](vault/AGENTS.md)，按指引查看[使用规则](vault/AI-POLICY.md)和[项目索引](vault/AI-INDEX.md)。
2. 在索引中找到[社区活动报名项目](vault/projects/community/README.md)。打开它的[当前状态](vault/projects/community/CURRENT.md)，顺着链接查看[已批准的报名说明](vault/projects/community/docs/registration-v0.2.md)和[核查草稿](vault/projects/community/drafts/deadline-check-draft.md)。
3. 如果助手已获准读取这份示例，可以开一个新对话，把下面这段话发给它。也可以自己对照文件找答案。

> 请从 vault/AGENTS.md 开始，找到社区活动报名项目。哪份说明正在生效？报名截止和草稿里的物料统计相差多久？如果要提修改建议，应该写在哪里？请列出依据，这次只读，不改文件。

<details>
<summary>展开核对答案</summary>

现行说明是 **v0.2**，可在[决定记录](vault/projects/community/DECISIONS.md)查到批准依据。报名截止是 2026 年 4 月 8 日 18:00，草稿里的物料统计时间是 4 月 7 日 18:00，相差 **24 小时**。

如果统计时间属实，最后一天报名的人可能没被算进去。先向采购方核实时间。获得写入批准后，只把建议写进核查草稿，重新打开核对。保留现行 v0.2 和历史 v0.1，等人决定是否换版。

</details>

如果助手无法访问本地文件，只分享你核准且已脱敏的必要片段，注明版本和缺件。助手可以据此讨论，但不能声称已读取或修改本地文件。详见[交接与隐私演练](docs/handoff.md)。

## 把自己的项目放进来

| 你的情况 | 从哪里开始 | 日常怎么维护 |
|---|---|---|
| 项目很小，一页就能说清 | [季度共读计划](vault/projects/reading-plan.md) · [单页模板](vault/templates/project-single.md) | 在同一页更新进度和下一步 |
| 有多个版本、草稿和审批记录 | [项目介绍模板](vault/templates/project-readme.md) · [当前状态模板](vault/templates/project-current.md) | 用 `README.md` 导航，只在 `CURRENT.md` 维护当前状态 |
| 想留下重要决定和经验 | [决定模板](vault/templates/decision.md) · [学习笔记模板](vault/templates/learning-note.md) | 记录依据、适用范围和什么时候需要重新判断 |

在自己的副本中建好项目后，把入口登记到 [AI-INDEX.md](vault/AI-INDEX.md)。每次有实质进展，就更新当前状态，留下一个明确的下一步。换助手时，先让它复述现行依据和可改范围，确认无误再继续。

本心库不会在后台收集聊天记录。哪些内容值得留下、哪些资料可以交给助手、哪份草稿可以成为正式版本，都由你决定。客户端是否自动加载规则和[技能](SKILLS-INDEX.md)，需要在该客户端中单独验证。

## v1.1.0 的可选工具

下面的命令在**含有 `ops/` 的工具包根目录**执行，使用 Python 3.12 或更高版本的标准库。先在随包的虚构示例上试用：

```sh
python -B -m ops lint --root vault --gate
python -B -m ops outline --root vault --project community --file CURRENT.md
python -B -m ops search --root vault --project community --query "报名"
```

- **检查项目**：`lint` 在声明范围内检查入口、链接、版本链与收件异常。只有 `PASS` 退出码为 0，`WARN` 或 `UNKNOWN` 为 1，`FAIL` 或参数错误为 2。旧命令 `doctor` 仍允许 `WARN` 返回 0。
- **按需阅读**：`outline` 列出标题，`read-section` 精确读取指定小节，`search` 在指定活跃项目内查找字面关键词。结果若有截断或跳过，不能据此断言整个库都没有相关内容。
- **保护原件**：`safe-write` 默认只预检。实际覆写已有普通文件需要明确批准、库外备份及源文件和目标文件的摘要。检查通过不代表获得写权限。

### 新建一个独立的 V2 副本

默认 `init` 仍使用原英文布局。可选的 V2 布局按个人档案、项目、收件箱、归档和系统分区。将下面的 `<目标包目录>` 替换成工具包之外**已经存在的空目录**，保留引号。

```sh
python -B -m ops init --target "<目标包目录>" --layout v2
python -B -m ops lint --root "<目标包目录>/vault" --gate
python -B -m ops check-skills --root "<目标包目录>"
```

已有项目可以继续使用原布局。准备迁移时，先读 [V2 升级与双端接续指南](docs/upgrade-v2.md)。`refactor-tree` 默认只预演，向库外写计划。实际迁移或回退需要独立备份、停写、同步静止、逐项批准和锁预检通过。接收端不要重复迁移。

## 按任务找手册

| 任务 | 入口 |
|---|---|
| 换助手、没有本地访问权限、比对交接摘要 | [交接与隐私](docs/handoff.md) · [离线工具](offline/README.md) |
| 核对正式版本、保留审批依据 | [版本管理指南](docs/g1-guide.md) · [G1 命令](g1/README.md) |
| 整理主动导出的聊天片段，人工筛选后再决定去留 | [本地候选整理](closeout/README.md) · [可选扩展](extras/README.md) |
| 跨设备接续、配置忽略项与每日只读检查 | [同步与定时参考](docs/sync-and-schedule.md) |
| 核对恢复副本、盘点历史版本 | [备份与恢复对账](docs/recovery.md) · [归档指南](docs/cold-archive.md) |

**同步也会传播误删。** 请单独配置备份，并实际恢复到库外空目录核对。设备交接前核实接收端的文件摘要和现行版本，同一时间只让一端写入。凭据、运行状态、报告、日志和备份留在同步目录之外。

## 验证范围

核心文档可独立使用。工具不会自动安装同步或备份服务、注册定时任务或向客户端注入规则。

v1.1.0 在 Windows 的隔离示例中验证了新装、读取、迁移预演和恢复对账。五套自动化测试在两处干净副本中合计通过 211 项。系统临时目录下两个套件曾失败，换到独立可写目录后通过，原因尚未确认。现场锁预检有警告，未对真实知识库执行迁移。

macOS、Linux、Android、真实跨设备同步和独立介质恢复、客户端自动加载、本地模型服务、图形界面人工操作及真实任务交接仍待实机验证。详见[更新日志](CHANGELOG.md)。

[MIT License](LICENSE) · Copyright (c) 2026 Xwb
