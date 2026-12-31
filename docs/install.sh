#!/usr/bin/env bash
# bacmap installer — interactive, bilingual (en / zh), three install modes.
#
#   curl -fsSL https://bacmap.dev/install.sh | bash
#
# Non-interactive use (CI / automation):
#   curl -fsSL https://bacmap.dev/install.sh | bash -s -- --yes --mode lab --lang zh
#
# Everything is installed under $HOME (no root): pixi, a source checkout (git
# clone when git is available, otherwise the GitHub source archive), the pixi
# environment, config, a `bacmap` / `bacmap-web` shim in ~/.local/bin, and
# (optionally) a systemd user unit. Re-running upgrades the checkout in place.
#
# Compatible with bash 3.2 (macOS /bin/bash): no associative arrays, no ${x,,}.

set -euo pipefail

INSTALLER_VERSION="1.4.0"
REPO_URL="${BACMAP_REPO_URL:-https://github.com/indexofire/bacmap.git}"
DEFAULT_TARBALL_URL="https://github.com/indexofire/bacmap/archive/refs/heads/main.tar.gz"
TARBALL_URL="${BACMAP_TARBALL_URL:-}"
TARBALL_URL_OVERRIDE="${BACMAP_TARBALL_URL:-}"
DEFAULT_DIR="${BACMAP_INSTALL_DIR:-$HOME/.bacmap}"
DEFAULT_PORT="${BACMAP_PORT:-8800}"
DEFAULT_BIND="127.0.0.1"
PIXI_URL="https://pixi.sh/install.sh"

# ── state ───────────────────────────────────────────────────────────────────
UI_LANG=""          # en | zh
HAVE_GIT=0          # 1 when git is available (set in preflight)
MODE=""             # workstation | lab | mcp
INSTALL_DIR=""
PORT="$DEFAULT_PORT"
BIND="$DEFAULT_BIND"
ASSUME_YES=0
DRY_RUN=0
SKIP_DEPS=0
SKIP_DB=1
DB_PROFILE=""
TYPING_SPECIES="${BACMAP_TYPING_SPECIES:-default}"
TYPING_MODE="${BACMAP_TYPING_MODE:-both}"
DB_SET=0
NO_START=0
WITH_ALL_ENVS=0
WANT_TAXONOMY=""     # "" = ask (interactive); 1 = install; 0 = skip
TAXONOMY_INSTALLED=0
WANT_SYSTEMD=""     # "" = ask, 1 = yes, 0 = no
ADMIN_USER="admin"
LATEST_TAG=""
BIND_IS_LOOPBACK=1
EXTERNAL_HOST=""
HEALTH_URL=""
UNINSTALL=0
TTY_FD=""           # 3 when prompts can use /dev/tty
LOG_FILE=""

# ── output ──────────────────────────────────────────────────────────────────
if [ -t 1 ] && [ -z "${NO_COLOR:-}" ]; then
    C_RESET=$'\033[0m'; C_DIM=$'\033[2m'; C_BOLD=$'\033[1m'
    C_OK=$'\033[32m'; C_WARN=$'\033[33m'; C_ERR=$'\033[31m'; C_ACC=$'\033[35m'
else
    C_RESET=""; C_DIM=""; C_BOLD=""; C_OK=""; C_WARN=""; C_ERR=""; C_ACC=""
fi

step() { printf '\n%s▸ %s%s\n' "$C_ACC$C_BOLD" "$*" "$C_RESET"; }
info() { printf '  %s\n' "$*"; }
ok()   { printf '  %s✓%s %s\n' "$C_OK" "$C_RESET" "$*"; }
warn() { printf '  %s!%s %s\n' "$C_WARN" "$C_RESET" "$*"; }
die()  { printf '\n%s✗ %s%s\n' "$C_ERR$C_BOLD" "$*" "$C_RESET" >&2; exit 1; }

# ── i18n ────────────────────────────────────────────────────────────────────
# Two plain functions (no associative arrays) so bash 3.2 works.
t_en() {
    case "$1" in
        banner) echo "bacmap installer $INSTALLER_VERSION";;
        intro) echo "Local pathogen genomics — everything runs on this machine, nothing leaves the network.";;
        lang_q) echo "Language / 语言 [en/zh]";;
        mode_q) echo "Install mode";;
        mode_ws) echo "Workstation — one operator, personal access key, web console on loopback";;
        mode_lab) echo "Lab — multiple users with roles, admin account, web console on loopback";;
        mode_mcp) echo "Headless — MCP server only (no web console, no login)";;
        mode_choose) echo "Choose 1-3";;
        where_q) echo "Install directory";;
        port_q) echo "Web console port";;
        bind_q) echo "Bind address (loopback is strongly recommended)";;
        admin_user_q) echo "Admin username";;
        admin_pass_q) echo "Admin password (min 8 chars)";;
        admin_pass2_q) echo "Repeat password";;
        pass_mismatch) echo "Passwords do not match";;
        pass_short) echo "Password must be at least 8 characters";;
        db_plan_step) echo "Database and typing setup";;
        db_intro) echo "Choose what to download now. You can add more later without reinstalling.";;
        db_skip_label) echo "Skip — no downloads (fastest; add later with scripts/setup_databases.py)";;
        db_core_label) echo "Core screening — GSpec CARD/VFDB/PlasmidFinder + AMRFinderPlus (about 2-5 GB)";;
        db_standard_label) echo "Standard — core + MLST/cgMLST schemes for selected species + Bakta light (about 15-30 GB)";;
        db_full_label) echo "Full — standard + eggNOG-mapper functional annotation (40 GB+)";;
        db_choose) echo "Choose 1-4";;
        species_q) echo "Typing species (comma codes: SAL,ECO,VPA,LMO,CJE,KPN,ABA,CDP; or all/none)";;
        species_hint) echo "Start with the pathogens your lab actually reports; more schemes can be added later.";;
        typing_q) echo "Which typing data should be pre-downloaded?";;
        typing_mlst) echo "1) MLST only — small, gives ST sequence types";;
        typing_cgmlst) echo "2) cgMLST only — larger, needed for cluster/MST analysis";;
        typing_both) echo "3) MLST + cgMLST (recommended if you cluster isolates)";;
        typing_none) echo "4) None — download later with scripts/setup_databases.py";;
        typing_choose) echo "Choose 1-4";;
        sum_typing) echo "Typing      : %s (species: %s)";;
        db_profile) echo "Database profile: %s";;
        db_failed) echo "Database setup did not finish; existing data is kept. Retry any failed command shown above.";;
        db_more) echo "Add databases later: pixi run python scripts/setup_databases.py --profile core|standard|full";;
        taxonomy_q) echo "Install CheckM2 + GTDB-Tk for assembly quality/taxonomy validation in the isolated taxonomy environment (several GB)?";;
        taxonomy_label_install) echo "install CheckM2 + GTDB-Tk (taxonomy env)";;
        taxonomy_label_all) echo "install all environments (--all-envs)";;
        taxonomy_label_skip) echo "skip";;
        taxonomy_label_skip_deps) echo "skip (--skip-deps)";;
        taxonomy_step) echo "Installing CheckM2 + GTDB-Tk (taxonomy environment)";;
        taxonomy_progress) echo "still installing the taxonomy environment (CheckM2 + GTDB-Tk)";;
        taxonomy_ok) echo "taxonomy environment ready (CheckM2 + GTDB-Tk)";;
        taxonomy_skip_deps) echo "Taxonomy environment skipped (--skip-deps); install later with: pixi install --manifest-path %s -e taxonomy";;
        taxonomy_db_step) echo "Download CheckM2 and GTDB-Tk databases";;
        taxonomy_db_checkm) echo "CheckM2 database (download once):";;
        taxonomy_db_checkm_env) echo "Then export CHECKM2_DB (bacmap) and CHECKM2DB (gside validate):";;
        taxonomy_db_gtdb) echo "GTDB-Tk reference data (large; download manually with the official instructions):";;
        taxonomy_db_gtdb_env) echo "After extracting it, export GTDBTK_DATA_PATH:";;
        taxonomy_db_validate) echo "After the databases are ready, run validation:";;
        taxonomy_db_docs) echo "Details: https://bacmap.dev/getting-started/installation/ (section 5, Reference databases)";;
        sum_taxonomy) echo "Taxonomy    : installed (taxonomy env: CheckM2 + GTDB-Tk)";;
        systemd_q) echo "Install a systemd user service so the web console starts with your session?";;
        start_q) echo "Start the web console now?";;
        existing_q) echo "Existing installation found at %s. Upgrade in place?";;
        yes_no) echo "[y/N]";;
        confirm_q) echo "Proceed with this plan?";;
        cancelled) echo "Cancelled.";;
        preflight) echo "Preflight checks";;
        os_ok) echo "OS: %s (%s)";;
        os_bad) echo "Unsupported platform: %s (%s). bacmap targets Linux x86_64 (macOS works for the MCP server).";;
        need_cmd) echo "Missing required command: %s";;
        install_hint) echo "Install it first (e.g. sudo apt install %s) and re-run this script.";;
        disk_low) echo "Only %s free on %s; the environment + databases want 30 GB or more.";;
        port_busy) echo "Port %s is already in use; pick another with --port.";;
        pixi_step) echo "Installing pixi (package manager)";;
        pixi_have) echo "pixi already installed: %s";;
        pixi_get) echo "Fetching pixi from pixi.sh";;
        pixi_fail) echo "pixi installation failed. Install it manually (https://pixi.sh) and re-run.";;
        repo_step) echo "Fetching bacmap";;
        repo_clone) echo "Cloning %s into %s";;
        repo_update) echo "Updating existing checkout";;
        repo_tarball) echo "Fetching the source archive (tarball)";;
        repo_tarball_upgrade) echo "Updating the archive install in place (local edits to tracked files are overwritten)";;
        repo_tarball_fail) echo "Source archive download/extract failed; install git (e.g. sudo apt install git) or check the URL.";;
        repo_no_git) echo "A git checkout exists, but git is not installed; using the current tree";;
        repo_ok) echo "Checkout ready at %s";;
        git_missing) echo "git not found: installing from a source archive; 'bacmap update' requires git";;
        legacy_dir) echo "reusing the existing install at %s (the new default is ~/.bacmap)";;
        plan_source) echo "source  : %s";;
        deps_step) echo "Installing the analysis environment (this can take 10-30 minutes)";;
        deps_skip) echo "Skipped (--skip-deps); run 'pixi install' inside %s later";;
        deps_ok) echo "Environment ready";;
        deps_hint) echo "pixi may be quiet while resolving/downloading; progress is logged to %s";;
        deps_progress) echo "still installing the analysis environment (resolve/download/link)";;
        db_progress) echo "still downloading analysis databases";;
        tag_latest) echo "Latest release tag: %s";;
        tag_missing) echo "No release tag found; falling back to the main branch";;
        shim_updated) echo "Updated %s";;
        external_needs_accounts) echo "A non-loopback bind exposes the console; use lab mode (accounts), not personal mode.";;
        switch_lab_q) echo "Switch to lab mode (accounts + roles) for external access?";;
        external_warning) echo "External bind: use a TLS reverse proxy/firewall; Host allowlist is '*' because auth is enabled (tighten BACMAP_WEB_ALLOWED_HOSTS if you know the domain).";;
        sum_db) echo "Databases   : installed";;
        sum_db_profile) echo "Databases   : %s profile (typing species: %s)";;
        sum_db_skip) echo "Databases   : skipped (pixi run python scripts/setup_databases.py)";;
        cfg_step) echo "Writing configuration";;
        cfg_keep) echo "Existing config kept: %s";;
        cfg_new) echo "Created %s";;
        auth_step) echo "Setting up access";;
        personal_new) echo "Personal access key created (log in with it once, then store it safely):";;
        personal_keep) echo "Personal mode already initialised; key unchanged";;
        accounts_new) echo "Admin account created: %s";;
        accounts_have) echo "Accounts already initialised; keeping existing users";;
        secret_new) echo "Session secret written to %s (0600)";;
        shim_step) echo "Installing command shims";;
        shim_ok) echo "Added %s";;
        shim_exists) echo "%s exists and was left untouched";;
        systemd_step) echo "Installing systemd user service";;
        systemd_ok) echo "Enabled %s (starts with your session)";;
        systemd_linger) echo "Tip: 'loginctl enable-linger %s' starts it at boot without login";;
        systemd_skip) echo "Skipped systemd service";;
        start_step) echo "Starting the web console";;
        start_wait) echo "Waiting for %s";;
        start_ok) echo "Web console is up";;
        start_fail) echo "The console did not answer in 30s; check %s";;
        start_skip) echo "Not started (--no-start); use 'bacmap-web -D' later";;
        doctor_step) echo "Health check";;
        db_step) echo "Installing analysis databases";;
        db_skip) echo "Skipped — add later with: pixi run python scripts/setup_databases.py";;
        summary) echo "Done";;
        sum_url) echo "Web console : %s";;
        sum_login) echo "Login       : personal access key (printed above)";;
        sum_login_users) echo "Login       : username/password (admin account created above)";;
        sum_mcp) echo "MCP server  : %s start mcp";;
        sum_cmds) echo "Commands    : bacmap-web start|stop, bacmap doctor, bacmap start mcp";;
        sum_cmds_mcp) echo "Commands    : bacmap start mcp (stdio), bacmap doctor, bacmap --help";;
        sum_upgrade) echo "Upgrade     : bacmap update (or re-run this installer)";;
        sum_upgrade_tarball) echo "Upgrade     : re-run this installer (git not available)";;
        sum_docs) echo "Docs        : https://bacmap.dev/";;
        uninstall_step) echo "Uninstalling";;
        uninstall_stop) echo "Stopping the web console";;
        uninstall_files) echo "Removing shims and service files (data in %s is kept)";;
        uninstall_done) echo "Uninstalled. Delete %s yourself if you also want the checkout and data gone.";;
        plan_head) echo "Plan";;
        dry_run) echo "Dry run: no changes were made.";;
        needs_tty) echo "This installer is interactive, but no terminal is available. Pass flags, e.g.:";;
        help_usage) echo "Usage: install.sh [options]";;
        *) echo "$1";;
    esac
}

t_zh() {
    case "$1" in
        banner) echo "bacmap 安装向导 $INSTALLER_VERSION";;
        intro) echo "本地病原菌基因组分析 —— 全部在本机运行，数据不出本地网络。";;
        lang_q) echo "语言 / Language [en/zh]";;
        mode_q) echo "安装模式";;
        mode_ws) echo "Workstation（工作站）—— 单人使用，个人访问密钥，控制台绑回环地址";;
        mode_lab) echo "Lab（实验室）—— 多用户与角色，创建管理员账号，控制台绑回环地址";;
        mode_mcp) echo "Headless（纯 MCP）—— 只提供 MCP 服务，不装控制台、不设登录";;
        mode_choose) echo "请选择 1-3";;
        where_q) echo "安装目录";;
        port_q) echo "控制台端口";;
        bind_q) echo "绑定地址（强烈建议回环）";;
        admin_user_q) echo "管理员用户名";;
        admin_pass_q) echo "管理员密码（至少 8 位）";;
        admin_pass2_q) echo "再输入一次密码";;
        pass_mismatch) echo "两次密码不一致";;
        pass_short) echo "密码至少 8 位";;
        db_plan_step) echo "数据库与分型设置";;
        db_intro) echo "选择现在下载哪些数据库；以后可随时补装，不必重装。";;
        db_skip_label) echo "跳过 —— 不下载（最快；以后用 scripts/setup_databases.py 补装）";;
        db_core_label) echo "核心筛查 —— GSpec CARD/VFDB/PlasmidFinder + AMRFinderPlus（约 2–5 GB）";;
        db_standard_label) echo "标准 —— 核心 + 所选物种的 MLST/cgMLST + Bakta light（约 15–30 GB）";;
        db_full_label) echo "完整 —— 标准 + eggNOG-mapper 功能注释（40 GB 以上）";;
        db_choose) echo "请选择 1-4";;
        species_q) echo "需要预装分型的物种（逗号码：SAL,ECO,VPA,LMO,CJE,KPN,ABA,CDP；或 all/none）";;
        species_hint) echo "先选实验室实际报告的病原；以后可继续添加 scheme。";;
        typing_q) echo "预装哪些分型数据？";;
        typing_mlst) echo "1) 仅 MLST —— 体积小，给出 ST 型别";;
        typing_cgmlst) echo "2) 仅 cgMLST —— 体积较大，用于聚类/MST";;
        typing_both) echo "3) MLST + cgMLST（需要聚类时推荐）";;
        typing_none) echo "4) 不预装 —— 以后用 scripts/setup_databases.py 补装";;
        typing_choose) echo "请选择 1-4";;
        sum_typing) echo "分型数据    ：%s（物种：%s）";;
        db_profile) echo "数据库方案：%s";;
        db_failed) echo "数据库安装未全部完成；已有数据保留。请按上方失败命令重试。";;
        db_more) echo "以后补装：pixi run python scripts/setup_databases.py --profile core|standard|full";;
        taxonomy_q) echo "是否安装 CheckM2 + GTDB-Tk（用于组装质量/分类验证，独立 taxonomy 环境，约数 GB）？";;
        taxonomy_label_install) echo "安装 CheckM2 + GTDB-Tk（taxonomy 环境）";;
        taxonomy_label_all) echo "安装全部环境（--all-envs）";;
        taxonomy_label_skip) echo "跳过";;
        taxonomy_label_skip_deps) echo "跳过（--skip-deps）";;
        taxonomy_step) echo "安装 CheckM2 + GTDB-Tk（taxonomy 环境）";;
        taxonomy_progress) echo "仍在安装 taxonomy 环境（CheckM2 + GTDB-Tk）";;
        taxonomy_ok) echo "taxonomy 环境已就绪（CheckM2 + GTDB-Tk）";;
        taxonomy_skip_deps) echo "已跳过 taxonomy 环境（--skip-deps）；稍后可执行：pixi install --manifest-path %s -e taxonomy";;
        taxonomy_db_step) echo "下载 CheckM2 与 GTDB-Tk 数据库";;
        taxonomy_db_checkm) echo "CheckM2 数据库（下载一次）：";;
        taxonomy_db_checkm_env) echo "下载后设置两个变量（bacmap 用 CHECKM2_DB，gside validate 用 CHECKM2DB）：";;
        taxonomy_db_gtdb) echo "GTDB-Tk 参考数据库（体积很大；安装器不自动下载，请按官方说明下载解压）：";;
        taxonomy_db_gtdb_env) echo "解压后设置 GTDBTK_DATA_PATH：";;
        taxonomy_db_validate) echo "数据库就绪后可运行验证：";;
        taxonomy_db_docs) echo "详见：https://bacmap.dev/zh/getting-started/installation/（第 5 节 参考数据库）";;
        sum_taxonomy) echo "分类验证    ：已安装（taxonomy 环境：CheckM2 + GTDB-Tk）";;
        systemd_q) echo "安装 systemd 用户服务，让控制台随会话自启？";;
        start_q) echo "现在启动控制台？";;
        existing_q) echo "检测到已有安装：%s，就地升级？";;
        yes_no) echo "[y/N]";;
        confirm_q) echo "按以上方案继续？";;
        cancelled) echo "已取消。";;
        preflight) echo "环境自检";;
        os_ok) echo "系统：%s（%s）";;
        os_bad) echo "不支持的平台：%s（%s）。bacmap 目标平台是 Linux x86_64（macOS 可跑 MCP）。";;
        need_cmd) echo "缺少命令：%s";;
        install_hint) echo "请先安装（例如 sudo apt install %s）后重新运行本脚本。";;
        disk_low) echo "%s 仅剩 %s；环境与数据库建议 30 GB 以上。";;
        port_busy) echo "端口 %s 已被占用，可用 --port 换一个。";;
        pixi_step) echo "安装 pixi（依赖管理器）";;
        pixi_have) echo "已安装 pixi：%s";;
        pixi_get) echo "从 pixi.sh 下载";;
        pixi_fail) echo "pixi 安装失败。请手动安装（https://pixi.sh）后重试。";;
        repo_step) echo "获取 bacmap 代码";;
        repo_clone) echo "克隆 %s 到 %s";;
        repo_update) echo "更新已有代码";;
        repo_tarball) echo "下载源码归档（tarball）";;
        repo_tarball_upgrade) echo "原地更新归档安装（对已跟踪文件的本地修改会被覆盖）";;
        repo_tarball_fail) echo "源码归档下载/解压失败；请安装 git（例如 sudo apt install git）或检查地址";;
        repo_no_git) echo "检测到 git 代码目录，但系统没有 git；继续使用当前代码";;
        repo_ok) echo "代码已就绪：%s";;
        git_missing) echo "未找到 git：改用源码归档安装；bacmap update 需要 git";;
        legacy_dir) echo "复用已有安装：%s（新默认目录是 ~/.bacmap）";;
        plan_source) echo "源码来源：%s";;
        deps_step) echo "安装分析环境（可能需要 10–30 分钟）";;
        deps_skip) echo "已跳过（--skip-deps）；稍后可在 %s 内执行 pixi install";;
        deps_ok) echo "环境就绪";;
        deps_hint) echo "pixi 在解析/下载时可能长时间无输出；进度写入 %s";;
        deps_progress) echo "仍在安装分析环境（解析/下载/链接）";;
        db_progress) echo "仍在下载分析数据库";;
        tag_latest) echo "最新发布 tag：%s";;
        tag_missing) echo "未找到发布 tag，回退到 main 分支";;
        shim_updated) echo "已更新 %s";;
        external_needs_accounts) echo "绑定非回环地址会暴露控制台；请使用 lab 模式（本地账号/角色），不要用 personal 单密钥模式。";;
        switch_lab_q) echo "是否切换为 lab 模式（accounts + 角色）以支持外网访问？";;
        external_warning) echo "外网绑定：请使用 TLS 反向代理/防火墙；鉴权已启用，Host 白名单暂设为 *（知道域名后可收紧 BACMAP_WEB_ALLOWED_HOSTS）。";;
        sum_db) echo "数据库      ：已安装";;
        sum_db_profile) echo "数据库      ：%s 方案（分型物种：%s）";;
        sum_db_skip) echo "数据库      ：未安装（pixi run python scripts/setup_databases.py）";;
        cfg_step) echo "写入配置";;
        cfg_keep) echo "保留已有配置：%s";;
        cfg_new) echo "已创建 %s";;
        auth_step) echo "设置访问方式";;
        personal_new) echo "个人访问密钥已生成（用它登录一次，然后妥善保存）：";;
        personal_keep) echo "个人模式已初始化，密钥未变";;
        accounts_new) echo "管理员账号已创建：%s";;
        accounts_have) echo "账号体系已初始化，保留现有用户";;
        secret_new) echo "会话密钥已写入 %s（0600）";;
        shim_step) echo "安装命令入口";;
        shim_ok) echo "已添加 %s";;
        shim_exists) echo "%s 已存在，未改动";;
        systemd_step) echo "安装 systemd 用户服务";;
        systemd_ok) echo "已启用 %s（随会话启动）";;
        systemd_linger) echo "提示：loginctl enable-linger %s 可开机即启（无需登录）";;
        systemd_skip) echo "已跳过 systemd 服务";;
        start_step) echo "启动控制台";;
        start_wait) echo "正在等待 %s";;
        start_ok) echo "控制台已就绪";;
        start_fail) echo "30 秒内未响应，请查看 %s";;
        start_skip) echo "未启动（--no-start）；稍后可用 bacmap-web -D";;
        doctor_step) echo "健康检查";;
        db_step) echo "安装分析数据库";;
        db_skip) echo "已跳过（稍后可运行 pixi run python scripts/setup_databases.py 补装）";;
        summary) echo "完成";;
        sum_url) echo "控制台      ：%s";;
        sum_login) echo "登录方式    ：个人访问密钥（见上方）";;
        sum_login_users) echo "登录方式    ：用户名 / 密码（上方创建的管理员）";;
        sum_mcp) echo "MCP 服务    ：%s start mcp";;
        sum_cmds) echo "常用命令    ：bacmap-web start|stop、bacmap doctor、bacmap start mcp";;
        sum_cmds_mcp) echo "常用命令    ：bacmap start mcp（stdio）、bacmap doctor、bacmap --help";;
        sum_upgrade) echo "升级        ：bacmap update（或重新运行本脚本）";;
        sum_upgrade_tarball) echo "升级        ：重新运行本安装器（无 git）";;
        sum_docs) echo "文档        ：https://bacmap.dev/zh/";;
        uninstall_step) echo "卸载";;
        uninstall_stop) echo "停止控制台";;
        uninstall_files) echo "移除命令入口与服务文件（%s 内的数据保留）";;
        uninstall_done) echo "已卸载。若连代码与数据一起删，请手动删除 %s。";;
        plan_head) echo "安装方案";;
        dry_run) echo "试运行：未做任何改动。";;
        needs_tty) echo "这是交互式安装器，但当前没有可用终端。请改用参数，例如：";;
        help_usage) echo "用法：install.sh [选项]";;
        *) echo "$1";;
    esac
}

t() { if [ "$UI_LANG" = "zh" ]; then t_zh "$@"; else t_en "$@"; fi; }
tf() { local key=$1; shift; printf "$(t "$key")" "$@"; }

# ── prompting (works with `curl | bash`: stdin is the script, so use /dev/tty)
if [ -t 0 ]; then
    TTY_FD="0"
elif ( exec 3<>/dev/tty ) 2>/dev/null; then
    # probe in a subshell first: opening /dev/tty without a controlling terminal
    # prints "No such device or address" even with stderr redirected
    exec 3<>/dev/tty
    TTY_FD="3"
fi

have_tty() { [ -n "$TTY_FD" ]; }

# ask <prompt> [default] — echoes the answer; returns default when non-interactive.
ask() {
    local prompt="$1" def="${2:-}" ans=""
    if ! have_tty; then printf '%s' "$def"; return 0; fi
    printf '  %s%s ' "$prompt" "$( [ -n "$def" ] && printf '%s' "$C_DIM($def)$C_RESET" )" >&2
    if IFS= read -r ans <&"$TTY_FD"; then :; else ans=""; fi
    printf '%s' "${ans:-$def}"
}

# ask_secret <prompt> — like ask but hidden and without default.
ask_secret() {
    local prompt="$1" ans=""
    have_tty || { printf ''; return 0; }
    printf '  %s ' "$prompt" >&2
    if IFS= read -r -s ans <&"$TTY_FD"; then :; else ans=""; fi
    printf '\n' >&2
    printf '%s' "$ans"
}

# ask_yn <prompt> [default y|n]
ask_yn() {
    local prompt="$1" def="${2:-n}" ans=""
    if [ "$ASSUME_YES" = "1" ]; then [ "$def" = "y" ]; return $?; fi
    have_tty || { [ "$def" = "y" ]; return $?; }
    if [ "$def" = "y" ]; then prompt="$prompt [Y/n]"; else prompt="$prompt $(t yes_no)"; fi
    ans=$(ask "$prompt" "$def")
    case "$ans" in y|Y|yes|YES|是) return 0;; *) return 1;; esac
}

# rand_hex <bytes> — random hex from openssl or python3 (empty when neither exists)
rand_hex() {
    if command -v openssl >/dev/null 2>&1; then
        openssl rand -hex "$1"
    elif command -v python3 >/dev/null 2>&1; then
        python3 -c "import secrets,sys;print(secrets.token_hex(int(sys.argv[1])))" "$1"
    fi
}

# run <cmd...> — honours --dry-run for every mutating action.
run() {
    if [ "$DRY_RUN" = "1" ]; then
        info "$C_DIM+\$ $*$C_RESET"
        return 0
    fi
    "$@"
}

# Long package/database operations can be quiet for many minutes. Keep the
# command's own output visible and print a periodic elapsed-time heartbeat.
run_with_progress() {
    local label="$1"; shift
    if [ "$DRY_RUN" = "1" ]; then
        info "$C_DIM+\$ $*$C_RESET"
        return 0
    fi
    local start now pid sleep_pid="" ticks=0 rc=0
    start=$(date +%s)
    "$@" &
    pid=$!
    trap 'kill -TERM "$pid" 2>/dev/null || true; [ -n "$sleep_pid" ] && kill -TERM "$sleep_pid" 2>/dev/null || true; wait "$pid" 2>/dev/null || true; exit 130' INT
    trap 'kill -TERM "$pid" 2>/dev/null || true; [ -n "$sleep_pid" ] && kill -TERM "$sleep_pid" 2>/dev/null || true; wait "$pid" 2>/dev/null || true; exit 143' TERM
    while kill -0 "$pid" 2>/dev/null; do
        sleep 1 &
        sleep_pid=$!
        wait "$sleep_pid" 2>/dev/null || true
        sleep_pid=""
        ticks=$((ticks + 1))
        if [ "$ticks" -ge 15 ] && kill -0 "$pid" 2>/dev/null; then
            ticks=0
            now=$(date +%s)
            printf '  %s… %s (%ss)%s\n' "$C_DIM" "$label" "$((now - start))" "$C_RESET" >&2
        fi
    done
    if wait "$pid"; then
        rc=0
    else
        rc=$?
    fi
    trap - INT TERM
    return "$rc"
}

# ── flags ───────────────────────────────────────────────────────────────────
show_help() {
    t help_usage
    cat <<'EOF'

  --lang en|zh          interface language / 界面语言
  --mode workstation|lab|mcp
  --dir PATH            install directory (default: ~/.bacmap)
  --port N              web console port (default: 8800)
  --bind ADDR           bind address (default: 127.0.0.1; non-loopback requires --mode lab)
  --yes                 accept defaults, never prompt
  --dry-run             print the plan, change nothing
  --skip-deps           do not run `pixi install`
  --all-envs            run `pixi install --all` (extra dev/recomb/taxonomy envs)
  --with-taxonomy       install CheckM2 + GTDB-Tk in the isolated taxonomy env
  --no-taxonomy         skip the taxonomy env (default with --yes)
  --db-profile P        skip|core|standard|full (default: ask; --yes: skip)
  --typing-species L    comma codes/names, all/none (default: common pathogens)
  --typing-mode M       mlst|cgmlst|both|none (default: both for standard/full)
  --with-db             legacy alias for --db-profile full
  --skip-db             alias for --db-profile skip
  --with-systemd        install the systemd user unit (lab/workstation)
  --no-systemd          never install the systemd user unit
  --no-start            do not start the web console
  --uninstall           stop the console, remove shims/unit (data is kept)
  --version             print install.sh version
  -h, --help            this help

Environment overrides: BACMAP_INSTALL_DIR, BACMAP_PORT, BACMAP_REPO_URL,
BACMAP_TARBALL_URL, BACMAP_INSTALL_LANG, BACMAP_INSTALL_MODE, BACMAP_SKIP_DOCTOR.
EOF
}

while [ $# -gt 0 ]; do
    case "$1" in
        --lang) [ $# -ge 2 ] || die "option $1 requires a value"; UI_LANG="$2"; shift 2;;
        --mode) [ $# -ge 2 ] || die "option $1 requires a value"; MODE="$2"; shift 2;;
        --dir) [ $# -ge 2 ] || die "option $1 requires a value"; INSTALL_DIR="$2"; shift 2;;
        --port) [ $# -ge 2 ] || die "option $1 requires a value"; PORT="$2"; shift 2;;
        --bind) [ $# -ge 2 ] || die "option $1 requires a value"; BIND="$2"; shift 2;;
        --yes|-y) ASSUME_YES=1; shift;;
        --dry-run) DRY_RUN=1; shift;;
        --skip-deps) SKIP_DEPS=1; shift;;
        --all-envs) WITH_ALL_ENVS=1; shift;;
        --with-taxonomy) WANT_TAXONOMY=1; shift;;
        --no-taxonomy|--skip-taxonomy) WANT_TAXONOMY=0; shift;;
        --with-db) SKIP_DB=0; DB_PROFILE="full"; DB_SET=1; shift;;
        --skip-db) SKIP_DB=1; DB_PROFILE="skip"; DB_SET=1; shift;;
        --db-profile) [ $# -ge 2 ] || die "option $1 requires a value"; DB_PROFILE="$2"; DB_SET=1; shift 2;;
        --typing-species) [ $# -ge 2 ] || die "option $1 requires a value"; TYPING_SPECIES="$2"; shift 2;;
        --typing-mode) [ $# -ge 2 ] || die "option $1 requires a value"; TYPING_MODE="$2"; shift 2;;
        --with-systemd) WANT_SYSTEMD=1; shift;;
        --no-systemd) WANT_SYSTEMD=0; shift;;
        --no-start) NO_START=1; shift;;
        --uninstall) UNINSTALL=1; shift;;
        --version) echo "install.sh $INSTALLER_VERSION"; exit 0;;
        -h|--help) show_help; exit 0;;
        *) die "unknown option: $1 (see --help)";;
    esac
done

parse_valid_port() {
    case "$1" in
        ''|*[!0-9]*) return 1;;
    esac
    local trimmed="$1"
    while [ "${#trimmed}" -gt 1 ] && [ "${trimmed#0}" != "$trimmed" ]; do
        trimmed="${trimmed#0}"
    done
    if [ "${#trimmed}" -gt 5 ]; then
        return 1
    fi
    local p=$((10#$trimmed))
    if [ "$p" -lt 1 ] || [ "$p" -gt 65535 ]; then
        return 1
    fi
    printf '%s' "$p"
}

validate_port() {
    parse_valid_port "$1" >/dev/null || die "--port must be between 1 and 65535 (got '$1')"
}

reject_symlink() {
    if [ -L "$1" ]; then
        die "refusing to write through symlink: $1"
    fi
}

validate_bind() {
    case "$1" in
        ''|*[!A-Za-z0-9.:_-]*)
            die "--bind contains invalid characters (got '$1')";;
    esac
}

expand_tilde() {
    case "$1" in
        "~") printf '%s' "$HOME";;
        "~/"*) printf '%s/%s' "$HOME" "${1#\~/}";;
        *) printf '%s' "$1";;
    esac
}

resolve_abs_path() {
    local p
    p=$(expand_tilde "$1")
    case "$p" in
        /*) ;;
        *) p="$(pwd -P)/$p";;
    esac
    while [ "${p#*/./}" != "$p" ]; do
        p="${p%%/./*}/${p#*/./}"
    done
    case "$p" in
        */.) p="${p%/.}";;
    esac
    while [ "$p" != "/" ] && [ "${p%/}" != "$p" ]; do
        p="${p%/}"
    done
    [ -n "$p" ] || p="/"
    printf '%s' "$p"
}

shell_quote() {
    local s="$1" out="" head="" sq="'"
    while [ "${s#*"$sq"}" != "$s" ]; do
        head="${s%%"$sq"*}"
        out="${out}${head}'\\''"
        s="${s#*"$sq"}"
    done
    printf "'%s'" "${out}${s}"
}

format_url_host() {
    case "$1" in
        *:*) printf '[%s]' "$1";;
        *) printf '%s' "$1";;
    esac
}

PORT=$(parse_valid_port "$PORT") || die "--port must be between 1 and 65535 (got '$PORT')"
validate_bind "$BIND"

case "$UI_LANG" in
    "") ;;
    en|zh) ;;
    *) die "--lang accepts en or zh (got '$UI_LANG')";;
esac
case "$MODE" in
    ""|workstation|lab|mcp) ;;
    *) die "--mode accepts workstation, lab or mcp (got '$MODE')";;
esac
case "$DB_PROFILE" in
    ""|skip|core|standard|full) ;;
    *) die "--db-profile accepts skip, core, standard or full (got '$DB_PROFILE')";;
esac
case "$TYPING_MODE" in
    none|mlst|cgmlst|both) ;;
    *) die "--typing-mode accepts mlst, cgmlst, both or none (got '$TYPING_MODE')";;
esac

# ── language ────────────────────────────────────────────────────────────────
detect_lang() {
    local raw="${BACMAP_INSTALL_LANG:-${LC_ALL:-${LC_MESSAGES:-${LANG:-}}}}"
    case "$raw" in
        zh*|*zh_*) echo "zh";;
        *) echo "en";;
    esac
}

if [ -z "$UI_LANG" ]; then
    UI_LANG="${BACMAP_INSTALL_LANG:-}"
    case "$UI_LANG" in
        en|zh) ;;
        "") UI_LANG=$(detect_lang);;
        *) UI_LANG="en";;
    esac
fi

printf '\n%s%s%s\n' "$C_BOLD" "$(t banner)" "$C_RESET"
printf '%s%s%s\n' "$C_DIM" "$(t intro)" "$C_RESET"

if [ -z "${BACMAP_INSTALL_LANG:-}" ] && [ "$ASSUME_YES" != "1" ] && have_tty; then
    answer=$(ask "$(t lang_q)" "$UI_LANG")
    case "$answer" in
        zh|zh_*|中文|cn) UI_LANG="zh";;
        *) UI_LANG="en";;
    esac
fi
export BACMAP_INSTALL_LANG="$UI_LANG"

# ── platform ────────────────────────────────────────────────────────────────
OS_NAME=$(uname -s 2>/dev/null || echo unknown)
OS_ARCH=$(uname -m 2>/dev/null || echo unknown)

# ── interactive plan ────────────────────────────────────────────────────────
if [ -z "$INSTALL_DIR" ]; then
    # Backward compatibility: installs made before the default moved to
    # ~/.bacmap keep using ~/bacmap instead of silently creating a second copy.
    if [ -z "${BACMAP_INSTALL_DIR:-}" ] && [ ! -e "$HOME/.bacmap" ] && [ -f "$HOME/bacmap/pixi.toml" ]; then
        INSTALL_DIR="$HOME/bacmap"
        warn "$(tf legacy_dir "$INSTALL_DIR")"
    else
        INSTALL_DIR="$DEFAULT_DIR"
    fi
fi
INSTALL_DIR=$(resolve_abs_path "$INSTALL_DIR")

if [ -z "$MODE" ] && [ "$ASSUME_YES" != "1" ] && have_tty && [ "$UNINSTALL" = "0" ]; then
    step "$(t mode_q)"
    info "1) $(t mode_ws)"
    info "2) $(t mode_lab)"
    info "3) $(t mode_mcp)"
    choice=$(ask "$(t mode_choose)" "1")
    case "$choice" in
        2|lab|Lab) MODE="lab";;
        3|mcp|MCP|headless) MODE="mcp";;
        1|workstation|Workstation|ws|"") MODE="workstation";;
        *)
            warn "unrecognised mode '$choice'; using workstation"
            MODE="workstation";;
    esac
fi
[ -n "$MODE" ] || MODE="${BACMAP_INSTALL_MODE:-}"
if [ -z "$MODE" ]; then
    if [ "$ASSUME_YES" != "1" ] && ! have_tty; then
        warn "$(t needs_tty)"
        printf '  %s\n' "curl -fsSL https://bacmap.dev/install.sh | bash -s -- --yes --mode workstation"
        printf '  %s\n' "curl -fsSL https://bacmap.dev/install.sh | bash -s -- --yes --mode lab --lang zh"
        exit 1
    fi
    MODE="workstation"
fi

if [ "$UNINSTALL" = "0" ] && [ "$ASSUME_YES" != "1" ] && have_tty; then
    answer=$(ask "$(t where_q)" "$INSTALL_DIR")
    [ -n "$answer" ] && INSTALL_DIR=$(resolve_abs_path "$answer")
    answer=$(ask "$(t port_q)" "$PORT")
    if parsed_port=$(parse_valid_port "$answer"); then
        PORT="$parsed_port"
    else
        PORT="$DEFAULT_PORT"
    fi
    if [ "$MODE" = "lab" ]; then
        ADMIN_USER=$(ask "$(t admin_user_q)" "$ADMIN_USER")
    fi
    if [ "$MODE" != "mcp" ] && [ "$BIND" = "$DEFAULT_BIND" ]; then
        BIND=$(ask "$(t bind_q)" "$BIND")
        validate_bind "$BIND"
    fi
    if [ "$DB_SET" = "0" ]; then
        step "$(t db_plan_step)"
        info "$(t db_intro)"
        info "1) $(t db_skip_label)"
        info "2) $(t db_core_label)"
        info "3) $(t db_standard_label)"
        info "4) $(t db_full_label)"
        answer=$(ask "$(t db_choose)" "2")
        case "$answer" in
            1|skip|Skip) DB_PROFILE="skip";;
            3|standard|Standard) DB_PROFILE="standard";;
            4|full|Full) DB_PROFILE="full";;
            *) DB_PROFILE="core";;
        esac
        if [ "$DB_PROFILE" = "standard" ] || [ "$DB_PROFILE" = "full" ]; then
            info "$(t species_hint)"
            TYPING_SPECIES=$(ask "$(t species_q)" "$TYPING_SPECIES")
            info "$(t typing_q)"
            info "$(t typing_mlst)"
            info "$(t typing_cgmlst)"
            info "$(t typing_both)"
            info "$(t typing_none)"
            answer=$(ask "$(t typing_choose)" "$TYPING_MODE")
            case "$answer" in
                1|mlst|MLST) TYPING_MODE="mlst";;
                2|cgmlst|cgMLST) TYPING_MODE="cgmlst";;
                4|none|None) TYPING_MODE="none";;
                *) TYPING_MODE="both";;
            esac
        fi
    fi
    if [ "$WITH_ALL_ENVS" = "0" ] && [ -z "$WANT_TAXONOMY" ]; then
        if ask_yn "$(t taxonomy_q)" n; then
            WANT_TAXONOMY=1
        else
            WANT_TAXONOMY=0
        fi
    fi
fi

# --all-envs installs every environment, including taxonomy.  Otherwise the
# non-interactive default is to skip the optional taxonomy environment.
if [ "$WITH_ALL_ENVS" = "1" ]; then
    WANT_TAXONOMY=1
fi
if [ -z "$WANT_TAXONOMY" ]; then
    WANT_TAXONOMY=0
fi

# Non-interactive default: do not download tens of GB silently.  Use
# --db-profile to opt in, or --with-db for the legacy full profile.
if [ -z "$DB_PROFILE" ]; then
    DB_PROFILE="skip"
fi
if [ "$DB_PROFILE" = "skip" ]; then
    SKIP_DB=1
else
    SKIP_DB=0
fi

# Non-loopback bind needs the accounts model (lab mode); personal mode is a
# single access key and is not suitable for multiple external users.
is_loopback_bind() {
    case "$1" in
        127.0.0.1|localhost|::1|0:0:0:0:0:0:0:1) return 0;;
        *) return 1;;
    esac
}
if [ "$MODE" != "mcp" ]; then
    if is_loopback_bind "$BIND"; then BIND_IS_LOOPBACK=1; else BIND_IS_LOOPBACK=0; fi
fi
if [ "$MODE" = "workstation" ] && [ "$BIND_IS_LOOPBACK" = "0" ]; then
    warn "$(t external_needs_accounts)"
    if [ "$ASSUME_YES" = "1" ] || ! have_tty; then
        die "$(t external_needs_accounts)"
    fi
    if ask_yn "$(t switch_lab_q)" y; then
        MODE="lab"
        ADMIN_USER=$(ask "$(t admin_user_q)" "$ADMIN_USER")
    else
        die "$(t external_needs_accounts)"
    fi
fi
if [ "$MODE" != "mcp" ] && [ "$BIND_IS_LOOPBACK" = "0" ]; then
    warn "$(t external_warning)"
fi

# Detect a useful external address for the summary/allowed Host list. The
# health check always stays on loopback even when the console binds 0.0.0.0.
detect_external_host() {
    local host=""
    if command -v hostname >/dev/null 2>&1; then
        host=$( (hostname -I 2>/dev/null || true) | awk '{print $1}' )
    fi
    if [ -z "$host" ] && command -v ip >/dev/null 2>&1; then
        host=$( (ip route get 1.1.1.1 2>/dev/null || true) | awk '{for (i=1;i<=NF;i++) if ($i=="src") {print $(i+1); exit}}' )
    fi
    if [ -z "$host" ] && command -v ipconfig >/dev/null 2>&1; then
        host=$(ipconfig getifaddr en0 2>/dev/null || true)
    fi
    printf '%s' "$host"
}

case "$BIND" in
    0.0.0.0)
        EXTERNAL_HOST=$(detect_external_host)
        URL_HOST="${EXTERNAL_HOST:-127.0.0.1}"
        HEALTH_URL="http://127.0.0.1:$PORT/"
        ;;
    ::)
        EXTERNAL_HOST=$(detect_external_host)
        URL_HOST="${EXTERNAL_HOST:-::1}"
        HEALTH_URL="http://[::1]:$PORT/"
        ;;
    *)
        URL_HOST="$BIND"
        EXTERNAL_HOST="$BIND"
        HEALTH_URL="http://$(format_url_host "$BIND"):$PORT/"
        ;;
esac
URL="http://$(format_url_host "$URL_HOST"):$PORT/"
CONFIG_DIR="$HOME/.config/bacmap"
CONFIG_FILE="$CONFIG_DIR/config.toml"
ENV_FILE="$CONFIG_DIR/install.env"
BIN_DIR="$HOME/.local/bin"
BACMAP_BIN="$INSTALL_DIR/.pixi/envs/default/bin/bacmap"
WEB_SHIM="$BIN_DIR/bacmap-web"
CLI_SHIM="$BIN_DIR/bacmap"
UNIT_DIR="$HOME/.config/systemd/user"
UNIT_FILE="$UNIT_DIR/bacmap-web.service"

banner_plan() {
    step "$(t plan_head)"
    info "mode    : $MODE"
    info "dir     : $INSTALL_DIR"
    if [ "$MODE" != "mcp" ]; then
        info "console : $URL (bind $BIND)"
    else
        info "console : (not installed in mcp mode)"
    fi
    info "deps    : $( [ "$SKIP_DEPS" = "1" ] && echo skip || echo "pixi install" )"
    if [ "$WANT_TAXONOMY" = "1" ] && [ "$SKIP_DEPS" = "0" ]; then
        if [ "$WITH_ALL_ENVS" = "1" ]; then
            info "taxonomy: $(t taxonomy_label_all)"
        else
            info "taxonomy: $(t taxonomy_label_install)"
        fi
    elif [ "$WANT_TAXONOMY" = "1" ]; then
        info "taxonomy: $(t taxonomy_label_skip_deps)"
    else
        info "taxonomy: $(t taxonomy_label_skip)"
    fi
    if [ "$SKIP_DB" = "1" ]; then
        info "db      : skip"
    else
        info "db      : $DB_PROFILE"
        info "typing  : $TYPING_SPECIES ($TYPING_MODE)"
    fi
    if [ -d "$INSTALL_DIR" ] && [ ! -d "$INSTALL_DIR/.git" ]; then
        info "$(tf plan_source tarball)"
    elif command -v git >/dev/null 2>&1; then
        info "$(tf plan_source git)"
    else
        info "$(tf plan_source tarball)"
    fi
}

# show what will happen (also in --yes / --dry-run), then go
banner_plan

# ── uninstall ───────────────────────────────────────────────────────────────
if [ "$UNINSTALL" = "1" ]; then
    step "$(t uninstall_step)"
    if [ -n "$(command -v bacmap || true)" ] || [ -x "$BACMAP_BIN" ]; then
        info "$(t uninstall_stop)"
        if [ -x "$BACMAP_BIN" ]; then run "$BACMAP_BIN" stop || true; fi
    fi
    if command -v systemctl >/dev/null 2>&1; then
        run systemctl --user disable --now bacmap-web.service || true
    fi
    info "$(tf uninstall_files "$INSTALL_DIR")"
    run rm -f "$UNIT_FILE" "$WEB_SHIM" "$CLI_SHIM"
    if command -v systemctl >/dev/null 2>&1; then
        run systemctl --user daemon-reload || true
    fi
    ok "$(tf uninstall_done "$INSTALL_DIR")"
    exit 0
fi

# ── preflight ───────────────────────────────────────────────────────────────
step "$(t preflight)"
ok "$(tf os_ok "$OS_NAME" "$OS_ARCH")"
case "$OS_NAME" in
    Linux) ;;
    Darwin) warn "$(tf os_bad "$OS_NAME" "$OS_ARCH")";;
    *) die "$(tf os_bad "$OS_NAME" "$OS_ARCH")";;
esac

command -v curl >/dev/null 2>&1 || {
    warn "$(tf need_cmd curl)"
    die "$(tf install_hint curl)"
}
# git is preferred (and required by `bacmap update`), but not a hard prerequisite:
# without it the installer falls back to the GitHub source archive.
HAVE_GIT=0
if command -v git >/dev/null 2>&1; then
    HAVE_GIT=1
else
    warn "$(t git_missing)"
    command -v tar >/dev/null 2>&1 || {
        warn "$(tf need_cmd tar)"
        die "$(tf install_hint tar)"
    }
fi

# Install a published release tag by default, not the moving main branch.
# Dry-run does not touch the network; it shows the archive fallback.
LATEST_TAG=""
if [ "$HAVE_GIT" = "1" ] && [ "$DRY_RUN" = "0" ]; then
    LATEST_TAG=$( (git ls-remote --tags --refs --sort=-v:refname \
        "$REPO_URL" 'refs/tags/v*' 2>/dev/null || true) \
        | sed -n '1s#.*refs/tags/##p' )
fi
if [ -n "$LATEST_TAG" ]; then
    info "$(tf tag_latest "$LATEST_TAG")"
    if [ -z "$TARBALL_URL_OVERRIDE" ]; then
        TARBALL_URL="https://github.com/indexofire/bacmap/archive/refs/tags/$LATEST_TAG.tar.gz"
    fi
else
    if [ "$HAVE_GIT" = "1" ] && [ "$DRY_RUN" = "0" ]; then
        warn "$(t tag_missing)"
    fi
    [ -n "$TARBALL_URL" ] || TARBALL_URL="$DEFAULT_TARBALL_URL"
fi
[ -n "$TARBALL_URL" ] || TARBALL_URL="$DEFAULT_TARBALL_URL"

mkdir -p "$CONFIG_DIR" 2>/dev/null || true
SECRET_FD=1
if [ "$DRY_RUN" = "0" ]; then
    mkdir -p "$CONFIG_DIR"
    LOG_FILE="$CONFIG_DIR/install.log"
    reject_symlink "$LOG_FILE"
    install -m 600 /dev/null "$LOG_FILE" 2>/dev/null || { touch "$LOG_FILE" && chmod 600 "$LOG_FILE"; }
    exec 4>&1
    SECRET_FD=4
    exec > >(tee -a "$LOG_FILE") 2>&1 || true
fi

# free space on the install parent (GB)
parent=$(dirname "$INSTALL_DIR")
mkdir -p "$parent" 2>/dev/null || true
free_gb=$( (df -Pk "$parent" 2>/dev/null || true) | awk 'NR==2 {printf "%d", $4/1024/1024}' )
if [ -n "${free_gb:-}" ] && [ "$free_gb" -lt 20 ] 2>/dev/null; then
    warn "$(tf disk_low "$parent" "${free_gb}GB")"
fi

# port availability (best effort, no lsof dependency)
port_busy() {
    local p="$1"
    (exec 3<>"/dev/tcp/127.0.0.1/$p" && exec 3>&-) 2>/dev/null && return 0
    return 1
}
if [ "$MODE" != "mcp" ] && port_busy "$PORT"; then
    if [ "$DRY_RUN" = "1" ] || [ -x "$CLI_SHIM" ]; then
        warn "$(tf port_busy "$PORT")"
    else
        die "$(tf port_busy "$PORT")"
    fi
fi

# ── pixi ────────────────────────────────────────────────────────────────────
step "$(t pixi_step)"
PIXI=""
if command -v pixi >/dev/null 2>&1; then
    PIXI=$(command -v pixi)
elif [ -x "$HOME/.pixi/bin/pixi" ]; then
    PIXI="$HOME/.pixi/bin/pixi"
    PATH="$HOME/.pixi/bin:$PATH"
    export PATH
else
    info "$(t pixi_get)"
    if [ "$DRY_RUN" = "1" ]; then
        info "$C_DIM+\$ curl -fsSL $PIXI_URL | bash$C_RESET"
        PIXI="$HOME/.pixi/bin/pixi"
    else
        if ! curl -fsSL "$PIXI_URL" | bash; then
            die "$(t pixi_fail)"
        fi
        if [ -x "$HOME/.pixi/bin/pixi" ]; then
            PIXI="$HOME/.pixi/bin/pixi"
            PATH="$HOME/.pixi/bin:$PATH"
            export PATH
        fi
    fi
fi
if [ -n "$PIXI" ] && [ -x "$PIXI" ]; then ok "$(tf pixi_have "$("$PIXI" --version 2>/dev/null || echo '?')")"; fi

# ── repo ────────────────────────────────────────────────────────────────────
step "$(t repo_step)"

# fetch_tarball — git-free source install. GitHub archives unpack into one
# top-level `<repo>-<branch>/` directory. Upgrading an existing archive install
# re-extracts over the tree, leaving `.pixi/` (and untracked files) in place.
fetch_tarball() {
    info "$(t repo_tarball)"
    if [ "$DRY_RUN" = "1" ]; then
        info "$C_DIM+\$ curl -fsSL $TARBALL_URL | tar -xz -C <tmp>$C_RESET"
        return 0
    fi
    _tmp=$(mktemp -d) || die "$(t repo_tarball_fail)"
    if ! curl -fsSL "$TARBALL_URL" | tar -xz -C "$_tmp"; then
        rm -rf "$_tmp"
        die "$(t repo_tarball_fail)"
    fi
    _src=""
    for _candidate in "$_tmp"/*; do
        if [ -d "$_candidate" ]; then _src="$_candidate"; break; fi
    done
    if [ -z "$_src" ]; then
        rm -rf "$_tmp"
        die "$(t repo_tarball_fail)"
    fi
    if [ -d "$INSTALL_DIR" ]; then
        info "$(t repo_tarball_upgrade)"
        if ! ( cd "$_src" && tar -cf - . ) | ( cd "$INSTALL_DIR" && tar -xf - ); then
            rm -rf "$_tmp"
            die "$(t repo_tarball_fail)"
        fi
    else
        mkdir -p "$(dirname "$INSTALL_DIR")"
        mv "$_src" "$INSTALL_DIR"
    fi
    rm -rf "$_tmp"
}

if [ -d "$INSTALL_DIR/.git" ]; then
    if [ "$HAVE_GIT" = "1" ]; then
        info "$(t repo_update)"
        if [ "$DRY_RUN" = "0" ]; then
            if [ -n "$LATEST_TAG" ]; then
                if git -C "$INSTALL_DIR" fetch --depth 1 --force origin \
                    "refs/tags/$LATEST_TAG:refs/tags/$LATEST_TAG" >/dev/null 2>&1; then
                    # Shallow checkouts may not share history; a clean tracked tree
                    # is the safe condition for switching to the release tag.
                    if git -C "$INSTALL_DIR" diff --quiet \
                        && git -C "$INSTALL_DIR" diff --cached --quiet; then
                        git -C "$INSTALL_DIR" checkout -q "$LATEST_TAG" || \
                            warn "could not switch to $LATEST_TAG; keeping the current tree"
                    else
                        warn "checkout has local changes; continuing with the current tree"
                    fi
                else
                    warn "could not fetch release tag $LATEST_TAG; keeping the current tree"
                fi
            elif ! git -C "$INSTALL_DIR" pull --ff-only; then
                warn "checkout has local changes; continuing with the current tree"
            fi
        fi
    else
        warn "$(t repo_no_git)"
    fi
elif [ -d "$INSTALL_DIR" ]; then
    # Existing archive install: refresh it (git clone refuses a non-empty dir).
    fetch_tarball
elif [ "$HAVE_GIT" = "1" ]; then
    info "$(tf repo_clone "$REPO_URL" "$INSTALL_DIR")"
    if [ -n "$LATEST_TAG" ]; then
        run git clone --depth 1 --branch "$LATEST_TAG" "$REPO_URL" "$INSTALL_DIR"
    else
        run git clone --depth 1 "$REPO_URL" "$INSTALL_DIR"
    fi
else
    fetch_tarball
fi
ok "$(tf repo_ok "$INSTALL_DIR")"

# Post-install guidance for the optional CheckM2 / GTDB-Tk databases.
show_taxonomy_db_hints() {
    step "$(t taxonomy_db_step)"
    info "$(t taxonomy_db_checkm)"
    printf '    %s\n' "pixi run --manifest-path \"$INSTALL_DIR/pixi.toml\" -e taxonomy checkm2 database --download --path /srv/db/checkm2"
    info "$(t taxonomy_db_checkm_env)"
    printf '    %s\n' "export CHECKM2_DB=/srv/db/checkm2"
    printf '    %s\n' "export CHECKM2DB=/srv/db/checkm2"
    info "$(t taxonomy_db_gtdb)"
    printf '    %s\n' "https://ecogenomics.github.io/GTDBTk/installing/index.html#gtdb-tk-reference-data"
    info "$(t taxonomy_db_gtdb_env)"
    printf '    %s\n' "export GTDBTK_DATA_PATH=/srv/db/gtdbtk"
    info "$(t taxonomy_db_validate)"
    printf '    %s\n' "pixi run --manifest-path \"$INSTALL_DIR/pixi.toml\" -e taxonomy gside validate <contigs.fasta> -o <out_dir> --threads 8"
    info "$(t taxonomy_db_docs)"
}

# ── environment ─────────────────────────────────────────────────────────────
step "$(t deps_step)"
if [ "$SKIP_DEPS" = "1" ]; then
    warn "$(tf deps_skip "$INSTALL_DIR")"
    if [ "$WANT_TAXONOMY" = "1" ]; then
        warn "$(tf taxonomy_skip_deps "$INSTALL_DIR")"
    fi
else
    info "$(tf deps_hint "$LOG_FILE")"
    if [ "$WITH_ALL_ENVS" = "1" ]; then
        run_with_progress "$(t deps_progress)" "$PIXI" install --manifest-path "$INSTALL_DIR/pixi.toml" --all
    else
        run_with_progress "$(t deps_progress)" "$PIXI" install --manifest-path "$INSTALL_DIR/pixi.toml"
    fi
    ok "$(t deps_ok)"
    if [ "$WANT_TAXONOMY" = "1" ]; then
        if [ "$WITH_ALL_ENVS" != "1" ]; then
            step "$(t taxonomy_step)"
            run_with_progress "$(t taxonomy_progress)" "$PIXI" install --manifest-path "$INSTALL_DIR/pixi.toml" -e taxonomy
        fi
        ok "$(t taxonomy_ok)"
        TAXONOMY_INSTALLED=1
        show_taxonomy_db_hints
    fi
fi

# helper: run the installed CLI (falls back to pixi run when deps were skipped)
bacmap_cli() {
    if [ -x "$BACMAP_BIN" ]; then
        PATH="$INSTALL_DIR/.pixi/envs/default/bin:$PATH" "$BACMAP_BIN" "$@"
    else
        "$PIXI" run --manifest-path "$INSTALL_DIR/pixi.toml" bacmap "$@"
    fi
}
bacmap_dry() {
    if [ "$DRY_RUN" = "1" ]; then
        info "$C_DIM+\$ bacmap $*$C_RESET"
        return 0
    fi
    bacmap_cli "$@"
}

# ── configuration ───────────────────────────────────────────────────────────
step "$(t cfg_step)"
reject_symlink "$CONFIG_FILE"
if [ -f "$CONFIG_FILE" ]; then
    warn "$(tf cfg_keep "$CONFIG_FILE")"
else
    if [ "$DRY_RUN" = "0" ]; then
        mkdir -p "$CONFIG_DIR"
        (
            tmp=$(mktemp "$CONFIG_DIR/.config.toml.XXXXXX")
            trap 'rm -f "$tmp"' EXIT
            cat >"$tmp" <<EOF
# bacmap configuration — generated by install.sh on $(date -u '+%Y-%m-%d %H:%M UTC')
# Full reference: https://bacmap.dev/reference/configuration/

[ui]
language = "$UI_LANG"

[paths]
# data_dir = "$HOME/.local/share/bacmap/data"

[mcp]
allow_local_trusted = false

[debug]
enabled = false

[plans.auto_confirm]
enabled = false
EOF
            mv -f "$tmp" "$CONFIG_FILE"
            trap - EXIT
        )
    fi
    ok "$(tf cfg_new "$CONFIG_FILE")"
fi

# ── access mode ─────────────────────────────────────────────────────────────
if [ "$MODE" != "mcp" ]; then
    step "$(t auth_step)"
    reject_symlink "$ENV_FILE"
    if [ -f "$ENV_FILE" ]; then
        # keep the secret/personal state, only refresh the auth mode
        if [ "$DRY_RUN" = "0" ]; then
            mkdir -p "$CONFIG_DIR"
            (
                umask 077
                tmp=$(mktemp "$CONFIG_DIR/.install.env.XXXXXX")
                trap 'rm -f "$tmp"' EXIT
                grep -v '^export BACMAP_WEB_AUTH=' "$ENV_FILE" \
                    | grep -v '^export BACMAP_WEB_ALLOWED_HOSTS=' >"$tmp" || true
                printf 'export BACMAP_WEB_AUTH=%s\n' "$( [ "$MODE" = "lab" ] && echo accounts || echo personal )" >>"$tmp"
                if [ "$BIND_IS_LOOPBACK" = "0" ]; then
                    printf 'export BACMAP_WEB_ALLOWED_HOSTS="*"\n' >>"$tmp"
                fi
                chmod 600 "$tmp"
                mv -f "$tmp" "$ENV_FILE"
                trap - EXIT
            )
        fi
    else
        secret=$(rand_hex 32)
        if [ "$DRY_RUN" = "0" ]; then
            mkdir -p "$CONFIG_DIR"
            (
                umask 077
                tmp=$(mktemp "$CONFIG_DIR/.install.env.XXXXXX")
                trap 'rm -f "$tmp"' EXIT
                {
                    echo "# bacmap runtime environment — sourced by the ~/.local/bin shims"
                    echo "export BACMAP_HOME=\"\${BACMAP_HOME:-$HOME/.local/share/bacmap}\""
                    echo "export BACMAP_CONFIG=\"\${BACMAP_CONFIG:-$CONFIG_FILE}\""
                    if [ "$MODE" = "lab" ]; then
                        echo "export BACMAP_WEB_AUTH=accounts"
                    else
                        echo "export BACMAP_WEB_AUTH=personal"
                    fi
                    if [ -n "$secret" ]; then
                        echo "export BACMAP_WEB_SECRET=$secret"
                    fi
                    if [ "$BIND_IS_LOOPBACK" = "0" ]; then
                        echo "export BACMAP_WEB_ALLOWED_HOSTS=\"*\""
                    fi
                } >"$tmp"
                chmod 600 "$tmp"
                mv -f "$tmp" "$ENV_FILE"
                trap - EXIT
            )
        fi
        if [ -n "$secret" ]; then
            if [ "$DRY_RUN" = "1" ]; then
                info "$C_DIM+\$ write $ENV_FILE (mode 0600)$C_RESET"
            else
                ok "$(tf secret_new "$ENV_FILE")"
            fi
        fi
    fi

    if [ "$MODE" = "workstation" ]; then
        # 用 --json 的 ready 字段判断，别用文案匹配（"not initialized" 也含 initialized）
        ready=""
        if [ "$DRY_RUN" = "0" ]; then
            ready=$(bacmap_cli personal status --json 2>/dev/null | sed -n 's/.*"ready": *\([a-z]*\).*/\1/p' || true)
        fi
        if [ "$ready" = "true" ]; then
            ok "$(t personal_keep)"
        elif [ "$DRY_RUN" = "1" ]; then
            info "$C_DIM+\$ bacmap personal init$C_RESET"
        else
            if out=$(bacmap_cli personal init --json 2>/dev/null); then
                key=$(printf '%s' "$out" | sed -n 's/.*"access_key": *"\([^"]*\)".*/\1/p')
                if [ -n "$key" ]; then
                    info "$(t personal_new)"
                    printf '\n    %s%s%s\n\n' "$C_BOLD$C_OK" "$key" "$C_RESET" >&"$SECRET_FD"
                else
                    warn "$(t personal_keep)"
                fi
            else
                warn "personal mode initialization failed; run 'bacmap personal init' after install"
            fi
        fi
    else
        existing=""
        if [ "$DRY_RUN" = "0" ]; then
            existing=$( (bacmap_cli user list --json 2>/dev/null || true) | grep -F -c "\"username\": \"$ADMIN_USER\"" || true )
        fi
        if [ "${existing:-0}" -gt 0 ] 2>/dev/null; then
            ok "$(t accounts_have)"
        else
            if [ "$DRY_RUN" = "1" ]; then
                info "$C_DIM+\$ bacmap user create $ADMIN_USER --role admin$C_RESET"
            else
                generated=0
                if [ -n "${BACMAP_ADMIN_PASSWORD:-}" ]; then
                    pass1="$BACMAP_ADMIN_PASSWORD"
                elif have_tty; then
                    pass1=$(ask_secret "$(t admin_pass_q)")
                    pass2=$(ask_secret "$(t admin_pass2_q)")
                    [ "$pass1" = "$pass2" ] || die "$(t pass_mismatch)"
                else
                    pass1="$(rand_hex 8)"
                    generated=1
                fi
                [ "${#pass1}" -ge 8 ] || die "$(t pass_short)"
                printf '%s\n' "$pass1" | bacmap_cli user create "$ADMIN_USER" --role admin --password-stdin >/dev/null
                ok "$(tf accounts_new "$ADMIN_USER")"
                if [ "$generated" = "1" ]; then
                    info "generated admin password (change it after first login):"
                    printf '\n    %s%s%s\n\n' "$C_BOLD$C_OK" "$pass1" "$C_RESET" >&"$SECRET_FD"
                fi
            fi
        fi
    fi
fi

# ── shims ───────────────────────────────────────────────────────────────────
step "$(t shim_step)"
mk_shim() {
    local target="$1" content="$2" dir tmp
    if [ -L "$target" ]; then
        die "refusing to overwrite symlinked shim: $target"
    fi
    if [ -e "$target" ]; then
        if [ "$DRY_RUN" = "0" ] && [ "$(cat "$target" 2>/dev/null)" != "$content" ]; then
            dir=$(dirname "$target")
            tmp=$(mktemp "$dir/.bacmap-shim.XXXXXX")
            printf '%s\n' "$content" >"$tmp"
            chmod 755 "$tmp"
            mv -f "$tmp" "$target"
            ok "$(tf shim_updated "$target")"
        else
            warn "$(tf shim_exists "$target")"
        fi
        return 0
    fi
    if [ "$DRY_RUN" = "1" ]; then
        info "$C_DIM+\$ write $target$C_RESET"
        return 0
    fi
    dir=$(dirname "$target")
    mkdir -p "$dir"
    tmp=$(mktemp "$dir/.bacmap-shim.XXXXXX")
    printf '%s\n' "$content" >"$tmp"
    chmod 755 "$tmp"
    mv -f "$tmp" "$target"
    ok "$(tf shim_ok "$target")"
}

Q_ENV_FILE=$(shell_quote "$ENV_FILE")
Q_INSTALL_DIR=$(shell_quote "$INSTALL_DIR")
Q_BACMAP_BIN=$(shell_quote "$BACMAP_BIN")
Q_PIXI=$(shell_quote "$PIXI")
Q_PORT=$(shell_quote "$PORT")
Q_BIND=$(shell_quote "$BIND")

mk_shim "$CLI_SHIM" "#!/usr/bin/env bash
set -euo pipefail
ENV_FILE=$Q_ENV_FILE
INSTALL_DIR=$Q_INSTALL_DIR
BACMAP_BIN=$Q_BACMAP_BIN
PIXI=$Q_PIXI
"'[ -f "$ENV_FILE" ] && set -a && . "$ENV_FILE" && set +a
export PATH="$INSTALL_DIR/.pixi/envs/default/bin:$PATH"
if [ -x "$BACMAP_BIN" ]; then exec "$BACMAP_BIN" "$@"; fi
exec "$PIXI" run --manifest-path "$INSTALL_DIR/pixi.toml" bacmap "$@"'

if [ "$MODE" != "mcp" ]; then
    mk_shim "$WEB_SHIM" "#!/usr/bin/env bash
set -euo pipefail
ENV_FILE=$Q_ENV_FILE
INSTALL_DIR=$Q_INSTALL_DIR
BACMAP_BIN=$Q_BACMAP_BIN
PIXI=$Q_PIXI
PORT=$Q_PORT
BIND=$Q_BIND
"'[ -f "$ENV_FILE" ] && set -a && . "$ENV_FILE" && set +a
export PATH="$INSTALL_DIR/.pixi/envs/default/bin:$PATH"
if [ -x "$BACMAP_BIN" ]; then exec "$BACMAP_BIN" start web --port "$PORT" --host "$BIND" "$@"; fi
exec "$PIXI" run --manifest-path "$INSTALL_DIR/pixi.toml" bacmap start web --port "$PORT" --host "$BIND" "$@"'
fi

case ":$PATH:" in
    *":$BIN_DIR:"*) ;;
    *) warn "add $BIN_DIR to PATH to use 'bacmap' / 'bacmap-web' directly";;
esac

# ── systemd user unit (optional) ────────────────────────────────────────────
if [ "$MODE" != "mcp" ]; then
    step "$(t systemd_step)"
    want_unit="$WANT_SYSTEMD"
    if [ -z "$want_unit" ]; then
        if command -v systemctl >/dev/null 2>&1 && [ "$ASSUME_YES" != "1" ] && have_tty; then
            ask_yn "$(t systemd_q)" y && want_unit=1 || want_unit=0
        else
            want_unit=0
        fi
    fi
    if [ "$want_unit" = "1" ]; then
        reject_symlink "$UNIT_FILE"
        if [ "$DRY_RUN" = "0" ]; then
            mkdir -p "$UNIT_DIR"
            (
                tmp=$(mktemp "$UNIT_DIR/.bacmap-web.service.XXXXXX")
                trap 'rm -f "$tmp"' EXIT
                cat >"$tmp" <<EOF
[Unit]
Description=bacmap web console
After=network.target

[Service]
Type=simple
ExecStart=$WEB_SHIM
Restart=on-failure

[Install]
WantedBy=default.target
EOF
                mv -f "$tmp" "$UNIT_FILE"
                trap - EXIT
            )
            systemctl --user daemon-reload
            systemctl --user enable bacmap-web.service >/dev/null 2>&1 || true
        fi
        ok "$(tf systemd_ok "bacmap-web.service")"
        info "$(tf systemd_linger "$(id -un)")"
    else
        info "$(t systemd_skip)"
    fi
fi

# ── start ───────────────────────────────────────────────────────────────────
if [ "$MODE" != "mcp" ]; then
    step "$(t start_step)"
    start_now=1
    if [ "$NO_START" = "1" ]; then start_now=0; fi
    if [ "$ASSUME_YES" != "1" ] && have_tty && [ "$NO_START" = "0" ]; then
        ask_yn "$(t start_q)" y || start_now=0
    fi
    if [ "$start_now" = "1" ]; then
        if [ "$DRY_RUN" = "1" ]; then
            info "$C_DIM+\$ bacmap-web -D$C_RESET"
        else
            # stop a previous daemon first so the new config takes effect
            "$CLI_SHIM" stop >/dev/null 2>&1 3>&- 4>&- || true
            "$WEB_SHIM" -D >/dev/null 2>&1 3>&- 4>&- || true
            info "$(tf start_wait "$URL")"
            up=0
            i=0
            while [ "$i" -lt 30 ]; do
                if curl -fsS -o /dev/null --max-time 2 "$HEALTH_URL"; then up=1; break; fi
                sleep 1; i=$((i + 1))
            done
            if [ "$up" = "1" ]; then
                ok "$(t start_ok)"
            else
                warn "$(tf start_fail "$HOME/.local/share/bacmap/web.log")"
            fi
        fi
    else
        info "$(t start_skip)"
    fi
fi

# ── databases ───────────────────────────────────────────────────────────────
step "$(t db_step)"
if [ "$SKIP_DB" = "0" ]; then
    info "$(tf db_profile "$DB_PROFILE")"
    if ! run_with_progress "$(t db_progress)" "$PIXI" run --manifest-path "$INSTALL_DIR/pixi.toml"         python "$INSTALL_DIR/scripts/setup_databases.py"         --profile "$DB_PROFILE" --species "$TYPING_SPECIES" --typing-mode "$TYPING_MODE" --yes; then
        warn "$(t db_failed)"
    fi
    info "$(t db_more)"
else
    info "$(t db_skip)"
fi


# ── install metadata（bacmap update 靠它定位 checkout） ─────────────────────
json_escape() {
    local s="$1" bs='\' dq='"'
    s=${s//"$bs"/"$bs$bs"}
    s=${s//"$dq"/"$bs$dq"}
    s=${s//$'\n'/\\n}
    s=${s//$'\r'/\\r}
    s=${s//$'\t'/\\t}
    printf '%s' "$s"
}
if [ "$DRY_RUN" = "0" ]; then
    INSTALL_META_HOME="${BACMAP_HOME:-$HOME/.local/share/bacmap}"
    reject_symlink "$INSTALL_META_HOME/install.json"
    mkdir -p "$INSTALL_META_HOME"
    (
        tmp=$(mktemp "$INSTALL_META_HOME/.install.json.XXXXXX")
        trap 'rm -f "$tmp"' EXIT
        cat >"$tmp" <<EOF
{
  "repo_dir": "$(json_escape "$INSTALL_DIR")",
  "repo_url": "$(json_escape "$REPO_URL")",
  "mode": "$(json_escape "$MODE")",
  "installed_at": "$(date -u '+%Y-%m-%dT%H:%M:%SZ')",
  "installer": "$(json_escape "$INSTALLER_VERSION")"
}
EOF
        mv -f "$tmp" "$INSTALL_META_HOME/install.json"
        trap - EXIT
    )
fi

# ── doctor ──────────────────────────────────────────────────────────────────
if [ -z "${BACMAP_SKIP_DOCTOR:-}" ]; then
    step "$(t doctor_step)"
    bacmap_dry doctor || true
fi

# ── summary ─────────────────────────────────────────────────────────────────
step "$(t summary)"
if [ "$MODE" != "mcp" ]; then
    ok "$(tf sum_url "$URL")"
    if [ "$MODE" = "lab" ]; then info "$(t sum_login_users)"; else info "$(t sum_login)"; fi
else
    info "$(tf sum_mcp "$CLI_SHIM")"
fi
if [ "$MODE" = "mcp" ]; then info "$(t sum_cmds_mcp)"; else info "$(t sum_cmds)"; fi
if [ "$TAXONOMY_INSTALLED" = "1" ]; then info "$(t sum_taxonomy)"; fi
if [ "$SKIP_DB" = "1" ]; then
    info "$(t sum_db_skip)"
else
    _db_species="$TYPING_SPECIES"
    [ "$DB_PROFILE" = "core" ] && _db_species="-"
    info "$(tf sum_db_profile "$DB_PROFILE" "$_db_species")"
    info "$(tf sum_typing "$TYPING_MODE" "$_db_species")"
    info "$(t db_more)"
fi
if [ -d "$INSTALL_DIR/.git" ] && [ "$HAVE_GIT" = "1" ]; then
    info "$(t sum_upgrade)"
else
    info "$(t sum_upgrade_tarball)"
fi
info "$(t sum_docs)"
if [ "$DRY_RUN" = "1" ]; then warn "$(t dry_run)"; fi
