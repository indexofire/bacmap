# 控制台主题

Vue 控制台内置四套主题：

- **INK** —— 生物发光观测台（默认）：深海墨绿画布、荧光黄绿交互光、水青/琥珀/珊瑚数据色、
  编辑体衬线点睛、等宽仪器读数、实时轨道式首页英雄区、侧栏 LOCAL NODE 状态卡与分屏登录页；
  每页独立图标磁贴，状态徽章、任务类型标签与操作按钮全面图标化
- **PAPER** —— 清朗浅色文档风格
- **CONCRETE** —— 瑞士/粗野主义灰色模板（保留自己的海报式英雄区）
- **MIST** —— 水彩浅色主题：带纸感的卡片在淡紫纸面上，角部有水彩色晕（蓝 / 薰衣草 / 薄荷 /
  蜜桃 / 玫瑰），标题用衬线体；主色为蓝→紫渐变，状态各有专属色相（蓝 / 琥珀 / 翠绿 / 玫瑰 /
  石板灰），图表用六色分类调色板、渐变填充与圆角环形段（参考图：`frontend/theme.webp`）

在 **设置 → 主题** 中切换。选择存入 `localStorage`（`bacmap-theme`），并同步到
`bacmap-theme` cookie，独立 HTML 报告也会跟随同一主题。

## 内置主题（开发者）

在 `frontend/src/styles/themes/<id>.css` 新增主题 CSS，在
`frontend/src/themes.ts` 注册元数据，并在 `frontend/src/main.ts` import 该 CSS。
dark 使用 `tokens.css` 的基础 token；INK 专属氛围、发光与暗色细节在 `themes/ink.css`
（限定在 `:root[data-theme="dark"]`）；light/gray/mist 是主题文件。图表读取标准 CSS token，
因此内置主题只需要 CSS 和注册表元数据。用 `pixi run -e web web-build` 重新构建控制台；
完整视觉系统与 token 表见仓库根目录的 `DESIGN.md`。

图表配色来自主题而非 JavaScript：`lib/themeColors.ts` 读取 `--accent`、六个状态色
`--st-*-dot`，以及可选的分类调色板 `--chart-1` … `--chart-7`。基础 token 与 MIST 都定义了
完整调色板（MIST 使用自己的水彩色相），状态环、多色分布条与彩色物种计数标签都依赖这些
token；未定义的主题自动回落到 `--accent`。主题 CSS 不得引用外部资源（`@import`、
`url(http…)`、webfont）——控制台是离线优先的（ADR-16），并有契约测试把关。

## 第三方主题

第三方主题是**全局的、由管理员安装**：管理员上传一次主题包，所有用户都可以选择；
普通账号不能安装或删除主题。旧令牌/回环单机部署中，部署操作员保留原有的可信界面语义。

主题包存放在：

```text
$BACMAP_HOME/themes/<theme-id>/
├── theme.json
└── theme.css
```

不需要数据库迁移。备份 `$BACMAP_HOME` 时一并备份该目录即可。

### 主题包格式

上传 zip（最大 2 MiB），其中必须且只能包含 `theme.json` 与 `theme.css`，可以放在根目录，
也可以放在唯一的一层顶层目录内：

```text
ocean.zip
├── theme.json
└── theme.css
```

`theme.json`：

```json
{
  "schema": "bacmap.theme/1",
  "id": "ocean",
  "name": "Ocean",
  "description": "深海仪器面板",
  "author": "lab-ui",
  "version": "1.0.0",
  "color_scheme": "dark",
  "order": 100,
  "swatch": "#005577"
}
```

| 字段 | 含义 |
|---|---|
| `id` | 小写 slug，`[a-z][a-z0-9-]{1,31}`；保留值：`dark`、`light`、`gray`、`system` |
| `name` | 展示名称（1–60 字符） |
| `description` | 一行说明（≤240 字符） |
| `author` / `version` | 主题列表显示的来源信息 |
| `color_scheme` | `dark` 或 `light`；决定表单/滚动条配色与报告配色 |
| `order` | 主题列表排序；内置主题为 0、1、2 |
| `swatch` | 主题选择器使用的十六进制颜色 |

### CSS 约束

安装时会校验 CSS。CSS 必须限定在主题 ID 下，且不能访问网络：

- 每个选择器必须以 `:root[data-theme="<id>"]`、`html[data-theme="<id>"]` 或
  `[data-theme="<id>"]` 开头。
- 允许的 at-rule：`@media`、`@supports`、`@layer`、`@container`、`@keyframes`。
  keyframes 名称必须以 `<id>-` 开头。
- 拒绝 `@import`、`@font-face`、`@namespace` 和未知 at-rule。
- `url()` 只允许 `data:` URI 或 `#` 片段；外部图片、字体、样式表在安装期拒绝，
  运行期还会被控制台 CSP 拦截。
- 拒绝 `expression(...)`、`behavior`、`-moz-binding`、`javascript:` 和 `</style`。
- CSS 最大 512 KiB，manifest 最大 32 KiB。

建议从内置主题的 token 名开始。定义标准语义 token 后，卡片、图表、报告和状态徽章会自动跟随：

```css
:root[data-theme="ocean"] {
  color-scheme: dark;
  --bg: #05131f;
  --panel: #0a1e2e;
  --surface: #102a3d;
  --surface-raised: #14344a;
  --surface-hover: rgba(53, 182, 255, 0.08);
  --surface-inset: rgba(0, 0, 0, 0.24);
  --text-1: #eaf6ff;
  --text-2: #c6e2f2;
  --text-3: #89aec4;
  --text-4: #6f92a8;
  --accent: #35b6ff;
  --accent-hover: #58c6ff;
  --accent-soft: rgba(53, 182, 255, 0.14);
  --accent-line: rgba(53, 182, 255, 0.4);
  --link: #7fd4ff;
  --border: rgba(120, 190, 230, 0.22);
  --border-subtle: rgba(120, 190, 230, 0.12);
  --border-strong: rgba(120, 190, 230, 0.4);
  --topbar-bg: rgba(6, 24, 38, 0.88);
  --shadow-pop: 0 18px 48px rgba(0, 0, 0, 0.45);
  --chart-axis: var(--border);
  --chart-split: var(--border-subtle);
  --chart-tooltip-bg: var(--panel);
  --chart-tooltip-border: var(--border);
}

/* 可以做结构变化，但必须始终限定在主题作用域内。 */
:root[data-theme="ocean"] .card,
:root[data-theme="ocean"] .kpi {
  border-radius: 2px;
  border-color: var(--border-strong);
}
```

图表颜色在运行时从 CSS token 读取（`--accent`、`--text-2`、`--text-3`、
`--chart-axis`、`--chart-split`、`--chart-tooltip-bg`、`--chart-tooltip-border`、
`--st-*-dot`），第三方主题不需要改 JavaScript。

### 安装与删除

1. 打开控制台 **设置**。
2. 管理员点击 **安装第三方主题**，选择 zip。
3. 安装完成后主题立即出现在列表中并自动选中。
4. 点击已安装主题右侧的垃圾桶按钮删除；删除当前主题会回退到 INK。
   同 ID 主题不能直接覆盖安装，先删除旧版本。

直接打开报告（`/samples/<id>/report`）时，服务端会把已安装主题的 CSS 内联进报告；
报告保持自包含和 sandbox CSP。旧 Jinja 页面通过
`/api/v1/themes/<id>/theme.css` 加载同一份 CSS。

### 安全模型

主题是 CSS，不是可执行 JavaScript，运行在控制台同源 CSP 内。但 CSS 可以改变用户看到的内容，
因此安装仍是管理员操作。服务端会在写盘前校验主题包与 CSS；即使校验被绕过，CSP 也会阻断外部网络。
共享部署上不要安装不可信主题。
