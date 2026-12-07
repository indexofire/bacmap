# bacmap Web Console Design System (DESIGN.md)

> Scope: `src/bacmap/interfaces/web/` and `frontend/` (Vue 3 console / legacy Jinja pages).
> Hard constraint: local single-machine deployment, **zero external connections** (ADR-16) — no CDN, no webfonts, no external icon packs;
> the default interface is the Vue 3 SPA (`/console/`); the legacy Jinja console has been removed, with legacy paths 307-redirecting to `/console/...`;
> build artifacts are hosted locally.
> This document is the single source of visual decisions: any color / font size / spacing / component shape must trace back to a token in this document;
> when you need something outside the tokens, extend the tables first, then use it.

## v0.2.0 Console (Vue 3 SPA)

Since 0.2.0 the default entry point is the **Vue 3 + Vite** console at `/console/`; `/` redirects to `/console/`,
and the legacy Jinja console has been removed (legacy paths 307 to `/console/...`). The visual language is unchanged: still the "duty desk under moonlight",
with tokens inherited from §2–§7 of this document into `frontend/src/styles/tokens.css` — status semantics, monospace readouts and hairline borders stay consistent.

- **Why a SPA**: task-detail polling, plan confirmation, event timelines, charts and filtering need client-side state;
  Vue 3 + Vite provides componentization and per-route code splitting, while the build output is purely static files.
- **Zero Node at runtime (ADR-01)**: Node is only used at build time in the `web` pixi environment; FastAPI only serves
  the `index.html` and assets under `src/bacmap/interfaces/web/static/console/`.
- **Layout**: 236px fixed left navigation (工作台 (Workbench) / 证据链 (Evidence chain) / 系统 (System)), 60px top bar with breadcrumbs + global search;
  the content area is **full width** (24px side margins, no longer centered and width-capped), with the search box aligned to the content's right edge; at ≤900px the sidebar becomes
  a drawer, at ≤640px tables turn into row cards.
- **Dashboard**: beyond task KPIs/trends/status, adds a database overview (strains, GOM, AMR hits, sample reports,
  research sessions, knowledge base, run records, lab results) plus distribution bar charts for species/serotype/MLST/AMR.
  When `/api/v1/stats` fails the task area stays independently usable and the statistics area shows an unavailable notice, avoiding misleading all-0 numbers.
- **Reports**: single-sample HTML reports adopt the same dark tokens (near-black canvas, brightness layering, status colors, monospace readouts)
  instead of the old light tables; printing switches to a light style. Reports are embedded in the "完整报告" (full report) tab of sample detail (sandboxed
  iframe); visiting legacy URLs directly 307s back to the panel; legacy-template reports are automatically re-rendered on first access based on the `bacmap-report`
  version marker.
- **Themes**: four built-ins — **INK** (dark instrument console, default), **PAPER** (TailAdmin-style light theme), **CONCRETE**
  (Swiss/brutalist gray: grid paper, hard borders/offset shadows, Helvetica headings, monospace data, split-screen poster home), **MIST**
  (pastel watercolor light: paper white, hairline rules, soft blue/lavender/mint/peach washes, serif page titles, pill controls).
  Built-ins live in `frontend/src/styles/themes/`; `frontend/src/themes.ts` is the registry (id/order/scheme/swatch). The picker
  is in **Settings**, persisted in `localStorage`; charts read CSS tokens (`--accent`, `--chart-*`, `--st-*-dot`) so a theme does
  not need component changes; HTML reports follow the theme via `?theme=<id>` or the `bacmap-theme` cookie.
- **Third-party themes**: admins install a zip (`theme.json` + `theme.css`) from Settings; packages are stored globally under
  `$BACMAP_HOME/themes/<id>/` and are available to every user. Installation validates the ID, selector scope and the restricted
  CSS subset (no external URLs/`@import`/`@font-face`/script vectors), and the console/report CSP blocks network access even if
  validation is bypassed. Ordinary accounts can select, not install. See `docs/guide/themes.md`.
- **Pages**: dashboard (KPIs, 7-day trend, status donut, pending approvals, system status), tasks (filtering/submission drawer/
  detail/approval/event timeline), plans (list/parameters/hash confirmation/rejection), samples (list/summary/genes/annotation/
  HTML report), run records (detail/provenance comparison), data records (metadata/lab results/knowledge import and review),
  GOM (object list/versions/payload), research (sessions/statistics/charts/artifacts/Study/Cohort/Plan/Claim read-only),
  system overview, sample search.
- **Charts**: ECharts loaded dynamically on demand (pie/bar/line), using only status semantic colors and a single indigo;
  all charts have text titles and aria-labels — color is never the only encoding.
- **Interaction**: while a task is non-terminal, poll `/api/v1/tasks/{id}` every 2s; submit/approve/cancel all have busy states and
  toasts; destructive operations use native confirmation dialogs; non-essential motion is disabled under `prefers-reduced-motion`.
- **Build**: `pixi run -e web web-install && pixi run -e web web-build`; the CI `web` job
  rebuilds and verifies that the committed `static/console` matches the source.

## 0. References and audit (redesign-skill: audit before acting)

### 0.1 Routing decisions (frontend skill)

- Positioning: **operational dashboard** — users are laboratory scientists monitoring genomic analysis tasks.
- Layer A: `taste-skill.md` (execution discipline: anti-slop, state completeness, meaningful motion).
- Layer B: `linear.app.md` (user-specified direction: modern quiet premium / Linear).
  Reason for not switching references: Linear's dark native canvas, brightness-layered surfaces, single indigo accent, and 510-weight type system
  exactly match the character of "a local operations console you stare at for hours"; Supabase/Stripe lean toward marketing surfaces.
- Overlays: `layout-skill.md` (app-shell scroll ownership), `perfection/README.md` (real-browser QA),
  `designpowers lane-c` (objective evidence over aesthetic judgment).
- Design Read: a local pathogen genomics task console in Linear's dark precision-engineering language,
  CJK system font stack, restrained meaningful motion.

### 0.2 Current-state audit (pre-change baseline)

| # | Problem | Location | Resolution |
|---|---------|----------|------------|
| A1 | No viewport meta, mobile overflow guaranteed | base.html | Add `<meta name="viewport">` |
| A2 | Browser default styles: no navigation shell, no card hierarchy, fully-bordered tables | all templates | Build topbar + cards + semantic tables |
| A3 | States are just colored text, no badge semantics, running gives no "alive" feedback | index/fragment | Status badge component (dot + Chinese label + background tint), pulsing dot for running |
| A4 | Empty state is a "暂无任务" (no tasks yet) row inside the table, no guidance | index | Composed empty state (icon + copy + pointer to the submission form) |
| A5 | No hover/active/focus-visible states at all; no transitions | everywhere | Complete all three states + focus ring |
| A6 | Detail-page 2s polling overwrites with `innerHTML` directly, **wiping the approval form the user is filling in every 2 seconds** | task_detail.html | Before polling, skip the round if focus/dirty fields are detected; don't write to the DOM when content is unchanged; stop polling at terminal states |
| A7 | Title hardcoded to "bacmap 任务" (bacmap tasks), no per-route title | base | `{% block title %}` |
| A8 | Inline CSS scattered in head, no tokens | base.html | Extract to `/static/css/app.css` (tokenized) |
| A9 | Missing icons; no favicon | everywhere | Inline SVG (Lucide paths) + data-URI favicon |
| A10 | Keyboard accessibility: no skip link, no aria-live, no aria-current | everywhere | Add them all |

### 0.3 Frozen direction (commit before tokens)

One sentence: **"a duty desk under moonlight"** — on a near-black canvas, information floats up through brightness layering; indigo is reserved for "things you can press",
each status semantics occupies one restrained hue; task IDs and timestamps are always monospace, like instrument readouts rather than web page text.
The moment a visitor will remember: the breathing dot on the running-task badge, and the premium feel of amber on the "待审批" (awaiting approval) card.

Dials (taste-skill §1, operations-console revision): VARIANCE 4 / MOTION 3 / DENSITY 6.
Theme: built-in dark/light/gray/mist plus admin-installed third-party CSS themes (see §10).

## 1. Atmosphere & Identity

A quiet local command console. On the near-black canvas (#08090a) there is not a single flat solid panel — surfaces are layered by brightness steps
(#08090a → #0f1011 → #191a1b) and translucent white hairline borders; shadows are invisible on dark surfaces,
so depth comes only from brightness and 1px border lines. Indigo #5e6ad2 is the only brand color, appearing only on primary buttons,
the current navigation item and focus; the six task states each have a low-saturation semantic hue, presented as a "dot + Chinese label" badge.
Signature material: **brightness layering + hairline borders + monospace readouts** (IDs/timestamps/tabular-nums).

## 2. Color

### 2.1 Base palette (source linear.app.md §2, its dark system copied wholesale)

| Role | Token | Value | Usage |
|------|-------|-------|-------|
| Canvas | `--bg` | `#08090a` | Page background (deepest) |
| Panel | `--panel` | `#0f1011` | topbar, footer strip |
| Surface | `--surface` | `#191a1b` | Cards, table containers |
| Hover surface | `--surface-hover` | `rgba(255,255,255,0.04)` | Row/button hover overlay |
| Inset surface | `--surface-inset` | `rgba(0,0,0,0.2)` (inset shadow) | Code snippets, th backgrounds |
| Text·primary | `--text-1` | `#f7f8f8` | Headings, body (not pure white) |
| Text·secondary | `--text-2` | `#d0d6e0` | Input values, table body |
| Text·tertiary | `--text-3` | `#8a8f98` | Auxiliary notes, placeholders, timestamps |
| Text·quaternary | `--text-4` | `#62666d` | Decorative only (forbidden for body text, see §9) |
| Accent | `--accent` | `#5e6ad2` | Primary button background, brand accents |
| Accent·hover | `--accent-hover` | `#4f5ac4` | Primary button hover (**darken rather than brighten**: white-text contrast 4.7→5.9:1) |
| Link | `--link` | `#828fff` | Link text (contrast 5.1:1 against #08090a) |
| Border·standard | `--border` | `rgba(255,255,255,0.08)` | Cards, input boxes |
| Border·weak | `--border-subtle` | `rgba(255,255,255,0.05)` | Dividers, topbar bottom edge |
| Border·strong | `--border-strong` | `#34343a` | Badge outlines and other places needing a solid edge |

Rules: the accent color goes only to interactive elements, never decoration; no pure black/pure white in body text; one gray family per page (cool gray).

### 2.2 Status semantic palette (six TaskStates, a low-saturation cool-tone family + amber for approval)

Badge = colored dot + Chinese label; the background is that hue at 12% opacity over `--surface`, text uses a bright tint (contrast all ≥7:1).
The `state-*` class names follow the existing contract (`state-running` etc.).

| State | Class | Dot/border | Text | Background (rgba) | Chinese label |
|-------|-------|-----------|------|-------------------|---------------|
| pending | `--st-pending` | `#8a8f98` | `#a6adb8` | `rgba(138,143,152,0.12)` | 排队中 (queued) |
| running | `--st-running` | `#6aa1ff` | `#8ab5ff` | `rgba(106,161,255,0.12)` | 运行中 (running) |
| awaiting_approval | `--st-await` | `#e8b64a` | `#eccf7a` | `rgba(232,182,74,0.12)` | 待审批 (awaiting approval) |
| succeeded | `--st-ok` | `#2fbe77` | `#5ad191` | `rgba(47,190,119,0.12)` | 已完成 (completed) |
| failed | `--st-fail` | `#e5484d` | `#ff8589` | `rgba(229,72,77,0.12)` | 已失败 (failed) |
| cancelled | `--st-cancel` | `#5c6167` | `#8a8f98` | `rgba(92,97,103,0.16)` | 已取消 (cancelled) |

Discriminability of semantically adjacent hue groups: failure red / approval amber / success green / running blue / two neutral grays —
color-blind users can still rely on "dot + Chinese label + position" (color is not the only encoding).

## 3. Typography

### 3.1 Font stacks (zero external connections → system stacks, CJK as first-class citizen)

```css
--font-sans: -apple-system, BlinkMacSystemFont, "Segoe UI", "PingFang SC",
  "Hiragino Sans GB", "Microsoft YaHei", "Noto Sans CJK SC", "Source Han Sans SC",
  Roboto, sans-serif;
--font-mono: ui-monospace, "SF Mono", "Cascadia Code", Menlo, Consolas,
  "Noto Sans Mono CJK SC", monospace;
```

### 3.2 Type scale (px values compressed from linear.app.md §3 for operations-console density; CJK line-height relaxed)

| Level | Size/line-height | Weight | Usage |
|-------|------------------|--------|-------|
| Display | 26px / 1.25 | 600 | Page titles (Chinese doesn't need giant headings) |
| H2 card | 15px / 1.4 | 600 | Card titles, section headings |
| Body | 14px / 1.7 | 400 | Body, table content (CJK 1.7 prevents crowding) |
| Body-lg | 15px / 1.6 | 400 | Explanatory text beyond form hints |
| Label | 12.5px / 1.5 | 500 | Form labels, table headers (+0.02em) |
| Caption | 12px / 1.5 | 400 | Metadata, footers |
| Mono | 13px / 1.5 | 400 | Task IDs, timestamps, raw state values (`tabular-nums`) |

### 3.3 CJK typography rules

- **No negative letter-spacing for CJK**; small Label-level text gets `letter-spacing: 0.02em`.
- Mixed Chinese/Western spacing is left to the font stack (PingFang/YaHei have it built in) — no manual hair spaces.
- Long task IDs are spaceless strings: `overflow-wrap: anywhere` + monospace, never breaking the container.
- Body text no smaller than 14px; `<html>` keeps `lang="zh"`.

## 4. Spacing & Layout

### 4.1 Spacing (4px base)

`--sp-1:4 · --sp-2:8 · --sp-3:12 · --sp-4:16 · --sp-5:20 · --sp-6:24 · --sp-8:32 · --sp-10:40 · --sp-12:48`
Card padding `--sp-6`; form-field vertical rhythm `--sp-4`; card gaps `--sp-5`; below the page header `--sp-8`.

### 4.2 Layout

- Content container `max-width: 1200px`, side margins `--sp-5`.
- **index asymmetric two columns**: submission-form card fixed at 360px + task table 1fr (`grid-template-columns: 360px minmax(0,1fr)`);
  below `<1000px` collapses to a single column (form on top, table full width).
- **Scroll ownership** (layout-skill): document-flow scrolling (this app's pages are short — no fixed shell); topbar `position: sticky`.
- Breakpoints: `1000px` (index collapse), `640px` (tables go vertical, topbar shrinks). Named with `--bp-*` semantics.

### 4.3 Corner radius / shadows / elevation

- Radius: controls/buttons/inputs `--r-ctl: 6px`; cards `--r-card: 8px`; badges `9999px`. Exactly these three levels globally.
- Depth strategy (details in §7): **borders-only + brightness steps** — no cast shadows on dark surfaces.

## 5. Components (defined before implementation; state completeness declared here)

### 5.1 Topbar (navigation shell)
- Structure: `header.topbar > div.topbar__inner [ a.brand(svg logo+wordmark+local badge) , nav.topnav(aria-current), .topbar__meta(data-never-leaves-network shield badge) ]`
- States: link hover text `--text-3 → --text-1`; current page `aria-current="page"` + `--text-1`; focus-visible ring.
- Scrolling: sticky, bottom edge `--border-subtle`, background `--panel`.

### 5.2 Card
- Structure: `section.card` (`--surface` background, `--border` 1px, `--r-card`, padding `--sp-6`)
- Variants: `.card--form` (form card), `.card--table` (table card, padding 0 + full-width table), `.status-card`, `.approval-card` (2px amber top line as the accent)
- Header: `.card__head` (title + count/badge on the right, space-between).

### 5.3 Badge (status badge)
- Structure: `span.badge.badge--{state} > span.badge__dot + text`
- Shape: pill, Label type level, 6px dot; `--st-*` three-part colors (dot/text/background tint, §2.2).
- States: the running dot does a 2s opacity pulse (the only looping animation, semantics = "alive");
  static under reduced-motion.
- ARIA: color is not the only encoding — the Chinese text is the semantics; the raw English state is shown alongside as `code.mono` on detail pages.

### 5.4 Button
- Variants: `.btn--primary` (`--accent` background with white text, hover `--accent-hover` darkened), `.btn--ghost` (`rgba(255,255,255,0.02)` background + `--border` edge)
- States: hover (background shift), active `translateY(1px)` (physical press), focus-visible ring, disabled `opacity:.5 + cursor:not-allowed`.
- Sizing: 36px high, Label type level, radius `--r-ctl`. With icon + text: icon 16px, gap `--sp-2`.

### 5.5 Field (form field)
- Structure: `div.field > label.field__label[for] + control + p.field__hint`; **the label always sits above the input** (placeholder is never used as a label).
- Controls: `.field__control` (`rgba(255,255,255,0.02)` layered over `--surface`, `--border` edge, on focus the border turns `--link` + ring);
  optional fields marked with `.field__optional` (`--text-3` small text).
- States: hover border brightened one step; focus ring (3:1); `::placeholder` uses `--text-3`.
- Constraints: hint below, `--text-3`, 12.5px.

### 5.6 TaskTable (semantic table)
- Structure: `table.tasktable > thead(visually de-emphasized Label level, --text-3, bottom border) + tbody tr(bottom border --border-subtle)`
- States: row hover `--surface-hover`; ID column monospace links (hover brightened + underline); timestamps mono `--text-3`.
- Responsive: below `<640px` the thead is hidden and rows become cards (`td::before content: attr(data-label)` justified at both ends).
- Accessibility: `th[scope=col]`; the row-leading ID link is the only navigation target (the whole row is not a click area, avoiding keyboard traps).

### 5.7 EmptyState (empty state)
- Structure: `.empty > svg(40px inbox) + h3 + p + a(pointing to the form anchor)`; centered, `--sp-12` vertical whitespace.
- Copy is truthful, no exclamation marks ("暂无任务 / 从左侧提交第一个分析任务" (No tasks yet / submit your first analysis task from the left) — on mobile single-column layouts it points to the form at the top).

### 5.8 Crumbs (return path)
- `nav.crumbs(aria-label="面包屑" (breadcrumb)) > a(arrow-left icon + 任务列表 (task list)) + sep + span.mono(current ID truncated)`.

### 5.9 StatusList (run status readouts)
- `dl.statuslist > .statuslist__row(dt + dd)`; dt Label level `--text-3` fixed width 6em; dd `--text-2`;
  empty "message/step" values show `—`; the whole block lives inside `#status[aria-live=polite]`, fading in over 240ms when polling replaces it.

## 6. Motion & Interaction

| Type | Duration/easing | Usage |
|------|-----------------|-------|
| Micro | 120ms ease-out | Button/link/row hover, active |
| State swap | 240ms cubic-bezier(0.16,1,0.3,1) | Fade-in with 4px rise after polled content changes |
| Pulse | 2s ease-in-out infinite loop | running badge dot opacity 1→0.35→1 (the only looping animation) |

Rules: animate only `transform` / `opacity`; motion must be meaningful (feedback for state changes/liveness signals),
decorative looping animation is forbidden; under `@media (prefers-reduced-motion: reduce)` all animations/transitions drop to zero
(pulse dot static, fade-in replaced by immediate presentation).

## 7. Depth & Surface

Strategy: **borders-only + brightness steps** (Linear §6: shadows are invisible on dark surfaces; depth = background brightness gradation + translucent white edges).

| Layer | Treatment | Usage |
|-------|-----------|-------|
| L0 | `--bg` no border | Canvas |
| L1 | `--panel` + bottom edge `--border-subtle` | topbar |
| L2 | `--surface` + `1px --border` | Cards, table containers |
| L2.5 | `--surface` + `--surface-hover` overlay | Table row/item hover |
| Inset | `inset 0 0 0 1px rgba(0,0,0,.2)` or shading `rgba(255,255,255,0.02)` | Table headers, code snippets |
| Ring | `0 0 0 3px rgba(130,143,255,0.35)` | focus-visible |

Atmosphere: an extremely faint indigo radial light at the top of the canvas (`radial-gradient 60% at 50% 0%, rgba(94,106,210,0.10), transparent`),
the sole ambient light of the "moonlight command console"; it doesn't move with scrolling and has no noise overlay (a density-6 operations console doesn't need texture).

## 8. Responsive (measured at 375 / 768 / 1280)

- **1280**: two-column index (360px + 1fr), tables with all columns.
- **768**: collapses to a single column (form on top, task table full width — a 5-column table would inevitably cramp in a half-width column; a single column is more readable),
  topbar keeps the brand + data-never-leaves-network badge.
- **375**: everything single-column; tables go vertical as "row cards" (thead hidden, `data-label` prefixes); topbar shrinks
  (below `<640px` the `.brand__tag` decorative tag is hidden); badges never wrap (the only `white-space: nowrap` in the system).
- At all breakpoints: no horizontal scrolling in the main content; long IDs/JSON are backed up by `overflow-wrap: anywhere`.

## 9. Accessibility Constraints

- WCAG 2.1 AA: body-text contrast ≥4.5:1 (all text tokens in this document have been verified against this; `--text-4 #62666d` against #08090a is only 3.4:1,
  and is **only allowed** for decorative characters such as breadcrumb separators).
- Keyboard: skip link (jumps to `#main`); all interactive elements have a visible focus-visible ring (§7 Ring token);
  tab order = DOM order.
- Forms: explicit label `for`; required fields use HTML `required`; hints are visible by default (not dependent on hover).
- Dynamic regions: `#status` `aria-live="polite"` — combined with "don't write to the DOM when content is unchanged", screen readers only announce real changes.
- Color is not the only encoding: status badges always carry Chinese text; the running pulse is an enhancement, not the sole signal.
- Touch targets: buttons 36px high; `<meta name="viewport">` keeps mobile scaling correct.

## 10. Accepted Debt (recording means accepting, never silent)

| Item | Location | Why accepted | Exit |
|------|----------|--------------|------|
| Third-party themes are validated CSS, not arbitrary JavaScript | web console / reports | Keeps the zero-network CSP and report sandbox intact; themes can restyle but not execute code | Revisit only with a separate plugin sandbox and security review |
| Status Chinese-label mapping maintained inside the `_badges.html` macro | templates/_badges.html | The Jinja environment cannot be changed (app.py only allows adding a static mount); the macro is the single source of truth | Move it up if the backend ever opens env.globals |
| Detail-page polling interval fixed at 2s, not configurable | `/console/tasks/{id}` (SPA) and legacy `task_detail.html` | Keep the existing polling contract, minimal JS | Add a route query or config option when the need arises |
| No Lighthouse automation gate (local intranet tool) | QA process | Real-browser breakpoint + state traversal instead; this stack is a local console — bundle size is not the primary metric | Introduce it if the page count grows |
| Linear's Inter cv01/ss03 monospace features unavailable (zero external connections forbids webfonts) | §3 | Approximate with system stacks + monospace readouts + the 400/500/600 weight triad for their 400/510/590 system | Switch if self-hosted fonts are ever allowed |
| Vue console permits one-off inline style attributes | `frontend/src/views/*` | One-off layout values like spacing/sizing are most direct as `style`; CSP relaxes only `style-src 'unsafe-inline'` — `script-src` stays `'self'` (no inline scripts/eval) | Can drop `'unsafe-inline'` after utility classes are unified later |
| Advanced research tools keep Jinja pages at `/research` | phylogenetics, logistic, Study/Cohort/Plan/Claim write operations | This batch migrates only the read-only overview and session detail; write operations need more confirmation/audit interaction — migrated in the next batch | Remove that entry once the SPA gains the corresponding forms and CSRF flow |

## 11. Locality compliance (ADR-16 mapping)

- CSS/JS/icons/favicon are all local: `/static` (FastAPI StaticFiles) + data-URIs; the only network requests a page makes are
  this site's `/api/v1/*` and `/tasks/*/fragment` (legacy pages) polling. No CDN, no font downloads, no analytics scripts, no external image links.
- Icons are inline SVGs of Lucide (ISC) path data, `stroke="currentColor"`, stroke width uniformly 1.5.
