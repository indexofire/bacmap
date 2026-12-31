# 快速开始

本页带你从一台裸 Linux 工作站走到完成验证的 bacmap 安装与第一次分析。它也说明了在真正处理
样本之前所需的最低配置。

## 1. 环境要求

### 硬件配置（PLAN #10）

| 档位 | CPU | 内存 | 磁盘 | 适用 |
|---|---|---|---|---|
| 最低 | 8 核 | 16 GB | 100 GB | 基础分析，无 GTDB-Tk、无本地 LLM |
| 工作站 | 16 核 | 64 GB | 300 GB | 完整流程 + 本地 LLM（量化模型） |
| 服务器 | 64 核 | 256 GB | 1 TB | GTDB-Tk full-tree、大批量处理 |

### 本地 LLM（可选）

| 方案 | GPU | 内存 | 说明 |
|---|---|---|---|
| 入门 | RTX 5060 Ti 16 GB | 64 GB | 经 Strata 跑量化 DeepSeek/Qwen 模型 |
| 双机 | 2× DGX Spark | — | DeepSeek mini + 独立 x86_64 生信服务器 |

> **注意**：生信工具在 ARM 架构可能存在构建问题——bacmap 服务器建议用 x86_64。
> GPU 服务器可独立运行 LLM 推理（config.toml 中 `[llm.endpoints]` 设
> `location = "lan"`）。LLM 与管线同机时，设 `[llm.resources] co_located = true`，
> bacmap 会在管线重步骤时自动为 LLM 预留计算核。

### 软件

| 项目 | 推荐配置 | 原因 |
|---|---|---|
| 操作系统 | Linux x86_64 | 生信工具链为 Linux 原生 |
| 内存 | 64 GB | 本地 LLM（约 45 GB）与管线可同机共享；仅做确定性分析时 16 GB 即可 |
| 磁盘 | 50 GB+ | CARD/VFDB/MLST 方案与 cgMLST 方案体积较大 |
| 网络 | 仅安装时需要 | 运行时分析不得需要外联连接（ADR-16） |
| 沙箱 | Apptainer 或 Podman | `mine` 任务与外部数据访问必需 |

如果你不运行本地 LLM，所有确定性功能仍可正常工作。只有可选的任务内解读/网关路径会降级（C3）。

## 2. 安装

### 一键安装（Linux/macOS）

```bash
curl -fsSL https://bacmap.dev/install.sh | bash
```

安装器是交互式的（English / 中文），先问语言再问安装模式：

| 模式 | 得到什么 |
|---|---|
| **Workstation（工作站）** | 单人使用；生成个人访问密钥（`bacmap personal init`），控制台绑回环地址 |
| **Lab（实验室）** | 多用户与角色；创建管理员账号（`BACMAP_WEB_AUTH=accounts`） |
| **Headless（纯 MCP）** | 只提供 MCP 服务，不装控制台、不设登录 |

之后自动安装 pixi（若缺）、获取**最新发布 tag**（有 git 时按 tag 克隆，否则下载对应
tag 的源码归档；只有找不到 tag 时才回退 `main`）、带实时进度运行 `pixi install`、写
`~/.config/bacmap/config.toml`、在 `~/.local/bin` 生成 `bacmap` / `bacmap-web` 入口、
可选安装 systemd 用户服务、启动控制台并运行 `bacmap doctor`。全部装在 `$HOME` 下
（不需要 root），重复运行等于就地升级到最新 tag。控制台默认只绑回环；非回环绑定必须
使用 **lab 模式（本地账号）**，并建议放在 TLS 反向代理/防火墙之后。

硬性前提只有 `curl`（没有 `git` 时还需要 `tar`）。推荐安装 `git`：`bacmap update`
按发布 tag 升级，因此需要 git 代码目录；归档安装通过重新运行本安装器升级。默认安装
目录是 `~/.bacmap`。

常用参数（都可省略）：

```bash
# 全自动，适合脚本/无人值守
curl -fsSL https://bacmap.dev/install.sh | bash -s -- --yes --mode lab --lang zh

--lang en|zh          界面语言
--mode workstation|lab|mcp
--dir PATH            安装目录（默认 ~/.bacmap）
--port N / --bind ADDR
--skip-deps           不执行 pixi install（快速冒烟安装）
--db-profile P        skip | core | standard | full（交互模式会询问）
--typing-species L    预装 MLST/cgMLST 的物种码/名称（默认常见病原）
--typing-mode M       mlst | cgmlst | both | none（默认 both）
--with-db             旧别名，等同 --db-profile full
--skip-db             等同 --db-profile skip
--with-taxonomy | --no-taxonomy  安装/跳过 CheckM2 + GTDB-Tk（taxonomy 环境；--yes 默认跳过）
--with-systemd | --no-systemd | --no-start
--dry-run             只打印计划，不做任何改动
--uninstall           停止控制台并移除命令入口/服务（数据保留）
```

无人值守时：`BACMAP_ADMIN_PASSWORD` 提供 lab 模式的管理员密码（未提供则随机生成并打印）；
`BACMAP_SKIP_DOCTOR=1` 跳过最后的健康检查。

数据库下载是可选步骤。交互安装不再只问“是/否”，而是让用户选择用途档位：

| 方案 | 内容 | 大约磁盘 |
|---|---|---|
| `skip` | 不下载，立即启动 | 0 |
| `core` | GSpec CARD/VFDB/PlasmidFinder + AMRFinderPlus | 2–5 GB |
| `standard` | 核心 + 所选物种的 MLST/cgMLST + Bakta light | 15–30 GB |
| `full` | 标准 + eggNOG-mapper | 40 GB 以上 |

选择 `standard`/`full` 时还会询问要预装哪些物种的分型方案（例如 `SEN,ECO,VPA`；
支持 `all`/`none`），并选择只装 MLST（体积小，给出 ST）、只装 cgMLST（用于聚类/MST）、
两者都装或都不装。提示中会列出常用物种码。下载可中断重试，也可以以后补装：

```bash
pixi run python scripts/setup_databases.py --profile core
pixi run python scripts/setup_databases.py --profile standard --species SEN,ECO
pixi run python scripts/setup_databases.py --profile full --species all
```

安装器调用同一个脚本；脚本会先打印每条命令，失败时保留已有数据库。`--dry-run`
只展示计划、不下载。要在服务器上开放控制台，使用 `--mode lab --bind 0.0.0.0`；外网用户必须走 accounts
模式，安装器会提示仅 HTTP 不加密。非回环绑定时 `BACMAP_WEB_ALLOWED_HOSTS` 设为 `*`
（因为鉴权已启用）；知道域名/IP 后可收紧。

环境变量：`BACMAP_INSTALL_DIR`、
`BACMAP_PORT`、`BACMAP_REPO_URL`、`BACMAP_TARBALL_URL`、`BACMAP_INSTALL_LANG`、
`BACMAP_INSTALL_MODE`、`BACMAP_TYPING_SPECIES`、`BACMAP_TYPING_MODE`。

<details>
<summary>CI 用的非交互脚本（无界面、不装控制台）</summary>

```bash
curl -fsSL https://raw.githubusercontent.com/indexofire/bacmap/main/scripts/setup.sh | bash
```

`scripts/setup.sh` 是原来的极简安装脚本：检查依赖 + 克隆 + `pixi install` + `bacmap doctor`，
不提问。交互式安装请用上面的 `install.sh`。
</details>

<details>
<summary>手动安装（分步）</summary>

```bash
git clone https://github.com/indexofire/bacmap && cd bacmap
pixi install --all    # 安装所有环境：Python 3.12 + Snakemake 9 + 工具
pixi shell            # 激活环境
bacmap --version      # 0.1.13
pixi run python scripts/setup_databases.py --profile standard --species SEN,ECO
```

`pixi install` 提供的内容：

- **Snakemake 与工具链**：fastp、shovill、flye、unicycler、bwa、minimap2、samtools、
  bcftools、blast、bedtools、iqtree、**ska2**（增量 SNV 监测与模式 A 跨实验室溯源）、
  **bakta**、**eggnog-mapper**、**QUAST** 等（见 `pixi.toml`）。
- **常用分析工具**（ADR-20）：`gside`（物种鉴定）、`gspec`（基因筛查/分型）、
  `gmlst`（MLST/cgMLST/MST）。
- **可选 mNGS**：`gmeta` 0.1.2（宏基因组分析与监测报告）已作为依赖安装，但未接入
  默认细菌分离株管线。
- **AMR 筛查**使用 gspec 的 `card`/`vfdb`/`plasmidfinder`，以及 NCBI
  **AMRFinderPlus**（基因 + 点突变）。AMRFinderPlus 4.2.7+ 同时是 Bakta 内部
  AMR 专家系统依赖；gspec `ncbi` 数据库提供同一 Reference Gene Catalog 的存在性
  筛查（不含点突变）。不再需要 `abricate`。
- **分析数据库**不随 `pixi install` 下载：GSpec 核心筛查库、AMRFinderPlus、
  所选物种的 MLST/cgMLST、Bakta light ≈4 GB、eggNOG-mapper 数十 GB。请用
  `pixi run python scripts/setup_databases.py --profile core`（或 `standard`/`full`）；
  可用 `BACMAP_BAKTA_DB` / `BACMAP_EGGNOG_DATA_DIR` 覆盖注释路径。不需要注释时设置
  `BACMAP_ANNOTATION_ENABLED=0`（管线写 `disabled` 占位，绝不伪造注释结果）。
- **eggNOG 速度调优**（批量运行）：默认 `fast` 且关闭迭代搜索。同株同线程实测
  （4.5k 蛋白 / 12 线程）：`fast` 99 s，`mid-sensitive` 3,151 s（约 32 倍）；
  注释量 4,290 vs 4,342（−1.2%），共有条目的 COG 类别一致率 100%。需要更高
  灵敏度时在工作流 `config.yaml` 设 `tools.annotation.eggnog.sensmode:
  "mid-sensitive"` 或 `"sensitive"`（后者配合 `iterate: true` 最慢，仅按需）。
  连续分析多株时 `usemem: true` 让 diamond 库常驻内存（需 ~10 GB 空闲内存）。
- **独立的 `recomb` 环境**，内含 Gubbins，用于可选的重组检测。因为其与
  IQ-TREE 版本锁定与主管线冲突；请用 `pixi run -e recomb …` 运行。
- **独立的 `taxonomy` 环境**，内含 **CheckM2** 与 **GTDB-Tk**，用于可选的组装质量/分类验证
  （`gside validate`）。该环境不继承 `default`，因此 CheckM2 的 TensorFlow 依赖栈不会进入主环境
  的 SPAdes/setuptools 求解。安装：`pixi install -e taxonomy`（或 `pixi install --all`）；运行：
  `pixi run -e taxonomy gside validate <contigs.fasta> -o <out_dir> --threads N`。交互安装会询问
  是否安装（默认否）；选择“是”后安装 `taxonomy` 环境并打印数据库下载提示。非交互运行默认跳过，
  除非传入 `--with-taxonomy`（或 `--all-envs`）。若要在默认环境调用 `gside` 做验证，可设置
  `GSIDE_PIXI_BIN=$PWD/.pixi/envs/taxonomy/bin`。
- **trycycler 不随默认环境安装**：其 conda 包要求 Python <3.11，而 bacmap 运行在
  3.12；高级 `platform=trycycler` 路径需另行提供 `trycycler` 可执行文件。

开发环境是独立的：

```bash
pixi install -e dev
pixi run -e dev test        # pytest（当前基线：3603 passed）
pixi run -e dev lint        # ruff
pixi run -e dev typecheck   # mypy
pixi run -e dev contracts   # import-linter 依赖契约
pixi run -e dev docs-build  # mkdocs（双语）
```

> 运行 pytest/ruff 时务必带 `-e dev`。不带它时 pixi 会解析到系统 Python，收集阶段报
> `No module named 'dbos'`——这是环境用错，不是代码坏了。

### 2.1 配置模板与配置位置

仓库根目录提供 `config.example.toml`（TOML，不是 YAML）。最简单的初始化方式：

```bash
bacmap config init          # 写入 $BACMAP_HOME/config.toml
bacmap config init --user   # 写入 ~/.config/bacmap/config.toml
bacmap config init --project # 写入当前源码检出 config.toml（已被 .gitignore 忽略）
```

pixi/源码检出中，项目本地配置不会被自动发现，需显式指定：

```bash
cp config.example.toml config.toml
export BACMAP_CONFIG="$PWD/config.toml"
```

pip/conda 安装时推荐：

```bash
bacmap config init --user
# ~/.config/bacmap/config.toml
```

读取顺序与细节见[配置](configuration.zh.md)。

### 2.1 独立 conda 环境与智能体环境的关系

pixi 环境本质上就是一个项目本地的 conda 环境（`.pixi/envs/default`）。当前官方支持且经过
测试的安装方式是 pixi；后续 bacmap 发布 conda 包后，目标安装方式是：

```bash
conda create -n bacmap -c conda-forge -c bioconda bacmap
conda activate bacmap
bacmap doctor
```

在此之前不建议手工拼一个 conda 环境：生信工具的版本、PyPI 依赖和原生依赖由
`pixi.toml` 锁定，手工复现容易漏项。

无论 bacmap 用 pixi 还是 conda，**Hermes / Pi / DSH 都不需要与 bacmap 共用环境**：

```text
Hermes / Pi / DSH（自己的安装环境）
        │ MCP stdio 或 HTTP
        ▼
bacmap（pixi/conda 环境，含 Snakemake 与生信工具）
        ▼
gside / gspec / gmlst / samtools / blast / ...
```

stdio 连接独立 conda 环境时推荐：

```yaml
command: conda
args: ["run", "--no-capture-output", "-n", "bacmap", "bacmap", "start", "mcp"]
```

`--no-capture-output` 保证 MCP stdio 不被 conda 缓冲。完整客户端配置见
[智能体与计划](../guide/agent-plans.zh.md)。

</details>

### 升级

```bash
bacmap update --list      # 列可用发布 tag
bacmap update --check     # 只读报告：当前 tag / 生信工具版本漂移 / 依赖与迁移
bacmap update             # 切到最新发布 tag + 同步 pixi 环境（含 gmlst/gside/gspec）+ 迁移数据库 + 重启
bacmap update --sync-deps # 强制按 pixi.toml/pixi.lock 同步所有已安装 pixi 环境
```

## 3. 数据根目录与首次体检

bacmap 把所有内容存放在 `BACMAP_HOME`（默认 `~/.local/share/bacmap`）之下：

```text
$BACMAP_HOME/
├── config.toml              # 可选；缺省时使用默认值
├── data/                    # 元数据、实验室结果、知识库、参考数据
├── results/
│   └── runs/<task_id>/<sample>/...   # 每次执行的物理输出
├── workflows/bacmap/        # 部署的 Snakemake 工作流 + config/samples.tsv
├── workflow_state/          # .snakemake 日志/状态
├── gs/<sample>/             # 约定的原始数据布局
├── workspaces/<task_id>/    # mine 任务工作区
├── runs/                    # 运行清单（证据链）
├── tasks.sqlite             # 任务/计划/事件表
├── dbos.sqlite              # DBOS 工作流检查点
├── runs.sqlite              # 不可变的运行记录
├── gom.sqlite               # GOM 对象、数据集、菌株索引
├── baseline.sqlite          # 基线候选/发布
└── refs/                    # 外部数据库 + manifest.json
```

```bash
export BACMAP_HOME="$HOME/.local/share/bacmap"   # 可选：覆盖默认值
bacmap doctor                                    # 人类可读
bacmap doctor --json                             # 机器可读
```

`doctor` 检查可写性、任务数据库结构版本、沙箱后端、LLM 端点、可用磁盘与外部工具。
它只在 `fail` 项时返回 `1`；警告不会让命令失败。

## 4. 沙箱后端

`mine` 任务在无网络的容器中执行 Python：

```bash
sudo apt-get install podman        # 单工作站的推荐选择
# 或：sudo apt-get install apptainer
which apptainer podman             # 任有其一即可
```

回退顺序为 Apptainer → Podman。两者都未安装时，`mine` 会以明确的 `sandbox unavailable`
消息失败。除非为受控开发显式设置 `BACMAP_ALLOW_UNSANDBOXED=1`，否则拒绝在宿主机直接执行。
Docker 被刻意排除在支持范围之外。

## 5. 参考数据库

cgMLST 方案只需下载一次，并缓存在 pixi 环境中：

```bash
gmlst scheme download senterica_2
gmlst scheme list                       # ✓ = 已缓存
gmlst scheme download ecoli_2
```

重建 pixi 环境会丢失缓存；重建后请重新下载。EnteroBase 对匿名下载有限速，请耐心重试。

SNP / 进化分析参考基因组（NCBI）一次性取回到 `$BACMAP_HOME/data/reference/genomes/`，
并登记到 `refs/manifest.json`：

```bash
pixi run python scripts/fetch_reference_genomes.py            # 全部 SNP 组
pixi run python scripts/fetch_reference_genomes.py --verify   # 先核验 accession
pixi run python scripts/fetch_reference_genomes.py --only salmonella,vpara
```

accession 清单在 `src/bacmap/workflow/config/reference_accessions.yaml`；已存在的文件默认跳过，
`--force` 重取；失败默认不中断，`--strict` 时非零退出。

大型可选数据库（CheckM2、GTDB-Tk）通过环境变量定位。工具本体位于独立的 `taxonomy` 环境
（先执行 `pixi install -e taxonomy`）：

```bash
export CHECKM2_DB=/srv/db/checkm2   # bacmap 约定
export CHECKM2DB=/srv/db/checkm2    # gside validate 读取该变量名
export GTDBTK_DATA_PATH=/srv/db/gtdbtk

pixi run -e taxonomy gside validate contigs.fasta -o validation --threads 8
# 输出 validation/validation.json（CheckM2 完整度/污染 + GTDB-Tk 分类）
```

GTDB-Tk 物种结果采用 GTDB 命名；gside 默认已将其物种名转换为 NCBI 分类命名
基准。把 GTDB metadata 表放在
`$BACMAP_HOME/refs/gside/bac120_metadata.tsv.gz`（或用
`BACMAP_GTDBTK_NCBI_METADATA` 覆盖）；当 `species_mode` 或升级阶梯会调用
`gtdbtk`/`all` 时，工作流要求该文件存在并自动传入 `--gtdbtk-ncbi-metadata`。
它提供完整 NCBI 谱系与 `ncbi_species`，bacmap 优先采用其物种结果；缺少文件时
这些模式会快速失败。

在 `$BACMAP_HOME/refs/manifest.json` 中登记外部工具数据库，这样每条运行记录都能写明所用
的确切版本：

```json
{"databases": [
  {"name": "gspec:card", "version": "3.2.6", "checksum": "sha256:..."},
  {"name": "gmlst:senterica_2", "version": "2026-09", "checksum": "sha256:..."}
]}
```

## 6. 首次验证

```bash
bacmap --version
bacmap doctor
bacmap start web &                        # http://127.0.0.1:8800
bacmap start mcp --read-only < /dev/null  # stdio 冒烟测试；应干净退出
```

这些通过后，继续阅读[配置](configuration.zh.md)与[教程](tutorial.zh.md)。若使用外部
智能体，请按[智能体与计划](../guide/agent-plans.zh.md)接入。

## 7. 常见安装问题

| 现象 | 处理 |
|---|---|
| pytest 报 `No module named 'dbos'` | 用 `pixi run -e dev …`，不要用系统 Python |
| `bacmap: command not found` | 运行 `pixi shell`，或使用 `.pixi/envs/default/bin/bacmap` |
| `snakemake: command not found` | 工作流必须在 pixi 环境内运行；激活环境或通过 `bacmap` 运行 |
| `sandbox unavailable` | 安装 Apptainer 或 Podman；没有沙箱时 `mine` 无法运行 |
| 重建后 cgMLST 方案缺失 | 重新运行 `gmlst scheme download <scheme>` |
| `database schema version N is newer` | 你降级了 bacmap；请恢复匹配的备份，而不是用旧代码打开它 |
