# P2 可选扩展包（`extras/`）

本目录存放**可选**的 P2 增强适配器（Python 3.12+ 标准库，零第三方依赖），**独立于核心模块 `closeout/`、`ops/`、`g1/` 与 `offline/` 之外**。核心模块绝不反向导入 `extras/`，确保默认运行始终保持零网络与无 GUI 依赖。

## 1. 模块一览

### 1.1 本机 OpenAI 兼容 LLM 筛选适配器（`extras/local_llm.py`）

- 仅允许**字面量回环 IP**（`127.0.0.1` 或 `::1`），拒绝域名（含 `localhost`）、公网/局域网地址、凭据 URL、查询参数与代理。
- 禁用所有 HTTP `3xx` 重定向（命中立即终止，不发第二次请求）。
- 先校验端点并读取/校验显式导出文件（超限压缩包在发起 HTTP 请求前即被拒绝），发送前再次执行 `is_safe_for_screening`（含 `SENSITIVE` 与 `p3_safe` 组合）拦截。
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
- API Key 仅从显式 `--api-key-file`（普通文件 `<= 4096` 字节，拒绝符号链接/Windows 联接与 UNC 路径）读取，绝不回显。
- **边界声明**：本机只读状态空闲**不独立证明**远端设备已完成接收或回读。

```sh
python -B -m extras.syncthing_adapter \
  --endpoint http://127.0.0.1:8384 \
  --api-key-file <本机密钥文件.txt> \
  --folder <目录ID>
```

## 2. 支持平台与测试

- 主验收环境：**Windows + Python 3.12+**（含真实本地回环 HTTP 模拟服务器测试、Windows 真实联接测试与 Tkinter 窗口构建冒烟）。
- macOS / Linux 保持标准库跨平台兼容，**尚未完成实机验收**。
- 测试命令：`python -B -m unittest discover -s extras/tests -v`
