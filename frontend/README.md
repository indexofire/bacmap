# bacmap console（Vue 3 + Vite）

`/console/` 的 **FOLIO** 编辑出版风控制台（浅色默认 + 暗色 FOLIO NIGHT）。构建产物提交在
`src/bacmap/interfaces/web/static/console/`，由 FastAPI 直接托管；**运行期不需要
Node/Bun**（ADR-01）。Node 只用于开发与构建。

## 开发

```bash
pixi run -e web web-install     # npm ci（首次或 lockfile 变化后）
pixi run -e web web-dev         # Vite dev server（默认 5173）
pixi run -e web web-build       # vue-tsc + vite build → static/console
```

Node 版本固定为 26.x（`pixi.toml` 的 `nodejs = "26.*"` + `package.json` 的 `engines`，补丁版本由
`pixi.lock` 锁定）。单独用系统 Node 也可以（需 26.x，否则 npm 会给出 engines 警告且构建产物
可能与 CI 不一致）：`npm ci && npm run dev|build`。

构建产物在 `.gitattributes` 中标记为 `linguist-generated -diff merge=binary`：`git diff` 只显示
“Binary files differ”，合并冲突时不做文本合并——解决方式是重新 `web-build` 后提交。

## 结构

```text
frontend/
├── index.html
├── licenses/FONTS.md       # 本地自托管字体 OFL-1.1 完整许可文本
├── public/favicon.svg
├── src/
│   ├── api.ts              # /api/v1 客户端（cookie + CSRF）
│   ├── router.ts           # /console/ 下的客户端路由
│   ├── types.ts
│   ├── components/         # AppShell / Popover / 状态徽章 / 图标 / 提交抽屉 / curate 候选面板 / 物种下拉 / Toast
│   ├── composables/        # 轮询、Toast、主题、全局提交抽屉（useTaskDrawer）
│   ├── lib/                # ECharts 按需加载、主题色提取、格式化
│   ├── styles/             # fonts.css + tokens.css + app.css + themes/（light.css / night.css）
│   ├── themes.ts           # 内置主题注册表与旧主题别名（gray/mist → light）
│   └── views/              # Dashboard/Tasks/TaskDetail/Plans/Samples/GOM/Baselines/Research/.../Search
└── vite.config.ts          # base=/static/console/，outDir=../src/.../static/console
```

## 主题

- **FOLIO**（`light`，默认）：`tokens.css` 在 `:root` 定义暖档案纸（`#f6f3ec`）、深墨（`#16150f`）与
  朱砂红强调（`#b4371f`）及分类图表调色板，配合 `styles/themes/light.css`。
- **FOLIO NIGHT**（`dark`）：`styles/themes/night.css` 提供暖炭黑（`#121110`）与朱红亮色（`#f0704f`），
  全部选择器严格限定在 `:root[data-theme="dark"]`。
- 旧主题别名：`gray`、`mist` 保留在 `themes.ts` 别名表与后端保留 ID 中，透明映射至 `light` 并自动迁移既有
  `localStorage` 偏好；旧 `ink.css`/`gray.css`/`mist.css` 已移除。
- 自托管字体：`styles/fonts.css` 从本地 `@fontsource-variable/newsreader`、`@fontsource-variable/instrument-sans`
  与 `@fontsource/ibm-plex-mono` 仅引入 6 个 Latin 子集 `.woff2`（约 361 KB，OFL-1.1），零外部网络请求。
- 新增内置主题：在 `themes.ts` 注册元数据，并新增 `styles/themes/<id>.css`；
  `main.ts` 显式 import。图表从 CSS token 读取颜色，不需要按主题改组件。
- 第三方主题：管理员在设置中上传 zip（`theme.json` + `theme.css`），服务端校验
  CSS 作用域和外联资源（不允许 `@font-face`）；详见 `docs/guide/themes.md`。

## 设计约束

- 继承根目录 `DESIGN.md`（v1.10.112 起）：**FOLIO 编辑出版风**——暖档案纸浅色优先 + 暖炭黑暗色、
  深墨印刷衬线标题、单一朱砂红交互强调、去框化细线 KPI 数据带、8/4 非对称证据阅读页、点阵绘图纸
  流程/DAG 画布、期刊头版仪表盘、宣言分屏登录页与出版级 404 版权页；仅引入无头定位库 `@floating-ui/dom`
  （用于 `Popover.vue`），全部 UI 组件自研。
- 零外联：本地打包 OFL 字体（仅 Latin 子集）+ 系统 CJK 字体栈、内联 SVG（图标/BrandMark/登录图版）；
  无 CDN/远程 webfont（ADR-16）。
- 状态不只靠颜色：徽章始终带中文标签；running 的呼吸点是增强信号。
- 键盘可达：skip link、`:focus-visible`、表单 label、原生确认对话框；
  `prefers-reduced-motion` 下停用非必要动画（含英雄区轨道与登录页轨道）。
- 只读展示与写操作分离：任务提交/审批/记录都走 `/api/v1` + CSRF，不直接改库。
- 任务提交抽屉（`TaskDrawer.vue`）参照 AI 助手的直角右侧栏：无圆角面板与控件、占满整个
  窗口高度（覆盖顶栏，提交任务无需顶栏可见）、紧凑顶栏；任务类型/测序数据来源/筛查数据库
  使用按钮组与 chips（筛查库只显示已安装库，管理员默认选择也过滤为已安装项），模板下载/
  上传/移除为按钮；说明文字只放在元素的 hover `title`，页面内联只保留错误与加载/文件状态。
  `analyze` 另含「鉴定与验证」两列原生下拉网格（`task-options`/`task-select`）：`species_mode`、
  `species_escalation`、`species_mode_max`、`taxonomy_validation`；每项首项为「部署默认」且空值
  不发送，只提交用户显式覆盖的选项。
- 抽屉里的 `curate` 是「范围 → 预览 → 提交」三步（v1.10.101）：`SpeciesCombobox.vue`（手绘 ARIA 1.2
  combobox，不引入组件库，选项来自 `/api/v1/species`）写 `scope.pathogen`，高级 JSON 折叠保留；
  `CurateCandidatePanel.vue` 由抽屉预览与任务详情审批页共用（`POST /api/v1/curate/preview` 与
  `GET /api/v1/tasks/{id}/baseline-candidate` 同一视图形状），交互模式下可内联补录元数据（走既有
  wetlab 接口，`replace=false` 合并）与切换代表运行；`empty_candidate` 时禁止提交。预览步骤抽屉
  加宽到 `min(760px, 100vw)`。
- 提交抽屉由 `AppShell.vue` 全局挂载（`composables/useTaskDrawer.ts`）：任务页与特征库页
  （`views/BaselinesView.vue`，v1.10.102）都经 `openTaskDrawer({ taskType, scope, onCreated })` 在
  **当前页**打开并可预填；`TaskDrawer` 的 `initial`/`initialSeq` props 负责应用预填。
- 特征库页：发布历史（`GET /api/v1/baselines`）、待签批/构建中的 curate 任务、版本详情
  （`?version=N`，复用 `CurateCandidatePanel` + 聚合统计快照）；`?new=<pathogen>` 深链接直接打开
  预填好的抽屉。服务端永不返回审批 `signature`，页面只显示发布人。
- 任务页提供 XLSX 测序数据登记表模板下载与上传（`GET /api/v1/sample-sheet/template.xlsx` /
  `POST /api/v1/sample-sheet/import`）；上传只创建带 `sample_sheet_id` 的 `analyze` 任务，
  登记仍在任务首步完成，不在上传接口直接改 `samples.tsv`。

## CI

`.github/workflows/ci.yml` 的 `web` job 会：

1. `pixi run -e web web-install`
2. `pixi run -e web web-build`
3. `git diff --exit-code -- src/bacmap/interfaces/web/static/console`

因此修改前端后必须提交重新构建的 `static/console` 产物。
