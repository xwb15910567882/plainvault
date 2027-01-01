# 共享技能索引（SKILLS-INDEX）

本文件登记本包内置的通用技能元数据、许可与校验和。**放置于目录中不代表客户端已自动发现或加载（`loaded_in_client: UNKNOWN`），也不代表已授予写入、外发或删除权限（`permissions_granted: UNKNOWN`）**；请在目标客户端新会话中分别核验。

- **同会话去重与生命周期准则（R9）**：同一任务优先单一主入口——涉及治理冲突/审批证据审核时先用 `project-governance-workflow` 分析，日常开始/收工/接力用 `knowledge-system-workflow`，同会话不重复触发。仅在出现**两个真实重复场景**或**一次高风险标准操作**并经授权、许可与维护评估后，才提议新增技能；退役前须核依赖、兼容/暂停标记、替代回归、一次真实使用与可回退。
- **单一源更新保护与四层核验（S3 / S4）**：本文件与 `skills/` 为唯一维护源；更新技能前先核对来源、许可、版本、差异与校验和并保留回退副本，**禁止静默覆盖唯一源**；遇同名冲突或来源未知时保留原件、不自动删除。放置校验通过后仍须按 [docs/workflow.md](docs/workflow.md) §6.3 分列核验放置、显式读取、宿主原生发现与正/反例实际执行（未测宿主标 `UNKNOWN`）。

校验命令：`python -B -m ops check-skills --root .`

## knowledge-system-workflow

- name: knowledge-system-workflow
- purpose: 通用本地知识库的开始工作、结束工作、里程碑检查点与跨助手轻量接力入口
- trigger: 开始工作、结束工作、明确新建或接入持久项目、知识库状态检查或显式调用（普通问答与讨论触发词不触发）
- source: 本心库（PlainVault）公开包内置通用适配技能（历史首发基线：Personal AI Knowledge Base）
- version: 2027-01-01-v1.2
- scope: public-template
- status: approved
- dependencies: 无脚本或第三方运行依赖；可选配合 `ops` / `offline` Python 3.12 标准库工具使用
- network_access: none
- data_access: 仅按需读取当前获准目录内的规则、索引、项目入口及当次授权必要的个人档案 L1 小节
- last_reviewed: 2027-01-01
- license: MIT
- path: skills/knowledge-system-workflow/SKILL.md
- checksum: B3BC367E2801AFE321D770F30FACE14DCB7B893A62290F3FD7078269A1E905E3

## project-governance-workflow

- name: project-governance-workflow
- purpose: 审核和优化已有治理文件的项目，处理规则冲突、过期状态、版本与审批证据、重复维护和发布回读
- trigger: 显式调用，或要求审核/优化已有正式治理入口的项目文档
- source: 本心库（PlainVault）公开包内置通用适配技能（历史首发基线：Personal AI Knowledge Base）
- version: 2027-01-01-v1.2
- scope: public-template
- status: approved
- dependencies: 无脚本或第三方运行依赖
- network_access: none
- data_access: 仅当前审核任务获准读取的规则、状态与决策文档
- last_reviewed: 2027-01-01
- license: MIT
- path: skills/project-governance-workflow/SKILL.md
- checksum: D7485FB7C53223BECFBE8B54824B18C08CD5C7A124F418D34BA9E896EE6B12BC
