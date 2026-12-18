# 数据与身份

bacmap 区分四个层级的身份：

```text
specimen（样本，唯一送检编号，如 A03-SN-001）
   ├── isolate（菌株，每份样本 0..N 株）
   │      └── library（一次测序数据/组装，每株 1..N 份）
   │             └── run（一次分析执行）
   └── library（样本直接测序：mNGS/tNGS，下一大版本）
```

一个菌株可能被测序多次；一份测序数据可能被分析多次。结果绝不会在运行之间混淆，整理基线时
也绝不会把同一个菌株实体重复计数。样本编号由实验室提供，可在登记后通过
`bacmap specimen import` 补录，或用 `bacmap specimen backfill` 把未关联菌株关联到同名样本
（不存在则创建）；旧库自动生成影子样本（`specimen_id = isolate_id`）。

## 1. samples.tsv 表

位置：`$BACMAP_HOME/workflows/bacmap/config/samples.tsv`。

```tsv
sample	species	R1	R2	longread	assembly	isolate	platform	checksum	specimen
SAM-TYP-001	SEN	gs/SAM-TYP-001/SAM-TYP-001_R1.fastq.gz	gs/SAM-TYP-001/SAM-TYP-001_R2.fastq.gz			SAM-TYP-001	ilm	<sha256>	
ASM-STD-001	SEN				gs/ASM-STD-001/ASM-STD-001.fasta	ASM-STD-001	ont	<sha256>	
HZCPE-01__ilm__20261012	VPA	gs/HZCPE-01__ilm__20261012/HZCPE-01__ilm__20261012_R1.fastq.gz	gs/HZCPE-01__ilm__20261012/HZCPE-01__ilm__20261012_R2.fastq.gz			HZCPE-01	ilm	<sha256>	A03-SN-001
HZCPE-01__ont__20261020	VPA	gs/HZCPE-01__ont__20261020/HZCPE-01__ont__20261020_R1.fastq.gz	gs/HZCPE-01__ont__20261020/HZCPE-01__ont__20261020_R2.fastq.gz			HZCPE-01	ont	<sha256>	A03-SN-001
ONT-ONLY-001	VPA			gs/ONT-ONLY-001/ONT-ONLY-001.fastq.gz		ONT-ONLY-001	ont	<sha256>	
HYBRID-001	VPA	gs/HYBRID-001/HYBRID-001_R1.fastq.gz	gs/HYBRID-001/HYBRID-001_R2.fastq.gz	gs/HYBRID-001/HYBRID-001.fastq.gz		HYBRID-001	ont	<sha256>	
```

| 列 | 含义 |
|---|---|
| `sample` | **测序数据 ID**。允许字符：`A-Z a-z 0-9 . _ -`；永远不能是 `.` 或 `..`（列名为管线兼容保留） |
| `species` | 三字母物种码或 gside 标签/名称；属级 `SAL`/`SHI`，种级 `SEN`/`SBO`/`SDY`/`SFL`/`SBY`/`SSO`/`ECO`/`VPA`；尚未鉴定的 reads 用 `UNK` |
| `R1`/`R2` | 成对 FASTQ 路径，相对于 `BACMAP_HOME` 或绝对路径 |
| `longread` | 长读 FASTQ 路径（ONT/PacBio）；单独 → flye，与 `R1`/`R2` 同时存在 → unicycler 混合组装 |
| `assembly` | 组装后的 FASTA 路径；跳过 QC/组装；两者都设置时 reads 优先 |
| `isolate` | 菌株 ID；旧表默认等于测序数据 ID |
| `platform` | 测序平台（`ilm`、`ont`、`pacbio` 等）；未提供时为 `unknown` |
| `checksum` | 输入文件的 SHA-256；由登记流程维护 |
| `specimen` | 样本编号（`A03-SN-001`）；可为空，后续用 `bacmap specimen import` 补录 |

assembly 直入样本没有 reads：`fastp` 等读段级步骤不会进入 DAG。登记单元是**测序数据
（library）**（`samples.tsv` 的 `sample` 列）；代码与旧日志中的 "dataset" 为兼容叫法。志贺菌血清型统一由
gspec `shi_sero` 库对组装 contigs 判定（marker-set 血清型，不需要 reads）。
如果数据目录中的 `shi_sero` 是旧版（缺 `serotype.json`），先备份再重建：

```bash
mv ~/.local/share/gspec/db/shi_sero ~/.local/share/gspec/db/shi_sero.bak
gspec db setup -d shi_sero
```

例如 `26OTH0027` 组装子会得到 `S. flexneri 3a`。

同一菌株实体有多个文库时的命名建议：

```text
<isolate>__<platform>[__<date>]
HZCPE-01__ilm__20261012
HZCPE-01__ont__20261020
```

## 2. 登记路径

### 2.1 目录登记（推荐）

```bash
# Assembled FASTA; species auto-detected with gside unless --species is given
bacmap task submit --type analyze --fasta-dir /data/genomes --species VPA

# Reads：成对的 *_R1/_R2（或 *_1/_2）文件；
# 未配对且中位读长 ≥1 kb 的文件登记为长读
bacmap task submit --type analyze --fastq-dir /data/run42 --species SEN
```

登记是一个任务步骤，而不是直接编辑文件：它会写 `samples.tsv`、登记菌株实体，然后提交分析。
长读输入时，未配对的 FASTQ 进入 `longread` 列；平台（`ont`/`pacbio_hifi`）由探测得出，
可在 `platform` 列覆盖。同时具有 `R1`/`R2` 与 `longread` 的数据集用 unicycler 混合组装。
登记函数会把 `added`、`reused`、`skipped` 和 `detected` 返回给工作流（实际分析的是返回的样本
列表）；CLI 返回提交后的 `task_id`，登记结果可在 `samples.tsv` 中查看。

```json
{
  "samples": ["HZCPE-01__ilm__20261012"],
  "added": 1,
  "reused": 0,
  "skipped": [],
  "detected": {"HZCPE-01__ilm__20261012": "VPA"},
  "samples_tsv": "/home/me/.local/share/bacmap/workflows/bacmap/config/samples.tsv"
}
```

### 2.2 手工添加行

```tsv
sample	species	R1	R2	longread	assembly	isolate	platform	checksum
NEW-001	SEN	gs/NEW-001/NEW-001_R1.fastq.gz	gs/NEW-001/NEW-001_R2.fastq.gz			NEW-001	ilm	
```

手工添加行时可以留空 `checksum`；下一次登记会重新计算它。管线使用相对于 `BACMAP_HOME` 的路径，
与 Snakefile 完全一致。

### 2.3 Web XLSX 登记表

在 Web 控制台「任务」页下载 XLSX 模板（`GET /api/v1/sample-sheet/template.xlsx`），按
`samples.tsv` 列名填写 `samples` 工作表（`sample`、`species`、`R1`、`R2`、`longread`、
`assembly`、`isolate`、`platform`、`specimen`，无需 `checksum`），然后在「提交任务」抽屉
选择并上传该工作簿（`POST /api/v1/sample-sheet/import`，可选 `panel_databases`）。上传会
校验各行（`sample` 唯一、`R1`/`R2` 成对、至少一种输入模态、输入文件存在、≤ 5 MB、≤ 1000 行），
把工作簿保存到 `uploads/sample_sheets/<id>/`，并创建一个携带 `sample_sheet_id` 的 `analyze`
任务。

**上传本身不直接写 `samples.tsv`**：`analyze` 任务首个工作流步骤（`_step_register_inputs`）
按与目录登记相同的幂等/冲突规则合并登记行（相同内容复用、允许补空模态、修改已有文件报错），
然后运行标准管线。`species` 接受三字母码、gside 标签/名称或留空（`UNK`）：属级 `SAL`
（沙门菌属）/`SHI`（志贺菌属）；种级 `SEN`（肠道沙门菌）、`SBO`（邦戈尔沙门菌）、
`SDY`/`SFL`/`SBY`/`SSO`（痢疾/福氏/鲍氏/宋内志贺菌；`SBY` 用于消解与邦戈尔沙门菌 `SBO`
冲突），以及 `ECO`、`VPA` 等。当前 gside 标签 `Salmonella_enterica`/`Shigella_flexneri`
分别归一为 `SEN`/`SFL`。路径可写绝对路径（推荐）或相对于 `BACMAP_HOME` 的路径，必须在本机存在；常见中英文表头别名
自动归一，未知列忽略。账号模式下普通 `user` 只能引用归属自己的已有 library、isolate 与
specimen。见 [Web 控制台](interfaces.zh.md)。

## 3. 冲突规则

登记已存在的数据集 ID 时，**只有内容哈希一致**才视为幂等：

```text
dataset_id collision: 'HZCPE-01__ilm__20261012' already registered with different content
(existing path: ...; new path: ...). Rename the file or use a distinct dataset id,
e.g. HZCPE-01__ilm__20261012__<platform>__<yyyymmdd>.
```

具体行为：

- 相同 ID + 相同内容 → 复用，不产生重复行；
- 相同 ID + 不同路径或内容 → 直接报错；绝不会静默分析旧文件；
- 没有 `checksum` 的历史行 → 比较之前会重新计算已记录文件的哈希。

不是合法标识符的数据集 ID 在目录登记时会被跳过并给出原因，因此它无法创建不可读的结果目录。

## 4. 菌株实体、谱系与传代

```bash
bacmap isolate list
bacmap isolate show HZCPE-01
```

菌株实体由 `samples.tsv` 自动创建。命名约定：

```text
EVO-001-P000
EVO-001-P001
EVO-001-P037
```

`EVO-001-P037` 会被解析为谱系 `EVO-001`、传代 `37`。为每一代传代各建一个菌株实体，并在其下关联
一个或多个数据集。`lineage_id` 预留给传代之间的关联；当前版本会解析它，但尚未提供跨谱系的 API。

`curate` 按菌株实体分组，每个菌株实体只纳入一个代表性运行。默认取最新一次分析；也可以显式覆盖：

```json
{"pathogen": "VPA", "representative_dataset": {"EVO-001-P037": "EVO-001-P037__ont__20261020"}}
```

候选基线会记录 `representative_runs` 与 `superseded`，因此多数据集菌株在基线发布中不会被重复计数。

## 5. 记录：元数据、化验结果与知识库

记录是**任务**，不是直接写入。它们可审计，可从 CLI/Web/MCP（local-trusted）提交，且绝不绕过引擎。

### 元数据

```bash
bacmap record metadata --strain-id HZCPE-01 \
  --field isolation_date=2026-10-12 \
  --field province=Guangdong \
  --field city=Shenzhen \
  --field sample_source=food
```

允许的字段包括 `isolation_date`、`collection_date`、`province`、`city`、`district`、
`sample_source`、`sample_type`、`food_category`、`food_name`、`outbreak_id`，以及实验室/患者
字段（D4）。未知键会被拒绝。`sample_id` 默认等于 `strain_id`。

### 化验结果

```bash
bacmap record lab --strain-id HZCPE-01 --category mic \
  --test-name meropenem --result 0.25 --unit mg/L \
  --interpretation S --method broth_microdilution --lab "Provincial CDC"
```

用 `bio_query_lab_results`（local-trusted）或 Records 页面查询它们。


### 批量导入湿实验（XLSX / CSV / TSV，四层）

逐条 `record metadata` / `record lab` 适合少量补录；整批湿实验表用：

```bash
bacmap record import wetlab.xlsx --dry-run
bacmap record import wetlab.xlsx
```

控制台 **数据导入** 页也支持上传：`user` 上传后生成 `pending_review` 提案，
`analyst`/`researcher`/`admin` 审核通过才提交 record 任务；提交人不能审核自己的提案
（admin 可显式强制）。上传文件只在本机 `imports/<job_id>/` 保存。

普通用户修改/删除已有数据、或新建样本/菌株时，会生成与文件导入相同的审核
提案（`/api/v1/wetlab/proposals`）：提交人不能自审，审核通过后才写入；审核时
会检查目标是否在提案期间被修改。审核通过后，无主数据自动归到提交人名下。
上传/修改提案的本机文件与记录可用 `bacmap imports list|prune` 管理保留期。

样本/菌株详情页现在可以直接管理湿实验数据（仅 `analyst`/`researcher`/`admin`，写入仍经
`record` 任务）：编辑或清空 specimen / isolate 字段、编辑或删除 library 附加
元数据、为 isolate 或 specimen 新增/修改/删除化验结果，以及在样本页关联菌株/
测序数据。保存会等待 record 任务结束后刷新详情；普通 `user` 仍只能上传提案，
不能直接改库。

预览面板的 **AI 映射建议** 是只读顾问：它指出未识别列可能对应的字段、需要
保留为自定义 `extra` 的列，以及隐私/日期/单位等风险，但**不会**改文件、
写业务表或生成 GOM ID。数据级别按配置收紧：云端点只能看到列名与聚合统计；
本地/局域网端点在 `ai_max_data_class >= D4` 时才附带最多 3 行截断样例值。

工作簿可包含四个工作表（名称可用中文或英文，也可显式指定）：

```text
specimen / 样本信息 / 患者信息
样本编号      患者姓名   采样日期     样本来源
A03-SN-001    张三      2026-10-01   food

isolate / 湿实验 / 菌株信息
菌株编号      分离日期     省份   自定义字段A
HZCPE-01     2026-10-12  广东   value

library / 测序数据
测序数据编号   平台       测序日期
HZCPE-01__ilm illumina  2026-10-03

lab / 化验 / 药敏
测序数据编号      类别   检验项目     结果    单位   判读
HZCPE-01__ilm   mic    meropenem   0.25    mg/L   S
```

- **样本级**（`specimen`）：患者、采样、来源等信息挂 `specimen`；键为
  `specimen_id`/`样本编号`。数据列不做白名单，原列名/值进入样本元数据 JSON。
- **菌株级**（`isolate`）：分离日期、来源、传代等挂 `isolate`；键为
  `isolate_id`/`菌株编号`。支持 `METADATA_FIELDS` 与常用中文别名，未知列进 `extra`。
- **测序数据级**（`library`）：平台、run、日期等挂 `library_id`（samples.tsv 的
  `sample` 列）；WGS 自动关联 isolate/specimen，mNGS 只关联 specimen。
  一个菌株可以有多份测序数据。
- **化验结果**（`lab`）：长表，一行一个项目；默认挂菌株，`--lab-subject specimen`
  可挂样本（如 mNGS 结果）。必填 `category`/`test_name`/`result`。
- 菌株/测序数据键也接受 library 或样本编号，按 samples.tsv/身份表解析；一个样本
  多个菌株时拒绝并要求改用菌株/测序数据编号。
- 一个文件提交一个 `record` 任务（`kind=batch`），任务层统一写入并审计；
  任一行缺键/缺必填字段/匹配不到身份会整体拒绝并列出 `sheet:行号`。
- CSV/TSV 用单表，按表头自动判断目标；XLSX 可用
  `--specimen-sheet` / `--isolate-sheet` / `--library-sheet` / `--lab-sheet`
  显式指定（`--metadata-sheet` 是 `--isolate-sheet` 的兼容别名）。
- 导入不会创建新的样本/菌株/测序数据；湿实验必须对应已登记实体。

### 知识库

```bash
bacmap record knowledge-import --title "V. parahaemolyticus O3:K6 outbreak" \
  --authors "Zhang et al." --year 2024 --identifier PMID:12345678 \
  --content "cgMLST cluster ..." --entry-kind literature

bacmap record knowledge-approve 7
```

导入的条目先暂存（`approved_by IS NULL`）。只有已审核条目才可被引用；审核只记录一次，无法被覆盖。
write 任务的引用门会消费已审核的 PMID 与 DOI。

## 6. 外部数据集（mine 输入）

`mine` 任务可以读取本地文件/目录而不复制它们。引擎会：

1. 解析路径、遍历目录、计算每个文件的 SHA-256 与清单哈希；
2. 按清单哈希对相同内容去重；
3. 在 `gom.sqlite`（`datasets` 表）中登记该数据集，连同数据分级、来源路径以及
   dev/inode/mtime；
4. 将其只读挂载进沙箱（`/input/<dataset_id>`）。

`mine` 只有作为经人确认的计划的一部分才会被接受；没有 CLI 快捷方式：

```json
{"tasks": [{
  "task_type": "mine",
  "objective": "summarise the supplied TSV files",
  "script": "import json,pathlib; ...",
  "input_paths": ["/data/run42/analysis"],
  "input_data_class": "D3"
}]}
```

工作区的 `context.json` 把数据集 ID 映射到沙箱内路径：

```json
{"datasets": {"ds-0123456789abcdef": "/input/ds-0123456789abcdef"}}
```

校验完整性：

```bash
# MCP / tool call (local-trusted)
bio_inspect_dataset {"dataset_id": "ds-0123456789abcdef", "verify": true}
```

原始文件必须留在原处；零拷贝登记记录的是它的身份，而不是副本。源文件被移动/删除后，校验时会变成
`missing`。

## 7. 身份出现在哪里

| 产物 | 身份 |
|---|---|
| `samples.tsv` | 数据集 ID 与菌株实体 |
| `results/runs/<task_id>/<dataset>/` | 某个数据集的一次执行 |
| `analysis_runs.strain_ids` | 该次运行中分析的数据集 ID |
| GOM `ANALYSIS` 对象 | `analysis:<dataset>:<run_id>` |
| 菌株索引 | 每个数据集一行（最新分析胜出） |
| 基线发布 | 每个菌株实体代表一行 |
| `approvals` / 事件 | 任务/计划 + 人工操作者 |

正是这种分离，使得“同一个菌株被测序两次”不会覆盖结果，也使得基线能把该菌株只计一次。
