# 本机候选整理

## 1. 安全边界与设计约束

本模块默认执行最小权限与离线隔离原则：

- **仅显式路径输入**：所有导出文件、SQLite 状态库与审核出件目录必须显式指定，且强制约束在显式传入的 `allowed_root` 沙箱目录内（`boundaries.py`）。
- **禁止默认探测与用户目录访问**：代码中不调用 `Path.home()`、`os.path.expanduser`、`USERPROFILE`、`LOCALAPPDATA`、`APPDATA`，不扫描 `~/.codex`、`~/.gemini`、`~/.dsh` 或 `.obsidian`；遇到 `..` 路径穿越、UNC 路径、符号链接/联接点（symlink/junction）或禁止目录段时直接拒绝。
- **禁止客户端钩子与后台进程**：不包含、不注册、不调用任何客户端 Hook，不派生守护进程或分离窗口进程。
- **禁止模型服务与网络请求**：不包含任何 `http.client`/`urllib`/`socket` 调用，不访问 `127.0.0.1:8080` 或外部 API；筛选器通过依赖注入接口（`FullscopeSelector(sender)` 或离线回调）传入。
- **禁止自动写档**：任何流程均**不会**写入 `USER.md` 或任何知识库（Vault）；人工复核必须先逐条回读原话（`inspect`）再记录决定（`decide`），出件仅写入隔离目录且采用临时文件 + `fsync` + 回读 + 防覆盖发布（内容冲突时报错 `EXPORT_CONFLICT` 且保全原文件）。

需要直接整理三个桌面客户端会话时，可另行试用 [v1.3.1 可选桌面试用扩展](../extras/desktop-closeout.md)。它须由本人明确选定会话根和具体会话；选中的有界日志会完整读入本机再解析原话，增量书签只限制后续候选筛选。已发布 v1.3.0 首次无书签及精确历史收工标志时会从所选会话头筛，v1.3.1要求明确首轮范围及异常恢复授权。此桌面修复不改变这里显式导出、零网络和禁探测的默认入口；旧 v1.2.0 下载包不含桌面扩展。

## 2. 虚构示例

从包根目录运行，Python >= 3.12。相对输入路径从 --root 解析。第一条只读，第二条在示例目录新建本地复核数据库，请使用独立副本。

    python -m closeout.cli inspect-export --root closeout/examples --file sample.json
    python -m closeout.cli screen --root closeout/examples --db review.sqlite --provider export --thread demo-1 --input sample.json --conversation conv-1 --keyword 长期偏好
    python -m closeout.cli review-list --root closeout/examples --db review.sqlite

逐条比对原文后才可使用 review-decide。--inspect-confirmed 仅为调用方声明，程序不弹窗，也不能证明人已阅读。export-approved 仅用于隔离导出。系统不支持防覆盖链接且无法保证重命名不覆盖时停止。

## 3. 测试与边界

    python -m unittest discover -s closeout/tests -v
    python -m closeout.cli verify-integrity

输出指纹供独立比对。未提供客户端钩子、自动发现、本地模型服务或知识库写入。仅用虚构副本测试。Windows 的系统默认 %TEMP% 常在 AppData/LocalAppData 路径下，离线核心早已拒绝含这些禁段的工作根。请在完整独立解压的一次性测试副本（所有上级路径无 AppData/LocalAppData 等禁段、非同步、非库、非客户端目录）执行 `python -B -X utf8 -m unittest discover -s closeout/tests -v`。不要将整个测试副本解压进默认系统临时目录，也不要放宽原保护。v1.3.1的 closeout 45 项、全量 313 项已在 Windows 隔离虚构资料中通过；未读取真实私人会话或进行真实客户端试用。
