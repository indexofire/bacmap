# bacmap console（Vue 3 + Vite）

`/console/` 的暗色控制台。构建产物提交在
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
├── public/favicon.svg
├── src/
│   ├── api.ts              # /api/v1 客户端（cookie + CSRF）
│   ├── router.ts           # /console/ 下的客户端路由
│   ├── types.ts
│   ├── components/         # AppShell / 状态徽章 / 图标 / 提交抽屉 / Toast
│   ├── composables/        # 轮询、Toast
│   ├── lib/                # ECharts 按需加载、格式化
│   ├── styles/             # tokens.css + app.css + themes/（内置主题）
│   ├── themes.ts           # 内置主题注册表（名称/顺序/色板）
│   └── views/              # Dashboard/Tasks/TaskDetail/Plans/Samples/GOM/Research/.../Search
└── vite.config.ts          # base=/static/console/，outDir=../src/.../static/console
```

## 主题

- 默认 **INK 2.0 生物发光观测台**：`tokens.css` 定义深海墨绿画布、荧光黄绿交互光与
  水青/琥珀/珊瑚数据色；`styles/themes/ink.css` 提供暗色专属氛围、发光和轨道英雄区细节
  （全部限定在 `:root[data-theme="dark"]`）。
- 其余内置主题：`styles/themes/light.css`、`styles/themes/gray.css`（CONCRETE 保留海报首页）、
  `styles/themes/mist.css`（水彩浅色）。
- 新增内置主题：在 `themes.ts` 注册元数据，并新增 `styles/themes/<id>.css`；
  `main.ts` 显式 import。图表从 CSS token 读取颜色，不需要按主题改组件。
- 第三方主题：管理员在设置中上传 zip（`theme.json` + `theme.css`），服务端校验
  CSS 作用域和外联资源；详见 `docs/guide/themes.md`。

## 设计约束

- 继承根目录 `DESIGN.md`（v1.10.96 起）：生物发光观测台方向——深墨绿画布、荧光黄绿强调、
  数据色与六态语义徽章、编辑体衬线点睛、等宽仪器读数、轨道式仪表盘英雄区与分屏登录页；
  全站图标体系包括每页标题图标磁贴、卡片/分区图标、状态/计划/门禁图标徽章、任务类型图标
  磁贴、侧栏分组图标、顶栏首页图标及全部操作按钮图标。
- 零外联：系统字体栈、内联 SVG 图标/BrandMark/轨道图、本地 CSS/JS；无 CDN/webfont。
- 状态不只靠颜色：徽章始终带中文标签；running 的呼吸点是增强信号。
- 键盘可达：skip link、`:focus-visible`、表单 label、原生确认对话框；
  `prefers-reduced-motion` 下停用非必要动画（含英雄区轨道与登录页轨道）。
- 只读展示与写操作分离：任务提交/审批/记录都走 `/api/v1` + CSRF，不直接改库。
- 任务提交抽屉（`TaskDrawer.vue`）参照 AI 助手的直角右侧栏：无圆角面板与控件、占满整个
  窗口高度（覆盖顶栏，提交任务无需顶栏可见）、紧凑顶栏；任务类型/测序数据来源/筛查数据库
  使用按钮组与 chips（筛查库只显示已安装库，管理员默认选择也过滤为已安装项），模板下载/
  上传/移除为按钮；说明文字只放在元素的 hover `title`，页面内联只保留错误与加载/文件状态。
- 任务页提供 XLSX 测序数据登记表模板下载与上传（`GET /api/v1/sample-sheet/template.xlsx` /
  `POST /api/v1/sample-sheet/import`）；上传只创建带 `sample_sheet_id` 的 `analyze` 任务，
  登记仍在任务首步完成，不在上传接口直接改 `samples.tsv`。

## CI

`.github/workflows/ci.yml` 的 `web` job 会：

1. `pixi run -e web web-install`
2. `pixi run -e web web-build`
3. `git diff --exit-code -- src/bacmap/interfaces/web/static/console`

因此修改前端后必须提交重新构建的 `static/console` 产物。
