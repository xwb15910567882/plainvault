# 共享技能索引（SKILLS-INDEX）

本文件登记本包内置的通用技能元数据、许可与校验和。**放置于目录中不代表客户端已自动发现或加载（`loaded_in_client: UNKNOWN`），也不代表已授予写入、外发或删除权限（`permissions_granted: UNKNOWN`）**；请在目标客户端新会话中分别核验。

校验命令：`python -B -m ops check-skills --root .`

## knowledge-system-workflow

- name: knowledge-system-workflow
- purpose: 通用本地知识库的开始工作、结束工作、里程碑检查点与跨助手轻量接力入口
- trigger: 开始工作、结束工作、明确新建或接入持久项目、知识库状态检查或显式调用（普通问答与讨论触发词不触发）
- source: 本心库 / 素卷库（PlainVault）公开包内置通用适配技能（历史首发基线：Personal AI Knowledge Base）
- version: 2026-12-24-v1.0
- scope: public-template
- status: approved
- dependencies: 无脚本或第三方运行依赖；可选配合 `ops` / `offline` Python 3.12 标准库工具使用
- network_access: none
- data_access: 仅按需读取当前获准目录内的规则、索引与项目入口
- last_reviewed: 2026-12-24
- license: MIT
- path: skills/knowledge-system-workflow/SKILL.md
- checksum: 54AC0C860D9D595622ED516EE64EC80EF7E468D6FDF5C100B94FDF417B216ADB

## project-governance-workflow

- name: project-governance-workflow
- purpose: 审核和优化已有治理文件的项目，处理规则冲突、过期状态、版本与审批证据、重复维护和发布回读
- trigger: 显式调用，或要求审核/优化已有正式治理入口的项目文档
- source: 本心库 / 素卷库（PlainVault）公开包内置通用适配技能（历史首发基线：Personal AI Knowledge Base）
- version: 2026-12-24-v1.0
- scope: public-template
- status: approved
- dependencies: 无脚本或第三方运行依赖
- network_access: none
- data_access: 仅当前审核任务获准读取的规则、状态与决策文档
- last_reviewed: 2026-12-24
- license: MIT
- path: skills/project-governance-workflow/SKILL.md
- checksum: 37B949357A6BB74630FB14A7E925D668940C4B9BA4133212BA8C698ABCD794AC
