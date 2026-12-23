# bacmap Web Console Design System (DESIGN.md)

> Scope: `src/bacmap/interfaces/web/` static shell and `frontend/` Vue 3 console.
> Hard constraint: local single-machine deployment, **zero external connections** (ADR-16) — no CDN,
> no webfonts, no external icons or images. All CSS, JS, icons and the favicon are served locally;
> Node is a build-time tool only (ADR-01).
> This document is the single source for visual decisions: every colour, type size, spacing step
> and component shape in the console must trace back to a token in §2–§4. Extend those tables
> first, then use the token.

## 1. Design Direction — “Bioluminescent Observatory” (v1.10.96 / INK 2.0)

The default console is a **local pathogen-genomics observatory** at `/console/`. Its visual
language is a deep blue-green ink instrument panel lit by chartreuse bioluminescence, with aqua,
amber and coral reserved for data and status. Editorial serif italics supply a scientific-journal
voice; monospace microcopy supplies instrument readouts.

The one thing a visitor remembers: the **orbital observatory hero** on the dashboard — concentric
sequencing rings, a travelling signal pulse and a central task dial surrounded by live strain,
genome-object and pending-approval telemetry. It is pure inline SVG/CSS: no images, no external
fonts, and its motion stops under `prefers-reduced-motion`.

Secondary signature moments:

- a **LOCAL NODE** card anchored in the sidebar (connection light + live mode + version) and a
  `LOCAL` beacon in the top bar reinforce the local-only promise;
- a **split-screen login**: editorial statement and orbit on the left, a focused glass access
  card on the right, collapsing to a compact banner above the form on narrow screens;
- an **icon-led wayfinding system**: every page head opens with a 56px glowing icon tile; every
  card/section title carries a contextual icon; status badges, plan badges, gate verdicts, task
  types, navigation groups, database tabs, stat strips and worklist KPI tiles use purpose-picked
  inline SVG icons rather than relying on colour alone;
- **instrument typography**: mono uppercase overlines, tabular numerals, hairline data tables and
  icon-titled sections with ink-specific light accents.

Built-in themes share the structural component system and override semantic tokens only:
**INK** (default, described here), **PAPER** (calm light document), **CONCRETE** (Swiss/brutalist
paper-and-ink, square corners, hard offsets, its own poster hero) and **MIST** (pastel watercolour
light). Theme IDs `dark`, `light`, `gray` and `mist` are stable contracts managed by
`frontend/src/themes.ts` and `frontend/src/styles/`.

### 1.1 Source files

| Layer | File |
|---|---|
| Base semantic tokens for the default INK theme | `frontend/src/styles/tokens.css` |
| Shared layout, components, hero and responsive rules | `frontend/src/styles/app.css` |
| INK atmosphere, light emissions and dark-specific detail | `frontend/src/styles/themes/ink.css` |
| Light overrides | `frontend/src/styles/themes/light.css` |
| CONCRETE overrides (brutalist) | `frontend/src/styles/themes/gray.css` |
| MIST overrides (watercolour) | `frontend/src/styles/themes/mist.css` |
| Theme registry / metadata | `frontend/src/themes.ts` |
| Shared brand mark, split login, dashboard hero | `components/BrandMark.vue`, `views/LoginView.vue`, `views/DashboardView.vue` |

`frontend/src/main.ts` imports `tokens.css`, `app.css` and the four theme sheets (INK last) so
dark-specific rules win over shared ones. `public/theme-init.js` applies the saved theme before
first paint.

## 2. Color

### 2.1 Base palette (INK, default)

| Role | Token | Value | Usage |
|---|---|---|---|
| Canvas | `--bg` | `#060a09` | Deep blue-green ink page background |
| Panel | `--panel` | `#090f0e` | Sidebar, top bar, modals and drawers |
| Surface | `--surface` | `#0d1513` | Cards, tables, KPI tiles |
| Raised surface | `--surface-raised` | `#13201c` | Toasts and elevated controls |
| Hover overlay | `--surface-hover` | `rgba(190, 255, 220, 0.055)` | Row / nav hover |
| Inset surface | `--surface-inset` | `rgba(1, 6, 5, 0.52)` | Inputs, search, code, chart wells |
| Soft surface | `--surface-soft` | `rgba(190, 255, 220, 0.024)` | Ghost buttons, local node, quiet fills |
| Faint surface | `--surface-faint` | `rgba(190, 255, 220, 0.065)` | Count chips, inline code |
| Track | `--surface-track` | `rgba(190, 255, 220, 0.075)` | Progress and distribution tracks |
| Text 1 | `--text-1` | `#f3f7ee` | Titles, primary values (**17.1:1** on surface) |
| Text 2 | `--text-2` | `#c9d6cd` | Body and table content (**12.3:1** on surface) |
| Text 3 | `--text-3` | `#90a399` | Secondary labels, hints, timestamps (**6.9:1** on surface) |
| Text 4 | `--text-4` | `#73867c` | Micro labels / decorative overlines (**4.8:1** on surface) |
| Accent (bioluminescence) | `--accent` | `#c6f36a` | Primary buttons, active nav, focus glow, hero dial |
| Accent hover | `--accent-hover` | `#d8ff8e` | Primary hover |
| Accent soft | `--accent-soft` | `rgba(198, 243, 106, 0.13)` | Active chips/tabs, icons, chart bar tops |
| Accent line | `--accent-line` | `rgba(198, 243, 106, 0.38)` | Active borders, focus outlines |
| On accent | `--on-accent` | `#0a1206` | Text/icons on accent fills (**14.9:1**) |
| Link | `--link` | `#b8ee98` | Links, sort indicators, secondary focus |
| Data aqua | `--glow-aqua` | `#5eead4` | Hero orbit, MLST distribution start |
| Data blue | `--glow-blue` | `#6fb7ff` | Charts / decorative data detail |
| Data amber | `--glow-amber` | `#ffc66d` | AMR distribution start |
| Data coral | `--glow-coral` | `#ff8a73` | Virulence distribution start |
| Data violet | `--glow-violet` | `#b8a7ff` | Serotype distribution accents |
| Data rose | `--glow-rose` | `#f0a6d0` | Chart palette extension |

Borders are tinted alpha lines rather than opaque grey:
`--border: rgba(190, 255, 220, 0.11)`, `--border-subtle: rgba(190, 255, 220, 0.065)`,
`--border-strong: rgba(190, 255, 220, 0.24)`, `--control-border-hover: rgba(198, 243, 106, 0.34)`.

Focus uses `--focus-ring: rgba(198, 243, 106, 0.26)` rendered as `0 0 0 3px var(--focus-ring)`;
inputs additionally shift their border to `--accent-line` with a soft outer glow.

### 2.2 Categorical chart palette

Charts read CSS tokens through `frontend/src/lib/themeColors.ts`; no JavaScript palette is
hard-coded per theme.

| Token | Value | Meaning |
|---|---|---|
| `--chart-1` | `#c6f36a` | Chartreuse (primary series, MLST end) |
| `--chart-2` | `#5eead4` | Aqua |
| `--chart-3` | `#ffc66d` | Amber (AMR) |
| `--chart-4` | `#ff8a73` | Coral (virulence) |
| `--chart-5` | `#b8a7ff` | Violet (serotypes) |
| `--chart-6` | `#6fb7ff` | Blue |
| `--chart-7` | `#f0a6d0` | Rose |
| `--chart-accent-soft` | `#e4ffb0` | Gradient top for bars |

Chart axes and tooltips draw from `--chart-axis`, `--chart-split`, `--chart-tooltip-bg` and
`--chart-tooltip-border`.

### 2.3 Status semantics (six task states)

Badges always pair a coloured dot with a Chinese label — colour is never the only encoding.
Text/dot contrast on the tinted surfaces is ≥7:1; dots and labels remain distinguishable for
colour-blind users (running blue, awaiting amber, succeeded green, failed coral/red, pending and
cancelled neutral).

| State | Dot | Text | Background | Border |
|---|---|---|---|---|
| `pending` | `#8ca199` | `#b3c4bc` | `rgba(140,161,153,0.12)` | `rgba(140,161,153,0.28)` |
| `running` | `#63b3ff` | `#93c9ff` | `rgba(99,179,255,0.13)` | `rgba(99,179,255,0.32)` |
| `awaiting_approval` | `#f4bd5c` | `#ffd98f` | `rgba(244,189,92,0.13)` | `rgba(244,189,92,0.34)` |
| `succeeded` | `#52d99a` | `#82f0b9` | `rgba(82,217,154,0.13)` | `rgba(82,217,154,0.32)` |
| `failed` | `#ff6b75` | `#ffa0a6` | `rgba(255,107,117,0.13)` | `rgba(255,107,117,0.34)` |
| `cancelled` | `#73877d` | `#9fb1a8` | `rgba(115,135,125,0.13)` | `rgba(115,135,125,0.28)` |

The running dot pulses (`2s ease-in-out`) and gains a soft glow in INK; waiting approvals use the
amber outline and a tinted gradient banner.

### 2.4 Other built-in themes

PAPER, CONCRETE and MIST override the semantic tokens above in their theme sheets (`--bg`,
`--panel`, `--surface*`, `--text-*`, `--accent*`, `--border*`, `--st-*`, shadows, radii). MIST also
defines its own full chart palette. CONCRETE hides the observatory hero and keeps its own
split-screen poster (`.gray-hero`), square corners and hard offset shadows. Third-party CSS themes
are restricted to selectors scoped under `[data-theme="<id>"]` and may not load external assets;
see `docs/guide/themes.md`.

## 3. Typography

All fonts are system stacks (offline, zero web fonts):

```css
--font-sans: -apple-system, BlinkMacSystemFont, "Segoe UI", "PingFang SC",
  "Hiragino Sans GB", "Microsoft YaHei", "Noto Sans CJK SC", "Source Han Sans SC",
  Roboto, sans-serif;
--font-display: "Avenir Next", -apple-system, BlinkMacSystemFont, "Segoe UI",
  "PingFang SC", "Hiragino Sans GB", "Microsoft YaHei", "Noto Sans CJK SC",
  "Source Han Sans SC", Roboto, sans-serif;
--font-editorial: "Iowan Old Style", "Palatino Linotype", Palatino, Georgia,
  "Songti SC", "Noto Serif CJK SC", serif;
--font-mono: "SFMono-Regular", "Cascadia Code", "JetBrains Mono", "IBM Plex Mono",
  ui-monospace, Menlo, Consolas, "Noto Sans Mono CJK SC", monospace;
```

- **Display / page titles** use `--font-display` at 680 weight, `clamp(26px, 3.4vw, 34px)`, tight
  leading (1.15). Hero headline uses `clamp(34px, 4vw, 56px)`; its second line switches to
  `--font-editorial` italic in accent colour.
- **Editorial accents** (hero/login italic lines, Latin serif moments) use `--font-editorial`;
  Chinese text falls back to the system serif stack when available.
- **Micro overlines** use `--font-mono`, 8–10px, 600 weight, 0.12–0.17em tracking, uppercase:
  `BACMAP // GENOMIC OBSERVATORY` above page titles (INK) and dashboard/login kickers.
- **Body** is 14px/1.6 on `--font-sans`; secondary hints are 12–13.5px; table cells are 13px.
- **Readouts** — IDs, timestamps, counts and chart labels use `--font-mono` with
  `font-variant-numeric: tabular-nums`. KPI values use `--font-display`, 640 weight,
  `clamp(26px, 2.6vw, 34px)`, `-0.04em` tracking.
- CJK headings keep neutral letter-spacing; negative tracking is applied only to Latin display
  faces (KPI numbers, brand wordmark).
- Long IDs use `overflow-wrap: anywhere`; IDs and timestamps in tables stay on one line where
  space allows (`white-space: nowrap`), with `.cell-trunc` ellipsis for long text cells.

## 4. Spacing, Radius, Elevation and Motion

### 4.1 Spacing (4px base)

`--sp-1:4 · --sp-2:8 · --sp-3:12 · --sp-4:16 · --sp-5:20 · --sp-6:24 · --sp-8:32 · --sp-10:40 · --sp-12:48`

Layout constants: `--sidebar-width: 252px`, `--sidebar-rail-width: 76px`, `--topbar-height: 68px`,
content padding `28px 32px 60px` on desktop (16px gutters on tablet/mobile), card body padding
22px, card header minimum height 58px, grid gaps 14–16px, page-head bottom rule with 22–24px
breathing room.

### 4.2 Radius

`--r-sm: 6px` · `--r-ctl: 10px` · `--r-card: 18px` · `--r-lg: 24px`

- Controls/buttons/inputs: 10px (small buttons 8px, chips/badges pill 999px).
- Cards and panels: 18px; dashboard hero: `calc(var(--r-card) + 6px)` = 24px; modals: 24px;
  drawers: 22px on the leading edge; **task submission drawer (`drawer--task`)**: 0 (square
  right dock matching the AI assistant, including square controls inside it).
- CONCRETE overrides these to sharp square corners; MIST raises cards to 20px.

### 4.3 Elevation

- Cards rely on hairline borders plus a layered shadow:
  `--card-shadow: 0 1px 0 rgba(255,255,255,0.035) inset, 0 24px 60px -38px rgba(0,0,0,0.95)`.
- Popovers/modals: `--shadow-pop: 0 32px 80px -16px rgba(0,0,0,0.72), 0 0 0 1px rgba(190,255,220,0.06)`.
- INK adds very soft chartreuse/aqua emission behind the hero, primary buttons and active nav;
  emission is accent-only, never used for body text backgrounds.
- Row hover uses a translucent overlay and a 2px inset accent bar on the first cell.

### 4.4 Motion

| Motion | Duration / easing | Use |
|---|---|---|
| Micro | `140ms ease-out` (`--t-micro`) | Hover, active, chip, focus transitions |
| Panel / state | `240ms cubic-bezier(0.16, 1, 0.3, 1)` (`--t-panel`, `--ease-out`) | Drawers, modals, page swap, hover lifts |
| Orbit | `90s` / `64s` linear infinite | Hero rings rotate very slowly around the dial |
| Signal pulse | `12s` linear infinite | Dashed waveform travel on hero/login orbit |
| Beacons | `3.2s` / `2s` ease-in-out | Eyebrow / running status breathing glow |

Only `transform`, `opacity`, `box-shadow`, border and background colors are animated. Under
`@media (prefers-reduced-motion: reduce)` all durations collapse to `0.001ms`, iteration count is
1, orbit/pulse animations are explicitly `none`, and page/skeleton motion is stilled.

## 5. Shell and Navigation

### 5.1 Sidebar

- Fixed 252px column (sticky viewport height), deep panel gradient with subtle top-left chartreuse
  and bottom-right aqua washes, hairline right border and backdrop blur.
- Brand lockup: 32px rounded-square mark with a chartreuse→aqua gradient and dark ring-nucleus
  BrandMark; wordmark `bacmap` plus mono micro-label `GENOMIC OBSERVATORY`. Collapsing to the
  76px rail hides text/labels and leaves centered icons; desktop choice persists in
  `localStorage` (`bacmap-sidebar-rail`).
- Navigation groups (`工作台 / 证据链 / 系统`) use mono uppercase micro-labels with a 12px group
  icon (dashboard / dna / monitor; terminal for agent embeds); groups are separated by dashed
  hairlines in INK. Links are 38px high (44px on touch), 10–11px radius; active links receive an
  accent-tinted gradient, a 2px luminous left bar (`::before`) and an accent icon.
- Footer: a **LOCAL NODE** card (status dot + `数据不出本机` / `本机全权模式` + version pill),
  followed by Settings and Login/Logout actions. The rail keeps only the beacon dot.
- Mobile ≤900px: sidebar becomes an off-canvas 280px drawer with a scrim.

### 5.2 Top bar

- 68px sticky bar, translucent ink glass (`--topbar-bg` + backdrop blur), hairline bottom border.
- Left: mobile menu button, breadcrumb trail (`控制台 › …`, with a 13px home icon on the root
  crumb) in mono 11px; current crumb in `--text-1`.
- Right: command-palette trigger (`搜索或跳转…` + `Ctrl K`/`⌘K` keycap), a compact `LOCAL`
  beacon with a glowing green dot (hidden below 1180px), and the optional AI assistant toggle.
- The top bar intentionally carries **no** global “新建任务” shortcut: task creation stays
  plan-first (AI assistant via MCP → `/plans` human confirmation); the Tasks page drawer remains
  the explicit manual `analyze`/`curate` escape hatch.
- Search trigger is a 36px input-like button with inset surface; hover/focus shifts to
  accent-line border with a soft emission shadow.

### 5.3 Page head

- Flex row aligned to the bottom, title block on the left, actions on the right.
- Every view's title block starts with a `.pagehead__icon` 56px rounded-16px tile: accent-tinted
  gradient surface, hairline accent border, soft emission shadow and a 25px route-specific icon
  (dashboard, tasks, plans, database, flask-conical, book-open, flame, etc.). The title block is
  indented 74px so the icon sits flush-left while the overline/title/subtitle share one rail.
- INK renders a mono overline `BACMAP // GENOMIC OBSERVATORY` with a 2px accent left rule above
  the title; the whole head sits on a hairline bottom border with 22px bottom padding.
- Title: display 26–34px / 680; subtitle: 13.5px secondary, max 76ch.
- Mobile: stacked, left-aligned; the icon tile shrinks to 42px and the text rail to 54px; actions
  wrap.

## 6. Components

### 6.1 Cards and sections

- `.card`: surface fill, 1px border, 18px radius, layered shadow; header 58px minimum with a
  1px subtle divider, title 16px/620 as a flex lockup with a 16px accent icon; body padded 22px.
- `.section`: 24px vertical rhythm; section title 18px/640 as a flex lockup with a 17px accent
  icon; INK shows a small gradient accent dash (`::before`) only when a section title has no icon.
  Optional mono hint on the right.
- Hover lift is reserved for interactive KPI links / species cards, not static cards.

### 6.2 KPI tiles

- `.kpi-grid`: 4 columns (database), 6 columns (task states), 14px gaps; collapses to 2 columns
  under 1180px and at mobile.
- `.kpi`: 18px/20px padding, 18px radius, ink surface with inset highlight; INK adds a soft
  corner emission (`::after`) tinted by status tone and a mono uppercase label with a 24px icon
  chip; database tiles also receive a 3px coloured rail and rotating data hues per position.
- Value: display 640, tabular; foot: 11.5px secondary; interactive tiles reveal an accent arrow
  and lift 2px on hover/focus.

### 6.3 Buttons, chips and form controls

- `.btn`: 36px, 10px radius, 600 weight, 14px horizontal padding; primary uses accent fill +
  `--on-accent` text (INK adds a lime gradient and emission), ghost uses soft translucent fill
  and hairline border, danger uses fail tokens. Small buttons are 30px, radius 8px.
- `.icon-btn`: 36px square, 10px radius, soft surface; disabled states reduce opacity and block
  pointer events. `.btn:active` translates 1px.
- `.chip`: pill, 30px high, soft fill; active chip = accent-soft fill + accent-line border.
  Segmented controls (table density) use an accent active thumb.
- Inputs/selects/textareas: 9–11px padding, 10px radius, inset ink fill; focus uses accent-line
  border + 3px `--focus-ring`; labels sit above fields with a 13px 550 label and 12px hints.
- `.field__label`, `.form-error` and `.form-success` use the semantic status tokens.

### 6.4 Tables

- Tables live inside cards or `.table-wrap`; header cells use mono 10.5px, 600 weight, 0.08em
  tracking, `--text-4`, on a faint surface, 11px/16px padding.
- Body cells are 13px `--text-2`, 13px/16px padding, hairline bottom rules; row hover overlays
  `--surface-hover` and marks the first cell with an inset 2px accent bar.
- Links/IDs use `.link-cell` (mono 12.5px, `--text-1`; hover shifts to accent). Numeric columns
  are right-aligned mono `.num`.
- Task tables render types as `.task-type-chip` icon tiles (24px tile + label; 21px in compact
  tables/dashboard/worklist), mapped by `taskTypeIcon()` in `lib/format.ts` (analyze→dna,
  reanalyze→refresh-cw, curate→database, mine→microscope, write→file-text, record→clipboard-list,
  research→flask-conical).
- Compact tables (`.table--compact`) reduce padding to 7–8px / 12px.
- ≤640px: thead hides and each row becomes a key/value card with `data-label` pseudo-labels.

### 6.5 Badges and empty states

- `.badge`: 24px pill, 11.5px 560, 12px state icon + Chinese text; uses the status triple
  (icon/text/bg/border) from §2.3. `StatusBadge` maps pending→clock, running→refresh-cw (with a
  slow 2.4s spin), paused→pause-circle, awaiting_approval→alert-circle, succeeded→check-circle,
  failed→x-circle, cancelled→ban; `PlanBadge` and gate verdict badges follow the same icon logic
  (shield-check / clock / history / x-circle / alert-triangle). INK adds a soft icon glow and
  inset highlight.
- Empty state: centered stack with a 44px tinted icon tile (11px padding, 14px radius), 15px/
  620 title and 13px secondary hint; avoids exclamation marks and always explains the next step.

### 6.6 Dashboard observatory hero

The dashboard (`views/DashboardView.vue`) opens with `.dash-hero` after the page head:

- Two-column grid: editorial copy (eyebrow with blinking beacon, two-line headline with
  `--font-editorial` italic accent, lede, three local-first chips, primary `提交分析任务` + ghost
  `浏览测序数据` actions) and an instrument visual.
- Visual: 440-unit inline SVG with an accent-core halo, two counter-rotating dashed orbit rings,
  tick ring, travelling signal pulse (`orbit-pulse`) and orbital dots, centred by a 132px glass
  dial (`TASK TRAJECTORY` / total tasks / `总任务`). Beneath it, three live telemetry pills read
  `STRAINS`, `OBJECTS` and `PENDING` from the dashboard's API data; coordinates label
  `A · C · G · T / LOCAL ONLY` sits top-right.
- INK adds a radial glass panel, grid-masked texture and accent/aqua emission; PAPER and MIST
  inherit the same composition through semantic tokens. CONCRETE hides `.dash-hero` and keeps
  its own poster hero (`.gray-hero`).
- ≤1120px the hero stacks copy above a 300px visual; ≤640px the visual is hidden and the copy
  becomes a compact statement card with full-width actions.

### 6.7 Login page

- Desktop split: left `.login-showcase` (brand lockup, `LOCAL-FIRST PATHOGEN GENOMICS` overline,
  editorial headline, local/deterministic/human-signed principles, large orbital SVG bleeding off
  the bottom-right, `LOCAL NODE / D1–D4` footer); right `.login-panel` (32–34px padding, 24px
  radius, `CONSOLE ACCESS` + `LOCAL` beacon, title, hints, form, footer meta).
- Form fields are 42px high, 11px radius; submit is a full-width 42px primary button with
  spinner state. Disabled buttons retain legible geometry at reduced opacity.
- ≤980px: the showcase collapses into a compact banner (brand + small headline; orbit and
  principle list hidden) above a centered access card.

### 6.8 Overlays, command palette and settings

- Overlay scrim is ink-tinted with 6–7px blur; drawers 22px leading radius, modals 24px radius;
  headers 17px/650 titles. Toasts are 12px rounded raised panels with status-coloured borders.
- **Task submission drawer (`drawer--task`, v1.10.98; full-height v1.10.99)**: follows the AI
  assistant right-dock style instead of the rounded modal drawer — square corners (`border-radius:
  0` across themes) and **full window height** (`top: 0; height: 100dvh`, covering the top bar
  because task submission needs no visible toolbar), compact 44px bar with icon title and close
  control. Controls are a button-group composition: task-type radio buttons,
  data-source tabs (registered IDs / XLSX sheet), screening-database toggle chips filtered to
  locally installed gspec panel databases (uninstalled ones are hidden; defaults are filtered
  to installed too) with a reset-to-default action, and template/upload/remove buttons.
  Explanatory copy lives only in hover `title` tooltips (info icons, labels, buttons, chips);
  inline copy is reserved for errors and loading/file status.
- Command palette keeps the centered 640px panel, now with 10px rounded active rows tinted
  accent-soft and an accent search icon/keycap.
- Settings theme rows are 12px rounded cards; each built-in shows its real swatch (INK displays
  the ink→chartreuse→aqua gradient), active theme gets accent border/soft fill.

### 6.9 Iconography and display coverage

- Icons are inline 24-grid Lucide-style stroke paths rendered by `components/Icon.vue`; no icon
  font, sprite request or external asset is used. New glyphs added for book-open, flame,
  clipboard-list, home, arrow-up/arrow-down and list affordances.
- **Wayfinding**: page-head icon tile on every view; sidebar group icons; top-bar home-icon
  breadcrumb; card and section titles each carry a contextual icon.
- **Data density**: status/plan/verdict badges use state icons; task tables use icon type chips;
  admin database tabs and stat strips use icons; `.worklist-kpi` and `.research-kpi` tiles pair
  a 28px tinted icon tile with a display numeral; hover shifts border/icon/arrow.
- **Actions**: toolbar, form and row buttons are icon-led (`Icon` + label, 14px/15px glyphs)
  across pages, drawers, pager controls, empty states and confirmation dialogs; icon-only
  buttons always carry `aria-label`/`title`.

### 6.10 Curate preview flow (v1.10.101)

- The task drawer's `curate` branch is a two-step **scope → preview** flow with a compact step
  indicator (`task-steps`, numbered mono chips, current step on `--accent-soft`). Scope uses a
  hand-rolled searchable combobox (`SpeciesCombobox`, ARIA 1.2: `role=combobox`,
  `aria-activedescendant`, listbox options with count subtitles) in the square drawer control
  language; the advanced `scope` JSON textarea folds into a `task-advanced` disclosure.
- `CurateCandidatePanel` is shared by the drawer preview step and the task detail approval page:
  four flat KPI tiles (scanned / included / excluded / superseded; the excluded tile takes the
  amber alert tone only when nothing is includable), a gate verdict badge with problem chips, a
  `segmented` three-tab switch (included / excluded / representative runs), reason badges reusing
  the six-state badge palette, and row actions as ghost buttons. Inline metadata editing is a
  dashed-top grid form inside the excluded row (date input, text inputs, primary "save and
  refresh"); the panel dims to 55% opacity while re-previewing. The drawer widens to
  `min(760px, 100vw)` during preview (`drawer--task--wide`, `--t-panel` width transition) and
  returns to 460px in the scope step. Empty-candidate state is an amber left-border callout,
  never a blocking dialog.
- **特征库 page** (`/console/baselines`, v1.10.102): standard page head with an `layers` icon tile
  and an inline info glyph carrying the ADR-19 definition as its hover title; four KPI tiles
  (current version / releases / included strains / pending candidates, the last taking the amber
  alert tone only when something awaits signature); the pending-candidates card is marked by a
  2px `--st-await-dot` top border like the approval card; release history is a `.table` with
  `row-click` rows (Enter opens `?version=N`); the version detail card reuses `CurateCandidatePanel`
  and folds the aggregate snapshot into a native `<details>`. “Build new version” opens the global
  task drawer in place (the drawer now lives in `AppShell` via `useTaskDrawer`).

### 6.11 Species and validation controls (v1.10.104)

- The `analyze` branch of `TaskDrawer` adds a **鉴定与验证** section under the screening-database
  chips: a two-column grid (`task-options`) of four native square selects (`select task-select`,
  thin labels with hover `title` explanations only) for species mode, escalation, escalation
  maximum and CheckM2 + GTDB-Tk validation. Each select starts at **部署默认**; untouched fields
  are omitted from the submit payload so the deployed workflow config remains authoritative.
  On narrow screens (<420px) the grid collapses to one column.

## 7. Responsive Behavior

- **≥1280px**: 252px sidebar visible; hero two columns; KPI grids 4/6 columns; three-column
  dashboard chart row; full-width page heads.
- **≤1180px**: LOCAL top-bar beacon hides; DB KPI grid 2 columns; task KPI grid 3 columns.
- **≤1120px**: hero stacks vertically with the orbit visual below the copy.
- **≤980px**: login showcase becomes a top banner.
- **≤900px**: sidebar becomes a drawer; top bar shows menu button; cards retain radii and gutters.
- **≤640px**: single column; KPI grids 2 columns; page head stacked and left-aligned; hero
  visual hidden; buttons/chips/icons grow to 36–42px touch targets; tables render as stacked
  data rows.

## 8. Accessibility and Locality Constraints

- WCAG 2.1 AA: all body/UI text combinations meet ≥4.5:1 (INK text tokens verified at 4.8–17:1
  against surfaces; `--on-accent` on accent is 14.9:1). Focus-visible styles are never removed;
  buttons/inputs use a 3px accent ring, icon buttons a soft ring.
- Colour is never the only signal: task badges always include Chinese labels; charts include
  titles/aria labels; the hero telemetry is decorative (`aria-hidden`) because the same metrics
  appear in accessible cards below.
- Keyboard: skip link, native controls, ARIA labels on icon buttons, `Esc` closes overlays,
  `Ctrl/⌘K` and `/` open the command palette.
- Motion respects `prefers-reduced-motion`; no infinite motion is required to understand state.
- Zero external assets: system fonts, inline SVG icons/BrandMark/orbits/favicon, local CSS/JS.
  Theme CSS (including third-party packages) is validated to forbid external URLs, `@import`,
  remote fonts and script vectors; CSP enforces this at runtime (ADR-16).

## 9. Accepted Debt

| Item | Why accepted | Exit |
|---|---|---|
| No webfonts — editorial serif and display faces rely on system fonts | Offline/no external connections (ADR-16) | Revisit only with self-hosted local fonts and CSP review |
| Third-party themes are validated CSS, not executable plugins | Keeps zero-network CSP and report sandbox intact | Separate plugin sandbox + security review |
| No Lighthouse/bundle automation gate | Local intranet console; real-browser + test contracts cover QA | Add if the app grows beyond workstation scope |
| Advanced research Jinja pages keep their legacy shell at `/research` | Research write flows own that page | Migrate into SPA once those flows are fully typed |
| One-off inline layout styles remain in some views | CSP only relaxes `style-src 'unsafe-inline'`; scripts stay `'self'` | Unify utility classes in a later pass |
