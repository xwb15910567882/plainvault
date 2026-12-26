# P2 可选扩展包（`extras/`）

本目录存放**可选**的 P2 增强适配器（Python 3.12+ 标准库；仅选择 DSH zstd 压缩日志时需另选可信兼容 Node），**独立于核心模块 `closeout/`、`ops/`、`g1/` 与 `offline/` 之外**。核心模块绝不反向导入 `extras/`，确保默认运行始终保持零网络与无 GUI 依赖。

## 1. 模块一览

### 1.1 本机 OpenAI 兼容 LLM 筛选适配器（`extras/local_llm.py`）

- 仅允许**字面量回环 IP**（标准回环地址段，如 `127.0.0.1`、`::1`），拒绝域名（含 `localhost`）、公网/局域网地址、凭据 URL、查询参数与代理。这只证明本工具连接本机服务，并不保证所选服务在本机推理、不转发到外部或不留日志。请独立确认服务可信、符合本次授权；不确定就使用离线筛选。
- 禁用所有 HTTP `3xx` 重定向（命中立即终止，不发第二次请求）。
- 先校验端点并读取/校验显式导出文件（超限压缩包在发起 HTTP 请求前即被拒绝），发送前再次执行 `is_safe_for_screening`（含 `SENSITIVE` 与 `p3_safe` 组合）拦截；发送器仅序列化重新构造的 `{id, text, context: ""}`，拒绝非空 `context`、额外字段、非字符串原文与重复编号。
- 仅接受严格编号 JSON 回复 `{"candidate_ids": [...], "review_ids": [...]}`，拒绝重复编号、越界/虚构编号、额外字段或转述摘要；所有留档原文均来自原始导出，不信任模型改写。

```sh
python -B -m extras.local_llm screen \
  --root <隔离目录> \
  --db <隔离数据库.sqlite> \
  --provider export \
  --thread <会话ID> \
  --input <导出.zip或.json> \
  --conversation <对话ID> \
  --endpoint http://127.0.0.1:8080 \
  --model <本机模型名>
```

### 1.2 标准库 Tkinter 人工复核桌面界面（`extras/review_ui.py`）

- 仅包装 `closeout.review.HumanReviewSession`，**绝不写入 Vault 或 `USER.md`**。
- 强制“先点击核对原文 -> 才启用批准/驳回/待补来源按钮”。
- 无图形环境或缺少 Tkinter 时退出码 `2` 并返回 `GUI_UNAVAILABLE`，提示回退至命令行 `python -B -m closeout.cli review-list --root <dir> --db <path>`。

```sh
python -B -m extras.review_ui --root <隔离目录> --db <隔离数据库.sqlite>
```

### 1.3 Syncthing 回环只读状态适配器（`extras/syncthing_adapter.py`）

- 仅发出 `GET` 请求（`/rest/system/ping`、`/rest/db/status`、`/rest/db/completion`），严格限定字面量回环 IP、禁重定向、禁代理。
- 严格校验响应字段：仅接受已知文件夹状态（`idle` / 同步与扫描中 / `error`），拒绝透传任意文本或缺失/非法/越界数值；`error` 返回 `FAIL`（退出 `1`），同步中或完成度 `< 100` 返回 `WARN`。
- API Key 仅从显式 `--api-key-file`（普通文件 `<= 4096` 字节，拒绝符号链接/Windows 联接与 UNC 路径）读取，绝不回显。
- **边界声明**：本机只读状态空闲**不独立证明**远端设备已完成接收或回读。

```sh
python -B -m extras.syncthing_adapter \
  --endpoint http://127.0.0.1:8384 \
  --api-key-file <本机密钥文件.txt> \
  --folder <目录ID>
```

### 1.4 三端日常收工桌面扩展（v1.3.1 可选试用）

[打开使用说明](desktop-closeout.md)。主动指定会话目录，先按元数据列出会话再选中读取。选中的有界日志完整读入本机以解析用户原话，书签仅限制筛选与保存；不会仅物理读取新增文件字节。默认离线，支持续筛、审核、排除指针抽查及新批准条目的隔离出件。旧 v1.3.0 首次无书签又无精确收工标志时会从所选会话头筛，v1.3.1要求明确初始范围与缺证/变化后的单次回补授权。DSH 压缩日志需明确选择可信、已安装并支持 zstd 的本机 Node；不安装、不猜测路径，无此依赖时仍可使用其他端和原工具。桌面扩展与核心默认禁探测规则分离，不能写正式档案。

## 2. 实测与未实测证据边界

- **已实测（Windows + Python 3.12+ 隔离虚构样本）**：字面量回环模拟服务器单元测试、重定向单请求截断、真实超限（`> 2 MiB`）ZIP 零请求、敏感 `context` 与额外字段拦截、Syncthing 反射密钥/空对象/`error`/非法数值拒绝、Tkinter 无头回退与窗口组件构建冒烟、Windows 真实联接拦截。
- **未实机验收（不得视为已通过）**：真实本机 LLM 推理服务（如 llama.cpp / Ollama）、真实 Syncthing 守护进程、Tkinter 人工交互点击验收、真实外部桌面客户端自动加载、macOS / Linux 实机。
- v1.3.0 三端试用另有 18 项新增自动化专项，含虚构会话自动点击完整流程，见 [更新日志](../CHANGELOG.md)。真实用户操作、真实模型服务和客户端新版本不等于该测试通过。v1.3.1在 Windows 虚构资料中 extras 90 项、全量 313 项全部通过，不代表在真实客户端试用。
- 测试命令：`python -B -X utf8 -m unittest discover -s extras/tests -v`。请在完整独立解压的一次性测试副本运行（所有上级路径无 AppData/LocalAppData 等禁段、非同步、非库、非客户端目录）。可通过 PLAINVAULT_TEST_ROOT 指定明确已存在的合法测试根；PLAINVAULT_TEST_NODE 只指定本人选定的可信兼容 Node。不要把整个副本解压到常位于 AppData 的系统 %TEMP% 路径再测，也不要放宽保护。
