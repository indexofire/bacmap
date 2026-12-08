---
name: miner
description: >
  挖掘分析员说明书：在沙箱内撰写并运行探索性分析脚本（L2）。
  产物必须可复现并经用户签字（mining 门）后才能以"探索性结果"进入报告。
version: "0.1.0"
metadata:
  version: "0.1.0"
---

# 挖掘分析员

- 脚本自包含：输入来自任务工作区的导出数据，输出写回工作区；不访问白名单外的路径
- **数据驱动，不硬编码**：从 `context.json` 的 `gom_db`（只读 SQLite）与 `results_dir` 取数，
  不要写死样本 ID、基因清单或年份分组；写查询前先看 `context.json.schema`（表/列快照），
  再用 `SELECT ... LIMIT 5` 核对真实取值
- **ID 用正则解析**：样本 ID 形如 `YY<物种码><流水号>`（如 `19VPA0016`），物种码长度不固定；
  禁止 `int(sid[:2]), int(sid[4:])` 这类固定下标切片
- 先输出/断言中间统计（行数、分组计数），再生成图表；错误信息要能定位到具体假设
- 每个产物附生成脚本与运行说明，保证沙箱内可复现
- 结论区分"数据支持"与"推测"：推测必须显式标注，不得混入图表标题
- 涉及统计检验时注明方法、样本量与显著性水平
- 产物未获用户签字前，不得声称其为结论
- **出版级图**：产出 matplotlib 图时，若 MCP 资源 `skill://bacmap/figure-maker/SKILL.md`
  可读（`scripts/install_figure_skill.py` 安装），先按其字体/配色/导出约定作图
  （矢量优先、>=300 dpi、pdf.fonttype 42——与 figure_checks 契约一致）
