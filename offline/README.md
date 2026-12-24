# 离线接续与快照报告

从解压后的根目录运行，使用 Python 3.12 标准库。仅给出当前目录内获准的相对路径，不接受上级路径或链接。工具不写文件、不调用同步客户端、不上传。终端会显示所选区块及项目相对路径，请先确认可见范围。

    python -IB offline/offline.py brief vault/projects/community/CURRENT.md
    python -IB offline/offline.py brief vault/projects/community/CURRENT.md --compare offline/mirror.txt

第一条把唯一的 current-brief 标记区块输出到终端。第二条与随包虚构镜像比较。MATCH 表示相同，POINTER_MISMATCH 时回到源文件核实，切勿覆盖。短编号仅便于辨认。正文超过 150 行或文件超过 20 KiB 时仅提醒。

    python -IB offline/offline.py snapshot offline/report.json --source 演示 --days 7 --now 2020-01-05T00:00:00Z

示例 report.json 内容为 [{"source":{"path":"演示"},"endTime":"2020-01-01T00:00:00Z","stats":{"errorCount":0}}]。来源是精确匹配的标签。示例按固定时点回放，预期 RECENT_REPORT。实际核查省略 --now，使用当前时间。仅使用完整、可信的单设备导出，按有时区的结束时间选最新记录。同一时刻有多条、缺关键字段或时间在未来时返回 UNKNOWN。RECENT_REPORT 只说明报告近期且未报错。未运行备份或核实介质。

换机前先留独立快照，再在新目录恢复样本并比较原件与恢复件的 SHA-256。同步两端分别创建虚构文件、核对对端收到的内容，遇到冲突先保留双方版本。不要复制设备身份、缓存、密钥或直接覆盖现有库。

运行自测用 python -B offline/test_offline.py，临时数据位于当前目录，测试结束自动清理。
