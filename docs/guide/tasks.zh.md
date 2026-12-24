# 任务与门

**任务**是 bacmap 改变状态的唯一途径。任务引擎执行七种任务类型，记录每一步，施加门（gate），
并保留不可变的证据轨迹。各界面只负责提交任务；它们从不直接写存储。

## 1. 七种任务类型

| 类型 | 用途 | 输入形态 | 典型终态 |
|---|---|---|---|
| `analyze` | 对数据集运行固定的 Snakemake 管线 | `samples`、`fasta_dir`、`fastq_dir` 之一（或 Web 上传 `sample_sheet_id`） | `succeeded`；若分析结论门标记了某段文本，则为 `awaiting_approval` |
| `reanalyze` | 在不可变 base run 上补跑选定阶段 | `samples`、`steps`、可选 `base_run_id` | `succeeded`（成功后链接新 run） |
| `curate` | 构建本地流行病学基线候选 | 可选的 `scope` | `awaiting_approval`（发布门 + 签名） |
| `mine` | 在无网络的沙箱中运行用户/智能体的 Python 脚本 | `objective`、`script`，可选 `input_paths` | `awaiting_approval`（挖掘门 + 签名） |
| `write` | 用本地知识库对稿件/报告草稿做门控校验 | `objective`、`draft`（`known_citations` 已废弃并被忽略） | `awaiting_approval`；遇到未知引用则为 `failed` |
| `record` | 元数据、化验结果、知识库导入/审批、湿实验批量写入 | `kind` + 各字段 | `succeeded` / `failed` |
| `research` | Research Workbench 会话或外部 R `advstats` 分析（ADR-23） | `analysis: session|advstats` + 类型化字段 | `succeeded` / `awaiting_approval` / `failed` |

**封闭路径**：`analyze` 与 `curate` 运行固定的 DAG/算法。**开放路径**：`mine` 与 `write`
携带必须由人审阅的代码/文本；它们只能以经人确认的计划形式被接受。

## 2. 任务状态

```text
pending ──► running ──► succeeded
                │
                ├──► failed
                ├──► cancelled
                └──► awaiting_approval ──► succeeded | failed
```

`pending` 存在于模型中，但提交后通常直接进入 `running`。`awaiting_approval` 表示某个门给出了
`needs approval` 的结论；必须由人签批或拒绝该任务。`tasks.sqlite` 中的任务表是真相来源；
查询时会先把 DBOS 状态对齐进来。

```bash
bacmap task list
bacmap task show <task_id> --json
bacmap task cancel <task_id>        # only non-terminal tasks
```

## 3. `analyze`

### 参数

| 字段 | 必填 | 说明 |
|---|---|---|
| `samples` | 三者之一 | 已登记的数据集 ID |
| `fasta_dir` | 三者之一 | `.fna/.fasta/.fa` 的绝对目录；逐个基因组登记 |
| `fastq_dir` | 三者之一 | 成对 `*_R1/_R2`（或 `*_1/_2`）reads 的绝对目录 |
| `sample_sheet_id` | 仅 Web 上传（输入形式之一） | `POST /api/v1/sample-sheet/import` 生成的 32 位十六进制 ID；在 `_step_register_inputs` 合并已保存的 XLSX 登记表后运行分析（`POST /api/v1/tasks` 不接受该字段） |
| `species` | 仅与目录同用 | 三字母物种码或名称；FASTA 省略时用 gside 自动识别；FASTQ 默认 `UNK`（需要物种特异分型时请显式给码，如 `SEN`；`SAL` 为属级兜底） |
| `species_mode` | 否 | gside 物种鉴定模式：`marker`（部署默认）、`ani`、`mash`、`sourmash`、`gtdbtk` 或 `all`；省略时继承工作流 `config.yaml` |
| `species_escalation` | 否 | 起始档未定种时按 `marker → ani → mash → sourmash → gtdbtk → all` 升档（受 `species_mode_max` 限制）；省略时继承配置 |
| `species_mode_max` | 否 | 升档阶梯的最高模式；省略时继承配置（默认 `all`） |
| `taxonomy_validation` | 否 | 额外运行 CheckM2 组装质量 + GTDB-Tk 分类验证（独立 `taxonomy` 环境的 `gside validate`）；省略时继承配置（默认关闭） |
| `resource_profile` | 否 | `auto`（默认）/`low`/`balanced`/`max`；引擎按实时 CPU 负载与可用内存限制核数和线程 |
| `panel_databases` | 否 | 毒力/耐药/质粒筛查库列表；省略时用管理员默认值，空列表表示本次关闭全部通用面板 |
| `interpretation_text` | 否 | 仅内部/引擎层使用：由分析结论门校验的可选文本；不是 CLI/计划字段，也不会自动生成 |

只允许一种输入形态。`samples`、目录与 `sample_sheet_id` 互斥；`species` 不能与
`samples` 或登记表同时给出。Web 控制台「任务」页负责创建 XLSX 登记表上传（
`GET /api/v1/sample-sheet/template.xlsx` 下载模板，
`POST /api/v1/sample-sheet/import` 上传填写后的工作簿），见
[Web 控制台](interfaces.zh.md)。上传本身不编辑 `samples.tsv`，登记在任务工作流首步内完成。
三字母物种码按“属名首字母 + 种名前 2 字母”：属级 `SAL`（沙门菌属）、`SHI`（志贺菌属）；
种级 `SEN`（肠道沙门菌）、`SBO`（邦戈尔沙门菌）、`SDY`/`SFL`/`SBY`/`SSO`（痢疾/福氏/鲍氏/
宋内志贺菌；`SBY` 用于消解与邦戈尔沙门菌 `SBO` 的冲突），以及 `ECO`、`VPA` 等。当前 gside
的 `Salmonella_enterica`/`Salmonella_bongori`/`Shigella_flexneri` 标签分别归一为
`SEN`/`SBO`/`SFL`。

### 物种鉴定与组装验证 {#species-identification-and-assembly-validation}

`species_identify` 规则经薄适配器 `workflow/scripts/gside_species.py` 调用
`gside scan --mode ...`。`species_mode` 可选规范模式 `marker`、`ani`、`mash`、`sourmash`、
`gtdbtk` 或 `all`；`all` 在可用方法间仲裁（包含 GTDB-Tk 档）。开启 `species_escalation: true`
后，未定种的 verdict 会沿 `marker → ani → mash → sourmash → gtdbtk → all` 逐档升级到
`species_mode_max`，每档结果记入 `attempts`；未就绪的档落空不崩溃，全档失败仍为 `Unknown`
并带诊断。模式或升级阶梯会调用 `gtdbtk`/`all` 时，必须提供 GTDB→NCBI metadata 表
`$BACMAP_HOME/refs/gside/bac120_metadata.tsv.gz`（或 `BACMAP_GTDBTK_NCBI_METADATA`）；工作流
自动传入 `--gtdbtk-ncbi-metadata`，缺文件时快速失败。上报物种遵循全局 NCBI 分类命名
基准（marker/ANI/mash 为 NCBI 名称；sourmash/GTDB-Tk 由 gside 默认从 GTDB 转换为 NCBI
名称）；工作流的 GTDB-Tk 翻译补充完整 `ncbi_classification` 与 `ncbi_species`，bacmap
优先采用 `ncbi_species`。

`taxonomy_validation: true` 会加入 `taxonomy_validate` 规则，在独立 `taxonomy` 环境中运行
`gside validate`（先 CheckM2 完整度/污染，再 GTDB-Tk 分类），写出
`{sample}/taxonomy/validation.json`；最终报告摘要把结果写入 `steps.taxonomy_validation`
（初步摘要不等待该步）；gside 非零退出（缺库/缺工具或工具失败）会让规则失败并删除半成品输出。
环境准备：`pixi install -e taxonomy`，并把 `CHECKM2_DB`/`CHECKM2DB`、
`GTDBTK_DATA_PATH`/`GTDBDB` 指向对应数据库（工作流辅助同步每组别名供 gside 读取）。不要把
`checkm2`/`gtdbtk` 并入默认环境：CheckM2 的 TensorFlow 依赖栈与 SPAdes/setuptools 冲突。

逐任务示例（Web 抽屉「鉴定与验证」、CLI/API/计划，或直接 `run_analysis.py`）：

```bash
bacmap task submit --type analyze --samples SAM-TYP-001 --species-mode ani
bacmap task submit --type analyze --samples SAM-TYP-001 --species-mode all
bacmap task submit --type analyze --samples SAM-TYP-001 --species-escalation --species-mode-max gtdbtk
bacmap task submit --type analyze --samples SAM-TYP-001 --taxonomy-validation
```

省略的选项继承部署目录的工作流配置（`config.yaml`，可用 `config.local.yaml` 覆盖，或经
`run_analysis.py` 指定）：`species_mode`（`marker`）、`species_escalation`（`false`）、
`species_mode_max`（`all`）、`species_db`（可选 gside `LAYER:NAME` 选择器）、
`species_ncbi_metadata`、`species_threads`（4）、`taxonomy_validation`（`false`）、
`taxonomy_threads`（4），以及内存估计 `resources.checkm2_mb`（8192）/
`resources.gtdbtk_mb`（65536）。预检会在进入 Snakemake 前检查本次请求的验证或可触发 gtdbtk 的
模式所需数据库、metadata 与工具，逐项列出缺失资源并快速失败。

线程与内存：`species_identify` 使用 `species_threads`（仍受部署 `threads` 上限约束），
`taxonomy_validate` 使用 `taxonomy_threads`（同样受 `threads` 裁剪），两者都向 gside 传
`--threads`。CheckM2 与 GTDB-Tk 顺序执行，故 `taxonomy_validate` 的内存声明取两者较大值
（主机预算裁剪后的 `max(checkm2_mb, gtdbtk_mb)`）。`gside_species.py` 每个 gside scan 档位超时
3600 s；验证包装器外层规则允许 7200 s（gside 0.2.6 内部 CheckM2 600 s、GTDB-Tk 3600 s）。
任务引擎在任务启动时按实时 CPU 负载与可用内存重新计算主机感知资源方案（`resource_profile`）；
任务运行中不支持动态修改 Snakemake 作业的线程/内存（Snakemake 资源声明是调度估计而非 cgroup
硬限制，`gside validate` 也没有运行中调参通道）——需要重新提交任务，或在启动前调整部署配置。

### 筛查数据库

通用面板（所有物种可用）分三组，管理员可在控制台 **系统 → 数据库管理** 设置默认值；
单次分析可临时勾选或改选：

| 组 | 可选库 |
|---|---|
| 毒力基因 | `vfdb`、`victors` |
| 耐药基因 | `card`、`argannot`、`bacmet2`、`ncbi`、`megares`、`resfinder` |
| 质粒 | `plasmidfinder` |

Web「提交任务」抽屉只列出本机已安装的面板库；未安装的库在「数据库管理」安装前不显示。
CLI/API 传入的库仍由预检校验。

```bash
# 本次只跑 VFDB + Victors + ResFinder（不跑 CARD/PlasmidFinder）
bacmap task submit --type analyze --samples SAM-TYP-001 \
  --panel-databases vfdb,victors,resfinder
```

物种特异的分子血清型、毒素与分型库由注册表按物种自动路由（例如沙门菌
`sen_sero`、致泻性大肠 `eco_dec/ecoh`、志贺菌 `shi_sero`、副溶血弧菌
`vpa_ok/vpa_vf/vpa_pai`、霍乱弧菌 `vch_oagc/vch_vf`、空肠弯曲菌
`cje_penner/cam_vf`、鲍曼 `ab_k/ab_o`、肺炎克雷伯 `kpsc_k/kpsc_o`、单增李斯特
`lmo_sero`、肺炎链球菌 `spn_sero`、脑膜炎奈瑟菌 `nme_sero`、铜绿假单胞菌
`pau_sero`、无乳链球菌 `sag_sero`、嗜肺军团菌 `lpn_sero/lpn_vf`、A 群链球菌
`spy_emm`、金黄色葡萄球菌 `sau_ent/sau_spa`、艰难梭菌 `cdi_vf`）。这些库不下载
就不会硬跑：预检会列出缺失库和 `gspec db fetch -d <库>` 安装命令，绝不隐式下载。

> 管理员可在控制台「系统 → 数据库管理」直接点击未安装库的「安装」按钮（后台执行
> `gspec db fetch`），已安装库可点击「更新」按钮原地刷新（gmlst 方案执行
> `gmlst scheme update`）；CLI 等非 Web 场景仍按预检提示手动执行。
>
> 注：弯曲菌毒力库在 gspec 目录中的实际名称是 `cam_vf`（需求中的 `cje_vf` 面板）；
> 上游没有同名 `cje_vf` 库。
>
> 注：`spy_emm` 是化脓性链球菌（A 群链球菌，SPY）的 emm 分型库；无乳链球菌
> （B 群，SAG）使用荚膜血清分型 `sag_sero`。若要做 B 群 emm 检测，需要上游提供
> SAG 专用参考库，bacmap 不会把 SPY 库挪用到 SAG。

### 示例

```bash
# Registered datasets
bacmap task submit --type analyze --samples SAM-TYP-001,SAM-TYP-002

# Assembled genomes: scan, register and analyse; species detected per genome
bacmap task submit --type analyze --fasta-dir /data/genomes

# Reads: paired files, known species
bacmap task submit --type analyze --fastq-dir /data/run42 --species SEN

# 共享/繁忙工作站：强制保守方案
bacmap task submit --type analyze --samples SAM-TYP-001 --resource-profile low
```

任务启动时引擎会重新计算资源方案（`bacmap doctor --json` 可看到同一探测结果）：
config 里的 `threads`/`cores` 只是上限，不是承诺值。方案会扣除当前机器负载与可用内存，
限制每条规则的线程数，并把 `mem_mb` 预算传给 Snakemake。30 GB 内存的机器不会因为
有 12 个 CPU 就盲目启动 12 个重任务。计划可设置 `resource_profile`；MCP/CLI 用户可以先
查看推荐值再运行。

管线启动前会执行只读数据库预检（`bacmap database status`）；缺 Bakta/eggNOG、gmlst scheme、
gspec 库或 SNP 参考基因组时立即失败并给出安装命令，不会隐式下载。

预检还会报出一类"不算缺失"的缺口（v1.10.46）：catalog 里明明有该物种的 MLST/cgMLST 方案，
但 registry 和 `tool_selection.yaml` 都没声明。它不会失败，但该步骤会静默写成 `NO_SCHEME`，
所以以 `decisions` 单独列出——看到它就说明要么下载并声明，要么明确接受这一步没有结果。

需要更快出结果时可关闭注释：

```bash
bacmap task submit --type analyze --samples SAM-TYP-001 --no-annotation
```

已有 run 可以只补跑指定阶段，不必重跑整条管线；会生成新的不可变 run，并 hardlink 复用
未变化产物：

```bash
bacmap task submit --type reanalyze --samples SAM-TYP-001 --steps mlst
```

当前允许 `mlst`、`amr`、`annotation`；base run 默认取这些样本共同的最近一次运行，
可用 `--base-run <run_id>` 指定。

作为 MCP 计划：

```json
{
  "tasks": [
    {"task_type": "analyze", "fasta_dir": "/data/genomes", "species": "VPA"}
  ],
  "rationale": "batch 42, assembled genomes"
}
```

管线写入 `results/runs/<task_id>/<sample>/`。成功后，`results/<sample>` 之类的扁平路径会重新
指向该次运行。摄取、门与报告生成读取运行目录，绝不读取可变的扁平别名（v1.9.3）。

结束时，bacmap 会创建：

- 一条不可变的 `analysis_runs` 记录 + `runs/<run_id>/run_manifest.json`；
- GOM `ANALYSIS` 对象（`analysis:<sample>:<run_id>`、按样本的 cgMLST 谱、队列汇总）；
- 一行菌株索引，用于快速检索；
- 每个样本一份模板化 HTML 报告。

## 4. `curate`

`curate` 为每个 **isolate（菌株实体）** 选择一个代表性运行，检查纳入标准，从构造上移除 D4
字段，然后保存一个候选基线。发布需要发布门和人的签名。

```bash
bacmap task submit --type curate --scope '{"pathogen":"Salmonella"}'
bacmap task show <task_id>          # awaiting_approval when the gate passes
bacmap task approve <task_id> --approver "Jane" --decision approve --signature "jd-2026-10-30"
```

范围字段：

| 字段 | 含义 |
|---|---|
| `pathogen` | 物种过滤（子串匹配；v1.10.101 起对大小写与下划线/空格不敏感——`Vibrio parahaemolyticus` 能命中 `Vibrio_parahaemolyticus` 的 verdict，只写到属的旧 verdict `Salmonella` 也会被 `Salmonella enterica` 命中） |
| `strains` | 显式的数据集或菌株实体 ID |
| `representative_dataset` | `{"<isolate>": "<dataset>"}`，用于覆盖默认的最新运行 |

选择细节：

- 分组键取自 samples.tsv 的 `isolate`（缺省时回落到数据集 ID）；
- 默认代表为摘要 mtime 最新者，并以稳定的规则打破平局；
- 候选记录 `representative_runs` 与 `superseded`；被排除的菌株实体带有原因；
- 纳入要求物种受支持，且有 QC 数据、分离日期、地区与来源；
- `representative_dataset` 中的拼写错误会报为 `representative_dataset_missing` /
  `representative_isolate_missing`，而不是被静默忽略。

三个范围字段都属于类型化模型 `CurateScope`（v1.10.101：`representative_dataset` 早已由 `build_candidate`
实现但模型里缺失，此前经 CLI 与计划提交会被 `extra_forbidden` 拒绝）。

计划示例：

```json
{"tasks": [{"task_type": "curate", "scope": {"pathogen": "Vibrio parahaemolyticus"}}]}
```

### 提交前预览（Web，v1.10.101）

`curate` 候选是对 `results/` + 元数据的纯读计算，因此 Web 控制台在建任务之前就能预览：
`POST /api/v1/curate/preview` 运行 `build_candidate` + 发布门，返回的视图与审批页后来展示的
（`GET /api/v1/tasks/{id}/baseline-candidate`）完全相同。在提交抽屉里这就是**范围 → 预览 → 提交**
三步：从下拉选病原，预览漏斗（已扫描 / 纳入 / 排除 / 被取代），对 `metadata_ok` 的行在面板内补录
缺失元数据（经既有 wetlab 接口提交 `record` 任务，合并不覆盖），行内切换代表运行，只有至少能
纳入一株时才允许提交（`empty_candidate` 被拦住）。详见[界面文档](interfaces.zh.md)的「提交任务」一节。
待审批的 `curate` 任务，`bacmap task show <task_id>` 的 message 现在直接携带发布门 JSON 结论。

## 5. `mine`

`mine` 让智能体用自定义 Python 分析**已经产出**的数据。脚本在无网络的容器内运行；宿主输入路径
以零拷贝方式登记并以只读挂载。

参数（计划中可用的那些）：

| 字段 | 必填 | 说明 |
|---|---|---|
| `objective` | 是 | 1–500 个字符；脚本应当产出什么 |
| `script` | 是 | 完整 Python 源码，≤20,000 个字符；计入计划哈希 |
| `input_paths` | 否 | 要登记并以只读挂载的绝对文件/目录 |
| `sandbox_image` | 否 | 默认 `docker://python:3.12-slim` |
| `input_data_class` | 否 | `D2`、`D3`（默认）或 `D4` |

脚本从其工作区读取 `context.json`：

```json
{
  "backend": "apptainer",
  "results_dir": "/data/results",
  "gom_db": "/data/gom.sqlite",
  "datasets": {
    "ds-0123456789abcdef": "/input/ds-0123456789abcdef"
  }
}
```

`datasets` 是一个**对象**，把数据集 ID 映射到路径。一个最小脚本：

```python
import json, pathlib, statistics

ctx = json.loads(pathlib.Path("context.json").read_text())
rows = []
for ds_id, root in ctx["datasets"].items():
    for path in pathlib.Path(root).rglob("*.tsv"):
        rows.append({"dataset": ds_id, "file": path.name, "bytes": path.stat().st_size})

out = {"n_files": len(rows), "median_bytes": statistics.median(r["bytes"] for r in rows) if rows else 0}
pathlib.Path("summary.json").write_text(json.dumps(out, indent=2))
```

工作区中创建的文件（`analysis.py` 与 `context.json` 除外）成为产物。只有在人签字之后，它们才能
通过挖掘门；未签字的产物永远不会进入报告。

## 6. `write`

`write` 对完整草稿施加**引用门**。引用只有与一条已审核的本地知识库条目（PMID 或 DOI）匹配时
才被接受。

| 字段 | 必填 | 说明 |
|---|---|---|
| `objective` | 是 | 1–500 个字符 |
| `draft` | 是 | 全文，≤40,000 个字符；计入计划哈希 |
| `known_citations` | 否 | **已废弃并被忽略**：引用白名单始终由服务端从本地知识库已审核条目加载，调用方不能自填标识符绕过引用门 |

```json
{
  "tasks": [{
    "task_type": "write",
    "objective": "weekly V. parahaemolyticus brief",
    "draft": "In week 43 ... (PMID:12345678)",
    "known_citations": []
  }]
}
```

未知引用会让任务在进入审批之前就失败。如果条目只是暂存而尚未审核，请先审核它：

```bash
bacmap record knowledge-approve 12
```

## 7. `record`

记录类任务是元数据、化验结果和知识库的唯一路径。它们可审计，且从不直接修改存储。
`bacmap_record_data` **仅**在 `local-trusted` Profile 下经 MCP 暴露它们。

| 类型 | 必填 | 可选 |
|---|---|---|
| `metadata` | `strain_id`、`fields` | `sample_id` |
| `lab_result` | `strain_id`、`category`、`test_name`、`result` | unit、method、interpretation、standard、tested_date、tested_by、lab、notes |
| `knowledge_import` | `title` | authors、year、source、identifier、content、entry_kind（`literature`/`method`/`report`） |
| `knowledge_approve` | `entry_id` | — |

```bash
bacmap record metadata --strain-id HZCPE-01 \
  --field isolation_date=2026-10-12 --field province=Guangdong --field sample_source=food
bacmap record lab --strain-id HZCPE-01 --category mic \
  --test-name meropenem --result 0.25 --unit mg/L --interpretation S
bacmap record knowledge-import --title "Outbreak paper" --identifier PMID:12345678
bacmap record knowledge-approve 7
```

元数据字段受白名单限制；未知键会被拒绝。知识库审核是**一次性**的：后来的审阅者无法覆盖最初的
审核人。

## 8. 门一览

| 门 | 触发时机 | 通过条件 | 失败方式 |
|---|---|---|---|
| `analysis_claims` | analyze 结束 / `bio_verify_result` | 物种受支持，且可选的解读文本不与管线事实矛盾 | `reject` 或 `needs_human_review` |
| `baseline_release` | curate 结束 | 非空、无重复、物种/日期/地区/来源完整、无 D4 泄漏 | `reject`；不予发布 |
| `mining` | mine 结束 + 审批 | 产物非空、每个都可复现、经人签字 | `reject`；任务失败 |
| `citation` | write 结束 | 每个 PMID/DOI 都出现在已审核知识库中 | `reject`；任务失败 |

计划确认与任务审批在本表中**不是门**：它们是可信界面上的人工操作。实现细节见
[任务引擎与门](../concepts/task-engine.zh.md)。

## 9. 可复现性

每次 `analyze` 运行都会记录解析后的配置、哈希、工具版本、参考数据库版本、随机种子、工作流
commit 以及输入哈希。比较两次运行：

```bash
bacmap run list
bacmap run show <run_id>
bacmap run compare <run_a> <run_b>
```

`NOT_REPRODUCIBLE` 表示来源一致但结果不同；`DIFF_ATTRIBUTED` 表示差异可由参数/数据库/工具/输入/
工作流解释。

## 10. 取消与恢复

```bash
bacmap task cancel <task_id>
```

只有非终态任务可以取消。引擎基于 DBOS：进程挂掉后，重启会从最后一个已完成的步骤续跑工作流；
Snakemake 从 `.snakemake` 续跑。计划确认使用确定性的任务 ID，因此崩溃后重新确认不会产生第二个任务。
