# bacmap Web Console Design System (DESIGN.md)

> Scope: `src/bacmap/interfaces/web/` static shell and `frontend/` Vue 3 console.
> Hard constraint: local single-machine deployment, **zero remote network assets** (ADR-16) — no
> CDN, no remote font requests, no external icons or images. Self-hosted OFL-1.1 Latin and
> monospace WOFF2 fonts are bundled locally into `/console/assets/` at build time and served from
> `'self'` (`font-src 'self'`); CJK text relies on local system serif/sans/mono stacks. Node is a
> build-time tool only (ADR-01).
> This document is the single source of truth for visual decisions: every colour, type size,
> spacing step, and component pattern in the console must trace back to a token in §2–§4. Extend
> those tables first, then use the token.

## 1. Design Direction — “FOLIO · Editorial Research Journal” (v1.10.112)

The bacmap console is designed as a **local pathogen-genomics research journal** at `/console/`.
Its visual language draws from Stripe Press and academic monograph typography: warm archival paper
surfaces, deep ink typography, a single vermilion editorial-annotation accent, hairline rules
instead of nested boxes, authoritative optical-sized serif display headings, and tabular monospace
instrument readouts.

The signature moment a visitor remembers: the **Front Page Dashboard** — a masthead dateline, a
live serif headline composed from real task telemetry, an editorial lede, an unboxed rule-divided
KPI data ribbon, an asymmetric 8/4 column grid (lead approvals/tasks beside a running wire of live
events), and numbered figures (`图 1 · …`) styled with italic serif captions.

Secondary signature moments:

- **Split-screen editorial login**: left column carries a 64px serif manifesto, a delicate
  single-draw inline SVG phylogenetic tree/colony plate, and a colophon footer; right column holds
  a calm archival access card.
- **Unboxed data rhythms**: hairline dividers, sticky overline table headers, tabular figures,
  and an article-with-margin-notes (`8/4` sticky `<aside>`) reading layout on every detail view.
- **Tactile colophon chrome**: a quiet sidebar colophon (`LOCAL NODE` dot, mode, version) and a
  frosted translucent top bar whose hairline border appears only once the reading column scrolls.
- **Two curated built-in themes**: **FOLIO** (`light`, default archival paper) and **FOLIO NIGHT**
  (`dark`, warm charcoal night-reading paper). Legacy theme IDs `gray` and `mist` remain reserved
  aliases that transparently resolve to `light`. Third-party administrator-installed ZIP themes
  continue to override semantic tokens through the validated CSS pipeline.

### 1.1 Source files

| Layer | File |
| --- | --- |
| Self-hosted WOFF2 `@font-face` declarations (Latin + mono, OFL-1.1) | `frontend/src/styles/fonts.css` |
| Bundled font license notices (OFL-1.1 full text) | `frontend/licenses/FONTS.md` |
| Base semantic tokens for the default FOLIO (`light`) theme | `frontend/src/styles/tokens.css` |
| Shared layout, editorial components, and responsive rules | `frontend/src/styles/app.css` |
| Explicit `light` theme hook & paper grain toggle | `frontend/src/styles/themes/light.css` |
| FOLIO NIGHT (`dark`) semantic overrides & dark-specific detail | `frontend/src/styles/themes/night.css` |
| Theme registry, metadata, and legacy alias map | `frontend/src/themes.ts` |
| First-paint theme application (console + legacy pages) | `frontend/public/theme-init.js`, `src/bacmap/interfaces/web/static/js/theme-sync.js` |
| Floating popover primitive (`@floating-ui/dom`) | `frontend/src/components/Popover.vue` |
| Shell, brand wordmark, split login, front-page dashboard | `components/AppShell.vue`, `components/BrandMark.vue`, `views/LoginView.vue`, `views/DashboardView.vue` |

`frontend/src/main.ts` imports `fonts.css` first, followed by `tokens.css`, `app.css`,
`themes/light.css`, and `themes/night.css`.

## 2. Color

### 2.1 Base palette — FOLIO (`light`, default) & FOLIO NIGHT (`dark`)

All body and UI text combinations meet WCAG 2.1 AA (≥ 4.5:1). Primary buttons use the ink token
pair (`--ink` / `--on-ink`), keeping `--accent` focused on editorial highlights, active indicator
bars, links, focus outlines, and chart accents.

| Token | FOLIO (`light`, default) | FOLIO NIGHT (`dark`) | Role |
| --- | --- | --- | --- |
| `--bg` | `#f6f3ec` | `#121110` | Page canvas (warm archival paper / warm charcoal) |
| `--panel` | `#fbf9f4` | `#171614` | Sidebar, drawers, modals, sticky table headers |
| `--surface` | `#fffdf8` | `#1c1b18` | Primary cards, inputs, panels |
| `--surface-raised` | `#ffffff` | `#23211d` | Popovers, toasts, elevated controls |
| `--surface-hover` | `#efeadf` | `#2a2823` | Row and navigation hover wash |
| `--surface-inset` | `#f1ece2` | `#151412` | Recessed fields, search wells, segmented tracks |
| `--surface-soft` | `rgba(22, 21, 15, 0.02)` | `rgba(242, 237, 227, 0.03)` | Subtle surface tint |
| `--surface-faint` | `#f0ebe1` | `#25231f` | Inline code chips, skeleton base |
| `--surface-track` | `#e9e3d6` | `#2c2a25` | Progress bar tracks |
| `--surface-sheen` | `rgba(180, 55, 31, 0.06)` | `rgba(240, 112, 79, 0.09)` | Skeleton shimmer highlight |
| `--text-1` | `#16150f` | `#f2ede3` | Primary ink (titles, KPI values, key cells) |
| `--text-2` | `#3b3a33` | `#cfc8ba` | Body copy and table cell text |
| `--text-3` | `#5f5d54` | `#a59e90` | Subtitles, overlines, captions, secondary metadata |
| `--text-4` | `#6f6c62` | `#8c8577` | Muted timestamps, placeholders, subtle labels |
| `--ink` | `#16150f` | `#f2ede3` | Primary CTA button fill |
| `--on-ink` | `#fbf9f4` | `#16150f` | Text/icon on `--ink` primary CTA |
| `--accent` | `#b4371f` | `#f0704f` | Vermilion editorial highlight, active rule, focus |
| `--accent-hover` | `#962a15` | `#ff8a6b` | Accent hover state |
| `--accent-soft` | `rgba(180, 55, 31, 0.09)` | `rgba(240, 112, 79, 0.14)` | Tinted pills, active callouts, selections |
| `--accent-line` | `rgba(180, 55, 31, 0.32)` | `rgba(240, 112, 79, 0.38)` | Accent hairline border |
| `--on-accent` | `#fffaf3` | `#1a0d08` | Text on `--accent` fill |
| `--link` | `#a3311b` | `#f58a6c` | Inline links and interactive text |
| `--border` | `#e2dccf` | `rgba(242, 237, 227, 0.10)` | Card borders and major horizontal rules |
| `--border-subtle` | `#ece6da` | `rgba(242, 237, 227, 0.06)` | Table row dividers and internal rules |
| `--border-strong` | `#cbc3b1` | `rgba(242, 237, 227, 0.20)` | Emphasized rules and interactive borders |
| `--control-border-hover` | `#b9b09c` | `rgba(242, 237, 227, 0.30)` | Control hover border |
| `--focus-ring` | `rgba(180, 55, 31, 0.22)` | `rgba(240, 112, 79, 0.28)` | Focus halo on inputs/controls |
| `--topbar-bg` | `rgba(246, 243, 236, 0.82)` | `rgba(18, 17, 16, 0.82)` | Frosted sticky top bar |
| `--scrim` | `rgba(22, 21, 15, 0.38)` | `rgba(0, 0, 0, 0.62)` | Overlay backdrop |
| `--code-bg` | `#f1ece2` | `#141311` | Code and JSON blocks |

A subtle archival paper grain overlay (`body::before`, inline SVG `feTurbulence` data URI at
`opacity: 0.035`, `pointer-events: none`) is enabled in FOLIO light mode and disabled in FOLIO
NIGHT and `@media print`.

### 2.2 Categorical chart palette

Read dynamically at runtime by `frontend/src/lib/themeColors.ts` whenever the active theme
changes:

| Token | FOLIO (`light`) | FOLIO NIGHT (`dark`) | Editorial hue |
| --- | --- | --- | --- |
| `--chart-1` | `#1f3a5f` | `#8fb3e0` | Prussian ink blue |
| `--chart-2` | `#b4371f` | `#f0704f` | Vermilion |
| `--chart-3` | `#b7862b` | `#e0b25a` | Ochre gold |
| `--chart-4` | `#5d7f5a` | `#93b58c` | Sage olive |
| `--chart-5` | `#2f7f86` | `#6cc3c9` | Mineral teal |
| `--chart-6` | `#7b4b8a` | `#c39ad1` | Aubergine |
| `--chart-7` | `#a39171` | `#c9b994` | Warm stone |
| `--chart-accent-soft` | `#e9c9bd` | `#4c2b22` | Soft highlight wash |

Legacy `--glow-*` tokens are preserved as aliases onto the editorial data hues so third-party
themes and older view rules remain valid.

### 2.3 Status semantics (six task states)

Every status carries a four-token tuple (`dot`, `text`, `bg`, `line`). In FOLIO light mode,
`text` is deepened for ≥ 4.5:1 legibility on tinted backgrounds; `bg` sits at ~8–9% alpha and
`line` at ~28–30% alpha.

| State | FOLIO `dot` / `text` | FOLIO NIGHT `dot` / `text` |
| --- | --- | --- |
| `ok` / `succeeded` / `confirmed` | `#2f7d4f` / `#1f5c39` | `#58b982` / `#8ce0ae` |
| `fail` / `failed` / `rejected` | `#b42318` / `#8c1b12` | `#ef6a62` / `#f8a29c` |
| `await` / `awaiting_approval` | `#b7791f` / `#7d500d` | `#e2ad54` / `#f5cf8b` |
| `running` | `#2759a8` / `#1d4482` | `#6ea6ea` / `#a2c8f7` |
| `pending` | `#8a877c` / `#54524a` | `#9e988c` / `#c4beb2` |
| `cancel` / `cancelled` | `#6e6a60` / `#545149` | `#878176` / `#b2aca0` |

### 2.4 Built-in themes & legacy alias mapping

| Theme ID | Display Name | Description | Color Scheme | Behavior |
| --- | --- | --- | --- | --- |
| `light` (default) | **FOLIO** | 期刊纸本 | `light` | Base tokens in `tokens.css` + `themes/light.css` |
| `dark` | **FOLIO NIGHT** | 夜读 | `dark` | Scoped overrides in `themes/night.css` |
| `gray` (alias) | — | Mapped to `light` | `light` | Reserved ID in `LEGACY_THEME_ALIASES`; persisted preference auto-migrates to `light` |
| `mist` (alias) | — | Mapped to `light` | `light` | Reserved ID in `LEGACY_THEME_ALIASES`; persisted preference auto-migrates to `light` |
| `system` | 跟随系统 | OS preference | auto | Resolves to `dark` or `light` |

## 3. Typography

Zero remote font requests (ADR-16). Latin and monospace WOFF2 files are self-hosted via Vite from
`@fontsource-variable/newsreader`, `@fontsource-variable/instrument-sans`, and
`@fontsource/ibm-plex-mono` (Latin subsets only, ~360 KB total, OFL-1.1 in
`frontend/licenses/FONTS.md`). CJK glyphs fall through to local system serif/sans/mono stacks.

- `--font-display`: `"Newsreader", "Songti SC", "Noto Serif CJK SC", "Source Han Serif SC", "STSong", Georgia, serif`
- `--font-editorial`: `var(--font-display)` (kept for backward compatibility)
- `--font-sans`: `"Instrument Sans", "PingFang SC", "Hiragino Sans GB", "Noto Sans CJK SC", "Microsoft YaHei", system-ui, sans-serif`
- `--font-mono`: `"IBM Plex Mono", ui-monospace, "SFMono-Regular", Menlo, "Noto Sans Mono CJK SC", monospace`

### Type scale & roles

| Token | Size | Usage |
| --- | --- | --- |
| `--fs-2xs` | `11px` | Overlines (`font-weight: 600; letter-spacing: 0.12em; text-transform: uppercase`), table headers, colophon |
| `--fs-xs` | `12px` | Mono metadata, timestamps, chips, badges, compact hints |
| `--fs-sm` | `13px` | Table cells, nav items, buttons, italic serif figure captions |
| `--fs-body` | `14.5px` | Default UI & editorial body copy (`line-height: 1.65`) |
| `--fs-md` | `16px` | Subheads, drawer titles |
| `--fs-lg` | `20px` | Section headings, card serif titles (`18px–20px`) |
| `--fs-xl` | `26px` | Secondary display titles, wordmark |
| `--fs-2xl` | `34px` | Large numerals, compact display headings |
| `--fs-display` | `44px` | Page masthead H1 (`font-variation-settings: "opsz" 60`, weight `480–520`, `-0.015em` tracking, `1.08` line-height; `30px` on mobile) |
| `--fs-hero` | `64px` | Login editorial manifesto and front-page lead headlines |

All numeric readouts, tables, and KPI values set `font-variant-numeric: tabular-nums lining-nums`.

## 4. Spacing, Radius, Elevation and Motion

### 4.1 Spacing (4px base)

`--sp-1: 4px`, `--sp-2: 8px`, `--sp-3: 12px`, `--sp-4: 16px`, `--sp-5: 20px`, `--sp-6: 24px`,
`--sp-8: 32px`, `--sp-10: 40px`, `--sp-12: 48px`. Content column max-width `--content-max: 1360px`
with generous horizontal margins (`40px` desktop, `24px` tablet, `16px` mobile).

### 4.2 Radius

`--r-sm: 6px`, `--r-ctl: 8px`, `--r-card: 12px`, `--r-lg: 16px`. Task submission drawer
(`drawer--task`) stays square (`border-radius: 0`, full height `100dvh`) per its dock contract.

### 4.3 Elevation

Cards sit flat on the paper canvas with 1px hairline borders (`--card-shadow: none`). Floating
layers (popovers, command palette, modals, drawers, toasts) use
`--shadow-pop: 0 1px 0 rgba(22, 21, 15, 0.04), 0 18px 48px -18px rgba(22, 21, 15, 0.22)` (dark
theme deepens the drop shadow).

### 4.4 Motion

- Standard easing: `--ease-out: cubic-bezier(0.2, 0.7, 0.2, 1)`.
- Micro hover/focus transitions: `--t-micro: 140ms`.
- Page enter: fade + `translateY(6px)` over `220ms`; masthead and KPI cells stagger by `40ms`.
- Drawers & modals: `--t-panel: 260ms`.
- Focus-visible outline: `2px solid var(--accent)` with `outline-offset: 2px`.
- Global `@media (prefers-reduced-motion: reduce)` collapses all animations and transitions.

## 5. Shell and Navigation

### 5.1 Sidebar (`--sidebar-width: 248px`, collapsed rail `--sidebar-rail-width: 64px`)

- `--panel` paper column bounded by a single `1px solid var(--border)` right rule.
- Brand header: 26px serif `bacmap` wordmark + uppercase tracked sub-label
  `PATHOGEN GENOMICS · LOCAL` + rail collapse toggle.
- Navigation groups use overline section headers. Items are `36px` tall with `18px` stroke icons
  (`stroke-width: 1.5`). Active links use `--text-1`, `--surface-hover` fill, and a `2px`
  vermilion left rule.
- Footer **colophon**: compact 11px monospace line showing the live local-node indicator dot,
  storage mode, and console version, plus a subtle settings icon trigger. Account & theme actions
  live in the top-bar operator popover.

### 5.2 Top bar (`--topbar-height: 56px`)

- Sticky translucent `--topbar-bg` with `backdrop-filter: blur(12px) saturate(1.2)`. Its bottom
  hairline border appears only after `.main` scrolls past `4px` (`.topbar--scrolled`).
- Left: editorial breadcrumbs separated by an italic serif `/` (`.crumbs__sep`).
- Right: search-styled command palette trigger (`搜索或跳转…` + `⌘K` / `Ctrl K` keycap),
  vermilion pending-approval pill when approvals > 0, ink primary `新建任务` CTA, AI assistant
  drawer toggle, and operator avatar menu backed by `components/Popover.vue` (`@floating-ui/dom`:
  quick FOLIO/NIGHT switch, Settings modal, Login/Logout).

### 5.3 Page masthead (`.pagehead`)

- Editorial overline (section label in uppercase vermilion with inline 14px `.pagehead__icon`) →
  serif H1 (`--fs-display`, `30px` on mobile) → subtitle (`15px`, `--text-3`, max `64ch`) →
  right-aligned action cluster. Anchored by a bottom hairline rule with `32px` bottom margin.

## 6. Components and Page Archetypes

### 6.1 Cards, sections & figures

- `.card`: `--surface` fill, `1px solid var(--border)`, `12px` radius, flat (no shadow).
  `.card__title` uses serif `18px` (`weight 520`), `.card__head` separated by a bottom rule.
- `.figure` / `figcaption`: numbered chart plates using CSS counter `folio-figure` (`图 N · …`)
  in 13px italic serif (`--text-3`).

### 6.2 KPI data ribbon (`.kpi-grid` / `.kpi`)

- Unboxed horizontal data band: cells separated by vertical hairlines rather than individual
  card boxes (wrapping cleanly to a 2-column hairline grid below `900px`).
- `.kpi__label`: overline; `.kpi__value`: 44px serif (`--fs-display`), tabular numerals;
  `.kpi__foot`: 12px mono. Semantic alert classes color the numeral only. `.kpi--link` reveals a
  vermilion bottom rule and gliding arrow on hover/focus.

### 6.3 Buttons, chips, controls & popovers

- `.btn`: `36px` tall, `8px` radius. `.btn--primary` = `--ink` fill + `--on-ink` text (lifts 1px
  on hover); `.btn--ghost` = transparent + hairline border; `.btn--danger` = fail border, fills
  on hover; `.link-btn` = vermilion text with hover underline; `.icon-btn` = `32px` square.
- `.input`, `.select`, `.textarea`: `38px` min-height, `8px` radius, `--surface` fill, focus
  border `--accent` + `3px` `--focus-ring`.
- `.chip`: pill hairline; active state flips to `--ink` / `--on-ink`.
- `.segmented`: paper recessed trough (`--surface-inset`) with raised `--surface-raised` active
  thumb.
- `Popover.vue`: floating menu positioned via `@floating-ui/dom` (`computePosition`, `autoUpdate`,
  `offset`, `flip`, `shift`), closing on `Escape` and outside click, restoring trigger focus.

### 6.4 Tables, badges, empty states, overlays & toasts

- `.table`: sticky `--panel` overline headers, `44px` rows (`34px` in compact density), hairline
  dividers, `--surface-hover` wash, right-aligned monospace `.num` columns, weight-560 lead cell.
  Mobile (`≤640px`) collapses into stacked `data-label` cards.
- `.badge`: pill with 6px status dot + state icon + Chinese label in `11.5px / 560`.
- `.empty`: delicate hairline inline SVG petri-dish/colony motif + serif title + calm guidance.
- `.drawer` slides in over `260ms`; `.modal` uses `16px` radius over `--scrim` + 6px blur;
  `CommandPalette` is `640px` wide with 18px input and serif group headings; `ToastHost` stacks
  bottom-right `--surface-raised` cards with a `3px` status left bar.
- **Task submission drawer (`drawer--task`, v1.10.98–104)** preserves its square full-height
  (`border-radius: 0; top: 0; height: 100dvh;`) dock contract, button-group/chip controls,
  hover-only `title` tooltips (no `.field__hint`), `SpeciesCombobox` + `CurateCandidatePanel`
  preview flow, installed-only screening databases, and species/validation selectors.

### 6.5 Page archetypes

- **Front Page Dashboard (`DashboardView.vue`)**: dateline overline (`仪表盘 · YYYY年M月D日 · 星期X · 本地节点 vX`) → editorial serif lead headline (`让每个碱基，皆有迹可循`) → live archive lede → KPI data ribbon → 12-column asymmetric layout (`8` cols approvals/recent tasks, `4` cols live event wire) → numbered `<figure>` ECharts plates.
- **List Views**: masthead → sticky filter toolbar (search, filter chips, sort/column menu, mono total count) → editorial hairline table → redesigned `Pager.vue` (serif page numerals, arrow prev/next).
- **Article + Margin-Notes Detail Views**: masthead with mono `LongId` + status badge → `8/4` `.article-grid` (main reading column with serif `h2` sections & numbered figures; sticky right `.article-aside` metadata `<dl>`, actions, and cross-links; collapses to single column below `1100px`).
- **Editorial Chat (`ChatView` / `ChatWorkspace` / `ChatDrawer`)**: `720px` centered reading measure; assistant prose flows directly on the paper without bubbles (serif Markdown headings); user prompts appear as hairline paper cards; pinned `16px`-radius composer; AG-UI cards styled as overline editorial insets.
- **Settings & Graph Canvas (`Admin*`, `DagView`)**: sectioned settings layout; pipeline & DAG canvases render on dot-grid drafting paper (`radial-gradient`), index-card nodes with mono port labels, `1.5px` ink Bézier edges, and vermilion selection highlights.

## 7. Responsive Behavior

- **≥1280px**: `248px` sidebar (or `64px` collapsed rail), `40px` content gutters, 12-column
  asymmetric dashboard/article grids, single-row KPI ribbon.
- **≤1100px**: article detail views collapse margin notes below main content; dashboard grid
  stacks cleanly.
- **≤900px**: sidebar transitions to slide-over drawer; tablet gutters `24px`; KPI ribbon wraps
  to 2 columns.
- **≤640px**: `16px` gutters; `30px` masthead title; touch targets expand to `40–42px`; tables
  render as stacked key-value cards; login showcase collapses to a top banner.

## 8. Accessibility and Locality Constraints

- WCAG 2.1 AA contrast (≥ 4.5:1) verified across FOLIO and FOLIO NIGHT palettes.
- Colour is never the sole indicator: badges pair dots, icons, and Chinese labels; charts carry
  titles and accessible captions.
- Full keyboard navigation: skip link, `⌘K` / `Ctrl K` and `/` command palette, `Esc` overlay
  dismissal, focus restoration in popovers/dialogs, `2px` vermilion `:focus-visible` outlines.
- `prefers-reduced-motion: reduce` disables all entrance staggers, hover lifts, and SVG draws.
- Zero remote assets: bundled OFL-1.1 WOFF2 fonts served from `'self'`, inline SVG icons and
  editorial illustrations, validated CSS-only third-party themes, enforced by CSP (`font-src 'self'`).

## 9. Accepted Debt

| Item | Why accepted | Exit |
| --- | --- | --- |
| Legacy `/research` Jinja pages and standalone HTML reports use system serif/sans stacks | Standalone reports must remain self-contained single-file HTML without embedded binary font payloads; Jinja write pages are legacy | Keep single-file reports system-font; retire Jinja shell when research write flows move into SPA |
| Third-party themes are validated CSS, not executable plugins | Keeps zero-network CSP and report sandbox intact | Separate plugin sandbox + security review |
| CJK glyphs rely on local OS fonts rather than bundled CJK WOFF2 subsets | Bundling CJK font subsets would add several MB to the repository | Revisit only if deployment targets lack CJK system fonts |
| Some secondary views retain small scoped layout helpers | CSP allows `style-src 'unsafe-inline'`; scripts remain `'self'` | Continue consolidating recurring patterns into `app.css` |
