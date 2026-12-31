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

#### gside 多档位仲裁、指定库与跨种冲突门控 {#gside-multi-tier-arbitration}

在 bacmap 中调用 `gside` 运行多个鉴定档位有两种模式，均支持按档位显式指定数据库（`species_db`）：

1. **多档并发仲裁（`species_mode` 使用 `+` 组合或 `all`）**：除单档位（`marker`/`ani`/`mash`/`sourmash`/`gtdbtk`）外，支持自由组合多个档位并发仲裁（如 `marker+ani`、`marker+ani+sourmash`；`all` 不可再与 `+` 拼接）。`gside` 在内部按**“层级优先 > 置信度优先”**确定唯一胜出结论（不是简单多数投票）：
   - **层级权重**：`gtdbtk (3)`（系统发育）> `ani / mash / sourmash (2)`（全基因组 ANI / k-mer）> `marker (1)`（靶基因规则）；
   - **同层裁决**：同一层级内按 `high (2) > medium (1) > low (0)` 比较；分数相同时先完成者优先（`ani → mash → sourmash`）；
   - **缺库/失败跳过**：返回 `error` 或 `Unknown` 的档位不参与竞争；
   - **一致性与多档位证据呈现**：胜出档位（`basis`）、一致档位（`supporting`）、一致比例（`agreement`，如 `"2/3"`）、范围（`scope`）、指定库（`species_dbs`）以及逐档位对照结果（`tier_results`）会提升写入 `species_id.json` / `summary.json`，并在 Web 样本详情页与离线 HTML 完整报告（`#species-evidence`）中展示对照表与升档轨迹；完整原始输出保留在 `gside_raw`；
   - **三档分歧处置策略（`conflict_level`）**：
     - **`none`（一致或属级细化）**：单档或全部有效档位一致（如 `marker` 判 `Salmonella` 属、`ani` 细化为 `Salmonella_enterica` 属正常细化），正常放行；
     - **`complex`（近缘复合群歧义）**：当分歧全部落在 `gside` 内置的 9 个近缘复合群内（如 *E. coli* / *Shigella*、*Bacillus cereus* 群、*C. botulinum* 复合群、*E. faecium*/*E. lactis*、*B. pseudomallei*/*B. mallei*、*V. cholerae*/*V. paracholerae*、*A. hydrophila*/*A. oralensis*、*L. pneumophila* 群、*H. influenzae* 群）时，`scope` 升级为 `"complex"`；**允许继续进入下游分型**（如 `gspec` 的 `ipaH`/`eco_dec`/`shi_sero` 进一步确证），并在 Web 与完整报告中给出黄色「近缘复合群歧义」提示与候选解释（`alternatives` / `ambiguity_reason`）；
     - **`hard_conflict`（跨种/跨属硬冲突）**：当不同有效档位给出不属于同一复合群的不同物种（高度提示混菌、外源污染或低质量装配）时，bacmap 发射 `species.conflict`（D2）实时预警事件（Web LIVE WIRE 红色提示），Web 与完整报告亮起红色「多法物种冲突」横幅，`DeterministicVerifier` 将 `species` 项判为失败并置 `needs_human_review=true`，且**自动阻断进入 SKA2 SNV 溯源比对与本地特征库（baseline `curate`）发布**；
   - **NCBI 译名优先**：当模式包含 `gtdbtk`/`all` 且提供了 `--gtdbtk-ncbi-metadata` 时，`gside_species.py` 优先采用 `methods.gtdbtk.result.ncbi_species` 作为上报物种，否则回退 `verdict.species`。
2. **自动升档（`species_escalation: true`）**：从 `species_mode` 出发（单档或 `+` 组合均可），沿 `marker → ani → mash → sourmash → gtdbtk → all` 依次执行，上限为 `species_mode_max`；**只要当前档位成功给出可识别物种即立刻停止（first-hit stop）**，不再运行更重的后续档位。只有当前档位返回 `Unknown` / 占位值 / 缺库报错时才会自动升到下一档，所有尝试过程按顺序记入 `attempts` 并展示在详情页与报告中。
3. **显式指定 gside 数据库（`species_db`）**：支持在流程编排（`species` 节点）、Web 提交抽屉（「鉴定与验证」）、CLI（可重复 `--species-db` 或逗号分隔）或 `config.yaml`（字符串或 YAML 列表）中显式指定 `[LAYER:]NAME_OR_PATH` 选择器（如 `marker:cpin`、`ani:default`、`sourmash:/data/gtdb-k31.rocksdb`）。适配器仅向对应激活档位转发匹配层的 `-d` 参数，留空则沿用各档默认库。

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
bacmap task submit --type analyze --samples SAM-TYP-001 --species-mode marker+ani --species-db marker:cpin --species-db ani:default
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
3600 s；验证包装器外层规则允许 7200 s（gside 0.2.7 内部 CheckM2 600 s、GTDB-Tk 3600 s）。
任务引擎在任务启动时按实时 CPU 负载与可用内存重新计算主机感知资源方案（`resource_profile`）；
任务运行中不支持动态修改 Snakemake 作业的线程/内存（Snakemake 资源声明是调度估计而非 cgroup
硬限制，`gside validate` 也没有运行中调参通道）——需要重新提交任务，或在启动前调整部署配置。

### 基因组 CheckM2 质控门（红/黄/绿三档） {#checkm2-genome-qc-gate}

提交已组装 FASTA（`--fasta-dir` 或已登记组装体）或由二代/三代/混合测序数据组装生成
`{sample}/assembly/{sample}.fasta` 后，**只要本机已安装 `checkm2` 并配置 `CHECKM2DB`（或
`CHECKM2_DB`）**，`analyze` 引擎会自动在下游分型前先执行一次 CheckM2 基因组完整度与外源污染检测
（Stage 0 预门控）；本机未安装 `checkm2` 时自动降级为 `unchecked`（未检测），不阻断主流程。

阈值可在 `workflows/bacmap/config/config.yaml`（或 `config.local.yaml`）的 `genome_qc` 段配置，
默认遵循细菌基因组 MIMAG 三档标准：

| 档位 | 状态标识 | 默认阈值 | 行为与下游权限 |
|---|---|---|---|
| 绿色（通过） | `green` | 完整度 ≥ 95.0% 且污染度 ≤ 10.0% | 正常进入全部下游分析与监控 |
| 黄色（存在风险） | `yellow` | 完整度 90.0–95.0% 或污染度 10.0–20.0% | 写入 `genome_qc.alert` 警告事件并在 Web/报告展示黄色风险标记，允许继续分析（SKA2 增量 SNV 溯源门仍保持更严格的污染度 ≤ 10.0%） |
| 红色（质控未通过） | `red` | 完整度 < 90.0% 或污染度 > 20.0% | 写入红色告警，**禁止纳入后续所有下游分析**：同次运行仅输出轻量组装统计与质控阻断报告（不运行物种鉴定、MLST、耐药/毒力/质粒、cgMLST、SNP、重组、注释与 SKA2）；后续 `reanalyze`、`curate` 基线、SNV 溯源监控、跨实验室 `trace export`、Research 队列/通用分析与热点监控全部自动拦截或排除 |
| 未检测 | `unchecked` | 本机未安装 `checkm2`/`CHECKM2DB` | 优雅跳过，不影响既有分析流程 |

Web 控制台「样本」列表支持按 `qc_status` 筛选与排序（API：`GET /api/v1/samples?qc_status=red|yellow|green|unchecked&sort=qc_status`），样本详情页与离线 HTML 报告展示三色状态徽章、完整度/污染度数值及阻断/风险提示横幅，首页 LIVE WIRE 实时展示 `genome_qc.alert` 告警条目。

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

物种特异的分子血清型、毒素与分型库由注册表按物种自动路由（例如沙门菌/邦戈尔沙门菌
`sen_sero`、致泻性大肠 `eco_dec/ecoh`、志贺菌 `shi_sero`、副溶血弧菌
`vpa_ok/vpa_vf/vpa_pai`、霍乱弧菌 `vch_oagc/vch_vf`、空肠弯曲菌
`cje_penner/cam_vf`、结肠弯曲菌 `cam_vf`、鲍曼 `aba_ok`、肺炎克雷伯 `kpn_ok`、
产酸克雷伯 `kox_ok`、单增李斯特
`lmo_sero`、肺炎链球菌 `spn_sero`、脑膜炎奈瑟菌 `nme_sero`、铜绿假单胞菌
`pau_sero`、无乳链球菌 `sag_sero`、嗜肺军团菌 `lpn_sero/lpn_vf`、A 群链球菌
`spy_emm`、金黄色葡萄球菌 `sau_ent/sau_spa`、艰难梭菌 `cdi_vf`）。内置库可运行
`gspec db setup --all` 一键离线初始化；其余库不下载就不会硬跑，预检会列出缺失库和
`gspec db fetch -d <库>` 安装命令，绝不隐式下载。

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

### 步骤省略与工具参数覆盖（AI 计划 / CLI / API） {#flexible-step-omission-and-tool-params}

单次 `analyze` 任务无需改动全局流程模板或 `config.yaml`，即可按用户输入前提做**逐任务步骤省略**与**白名单工具参数覆盖**（AI 对话/MCP 通过 `bacmap_create_plan` 生成计划卡片，仍由人工核对确认；CLI/API 也可直接传入）：

- **`skip_steps`**：从当前流程模板中临时省略可选模块，例如：
  - `["qc"]`：输入短读已为 clean data 时跳过 `fastp`（及 Kraken2 预筛），原始 `R1`/`R2` 直接进入 `shovill`、`unicycler` 与 `snp_calling`；
  - `["annotation"]`、`["snp"]`（级联省略 `recombination`）、`["checkm2_qc"]`（级联省略 `snv_ska`）、`["cgmlst"]` 等。
  - 核心必选模块（`input_samples`、`assembly`、`species`、`report`）不可跳过。
- **`tool_params`**：严格白名单的外部工具标量覆盖（覆盖模板与 `config.yaml` 默认值，绝不拼接任意 shell 参数）：
  - `fastp`：`qualified_quality_phred`、`length_required`、`detect_adapter_for_pe`、`kraken2_prefilter`；
  - `shovill`：`minlen`、`depth`、`ram`；
  - `flye`：`ont_mode`（`hq` / `corr` / `raw`）、`min_overlap`（默认 `null`/省略，由 Flye 自动选择 `[auto]`；传 `0` 可显式覆盖本地固定值回自动，正整数须在 `1000–10000`）、`genome_size`（如 `"5m"`，省略/空串自动估计）、`iterations`（0–10）、`meta`；
  - `unicycler`：`mode`（`normal` / `bold` / `conservative`）。
- **`input_assumptions`**：记录用户输入前提与调参依据（如 `"输入短读已为 clean data，跳过 fastp"`、`"Nanopore 已过滤 1kb 以下小片段，Flye 使用默认 min-overlap"`），在计划卡片、计划详情页与运行元数据（`.bacmap_pipeline.json` / `.bacmap_request.json`）完整留痕。

```bash
# 输入短读已是 clean data 且 Nanopore 已预过滤：跳过 fastp，Flye 使用默认 auto min-overlap
bacmap task submit --type analyze --fastq-dir /data/hybrid_clean --species ECO \
  --skip-steps qc,annotation \
  --tool-params '{"flye":{"ont_mode":"hq","min_overlap":0},"unicycler":{"mode":"normal"}}' \
  --assumption "输入短读已为 clean data，跳过 fastp" \
  --assumption "Nanopore 已过滤 <1kb，Flye min-overlap 使用默认 auto"
```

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
