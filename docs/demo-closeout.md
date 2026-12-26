# 可选试用：从用户原话到人工核对的个人信息候选

这是纯离线、虚构数据的核心工具体验，建议已具备 Python 3.12+ 的用户尝试；无需在首次试用时完成。只用软件自带的一段示例原话，不需要账户、模型、Node、网络，也不读取 Codex、Antigravity 或 DSH 的真实会话。生成的候选不会自动写入知识库。

## 1. 准备一个独立试用目录

在解压后的软件根目录打开 PowerShell，使用 Python 3.12 或以上版本。运行：

    python --version
    $base = Read-Host "请输入已存在的本机独立试用父目录的绝对路径"
    $demo = Join-Path $base ("plainvault-demo-" + [guid]::NewGuid().ToString("N"))
    New-Item -ItemType Directory -Path $demo
    Copy-Item -LiteralPath ".\closeout\examples\sample.json" -Destination (Join-Path $demo "sample.json")

父目录应在知识库、软件仓库、真实客户端目录之外，不要选择网络盘、系统或用户资料目录，也不要使用默认的 AppData 临时目录。本次只创建一个独立新文件夹。

## 2. 查看原件，生成候选

先查看示例导出包含的会话：

    python -B -X utf8 -m closeout.cli inspect-export --root "$demo" --file sample.json

预期只有一个虚构会话 conv-1、一个节点。然后用一个固定关键词做离线筛选，不调用 AI：

    python -B -X utf8 -m closeout.cli screen --root "$demo" --db review.sqlite --provider export --thread demo-1 --input sample.json --conversation conv-1 --keyword "长期偏好"

预期：processed=1，blocked=0，added=1，vault_written=false。即筛出一条待确认的候选，并未写入正式知识库。

## 3. 人工核对，再明确选择

    python -B -X utf8 -m closeout.cli review-list --root "$demo" --db review.sqlite

预期 candidate_count=1、review_count=0；查看 raw 原文及 node=n1：

> 我长期偏好先列活动日期。

可同时打开试用目录中的 sample.json 核对原话。这里的来源是虚构导出，不是实际用户信息。以下指纹应与屏幕显示的 fingerprint 完全一致；若不同，停止，不要继续审批。

    $fp = "83bff32b5948300cb6aba15f271399b71217f9c72a21edf6e238db2f87f3dbeb"

**只有在本人看过这条原文，并决定批准此虚构候选用于演示后**，才运行：

    python -B -X utf8 -m closeout.cli review-decide --root "$demo" --db review.sqlite --fingerprint "$fp" --decision approved --inspect-confirmed

预期 decision=approved，inspected_quote_length=12。--inspect-confirmed 表示调用者已经人工核对，不是软件自动替人审核。真实使用中也可以选择 rejected（拒绝）或 needs_source（需补来源）。

## 4. 导出批准的候选

确认第 2 步返回的 source_sha256 与下面这份自带样例的摘要完全一致：

    $source = "d27880a177e4b735f617d04cc2463550e6d0dae450e398e23e026edee5c5adc4"
    python -B -X utf8 -m closeout.cli export-approved --root "$demo" --db review.sqlite --export-dir exports --source-sha256 "$source"
    Get-ChildItem -LiteralPath (Join-Path $demo "exports") -File

预期 exported_count=1、markdown_written=true、json_written=true、vault_written=false。打开 exports 中的 reviewed-*.md 和 reviewed-*.json，可核对原话与来源信息；文件名会随本次审核记录变化。它们是本人的待使用材料，不是正式知识库写入许可。

再运行一次第 2 步筛选命令，预期 processed=0、added=0；已有书签不重复产生候选。试玩结束后如不需要这些演示文件，可在资源管理器中删除本次唯一的 plainvault-demo- 文件夹，不删除它的父目录。

## 可选下一步：Windows 桌面三端整理

上述命令是独立的离线核心体验。想进一步了解真实三端会话整理时，再阅读 [可选桌面扩展](../extras/desktop-closeout.md)；它要求本人明确选择可信本地会话根、具体会话、首次筛选范围和工作目录。仅打开工具不会自动扫描。DSH 压缩日志才可能需要本人信任并明确选择的本地 Node；本体验不需要。

本体验不代表已验证您机器的真实客户端版本、日志格式或实际隐私数据。格式未知、源快照变化或不满足权限时应停止，而不是绕过门槛。
