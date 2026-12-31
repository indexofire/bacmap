# Console themes

The Vue console ships two curated built-in themes under the **FOLIO** Editorial
Research Journal design system:

- **FOLIO** (`light`, default) — warm archival paper (`#f6f3ec`), deep ink
  typography (`#16150f`), a single vermilion editorial accent (`#b4371f`),
  self-hosted serif display headings, tabular monospace readouts, unboxed
  hairline-divided KPI ribbons, asymmetric 8/4 reading layouts, drafting-paper
  pipeline/DAG canvases, and a front-page editorial dashboard.
- **FOLIO NIGHT** (`dark`) — warm charcoal paper (`#121110`), cream ink
  typography, and a luminous vermilion accent (`#f0704f`) preserving the exact
  same editorial hierarchy for low-light review.

Legacy theme IDs `gray` and `mist` remain reserved aliases that map
transparently to `light` (FOLIO); previously saved `gray`/`mist` preferences in
`localStorage` migrate automatically on load.

Switch them in **Settings → Theme** (or follow the system light/dark preference).
The choice is stored in `localStorage` (`bacmap-theme`) and mirrored to the
`bacmap-theme` cookie so standalone HTML reports follow the same theme.

## Built-in themes (developers)

Add `frontend/src/styles/themes/<id>.css`, register the metadata in
`frontend/src/themes.ts`, and import the CSS from `frontend/src/main.ts`.
FOLIO (`light`) is the base token set on `:root` in `tokens.css` (paired with
`themes/light.css`), while FOLIO NIGHT (`dark`) lives in `themes/night.css`
(strictly scoped to `:root[data-theme="dark"]`). Legacy `ink.css`, `gray.css`,
and `mist.css` have been retired. Charts read the standard CSS tokens, so a
built-in theme only needs CSS and registry metadata. Rebuild the console with
`pixi run -e web web-build`; the visual system and token tables are documented in
`DESIGN.md` at the repository root.

Chart colours come from the theme, not from JavaScript: `lib/themeColors.ts` reads
`--accent`, the six `--st-*-dot` status tokens, and the categorical palette
`--chart-1` … `--chart-7` (defined in the base tokens in `tokens.css` and
overridden in `themes/night.css`), which powers per-status donut segments,
multi-hue distribution bars, and species plates; a theme that omits them simply
falls back to `--accent`. Built-in Latin and monospace typography (`Newsreader`,
`Instrument Sans`, `IBM Plex Mono`, OFL-1.1, Latin subsets only — 6 WOFF2 files,
~361 KB) is bundled locally in the console assets with zero remote requests
(ADR-16), while CJK text uses local system font stacks. Theme CSS must never
reference external assets (`@import`, `url(http…)`, remote webfonts), and
third-party theme CSS still may not use `@font-face` — a contract test enforces
both rules.

## Third-party themes

Installed themes are **global and admin-installed**: an administrator uploads a
theme package once, and every user can then select it. Ordinary accounts cannot
install or remove themes. In legacy token/loopback deployments the local
operator keeps the trusted-interface semantics.

Theme packages are stored on disk:

```text
$BACMAP_HOME/themes/<theme-id>/
├── theme.json
└── theme.css
```

No database migration is involved. Back up this directory together with the
rest of `$BACMAP_HOME`.

### Package format

The upload is a zip (max 2 MiB) containing exactly `theme.json` and
`theme.css`, either at the root or inside one top-level directory:

```text
ocean.zip
├── theme.json
└── theme.css
```

`theme.json`:

```json
{
  "schema": "bacmap.theme/1",
  "id": "ocean",
  "name": "Ocean",
  "description": "Deep-sea instrument panel",
  "author": "lab-ui",
  "version": "1.0.0",
  "color_scheme": "dark",
  "order": 100,
  "swatch": "#005577"
}
```

| Field | Meaning |
|---|---|
| `id` | lowercase slug, `[a-z][a-z0-9-]{1,31}`; reserved IDs: `dark`, `light`, `gray`, `mist`, `system` |
| `name` | display name (1–60 chars) |
| `description` | short subtitle (≤240 chars) |
| `author` / `version` | provenance shown in the theme list |
| `color_scheme` | `dark` or `light`; sets browser form/scrollbar scheme and reports |
| `order` | sort order in the selector; built-ins use 0, 1 |
| `swatch` | hex color used by the theme picker |

### CSS contract

The CSS is validated on installation. It must be scoped to the theme ID and
must not be able to reach the network:

- Every selector must start with `:root[data-theme="<id>"]`,
  `html[data-theme="<id>"]` or `[data-theme="<id>"]`.
- Allowed at-rules: `@media`, `@supports`, `@layer`, `@container`,
  `@keyframes`. Keyframe names must start with `<id>-`.
- `@import`, `@font-face`, `@namespace` and unknown at-rules are rejected.
- `url()` is only allowed for `data:` URIs or `#` fragments. External images,
  fonts and stylesheets are rejected at install time and blocked by the console
  CSP at runtime.
- `expression(...)`, `behavior`, `-moz-binding`, `javascript:` and `</style`
  are rejected.
- CSS max 512 KiB; manifest max 32 KiB.

Start from the built-in token names. Defining the standard semantic tokens
makes cards, charts, reports and status badges follow the theme automatically:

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
  --ink: #eaf6ff;
  --on-ink: #05131f;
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

/* Structural changes are allowed, but must stay scoped. */
:root[data-theme="ocean"] .card,
:root[data-theme="ocean"] .kpi {
  border-radius: 2px;
  border-color: var(--border-strong);
}
```

Chart colors are read from CSS tokens at runtime (`--accent`, `--text-2`,
`--text-3`, `--chart-axis`, `--chart-split`, `--chart-tooltip-bg`,
`--chart-tooltip-border`, `--st-*-dot`), so a third-party theme does not need
JavaScript changes.

### Install and remove

1. Open **Settings** in the console.
2. As an administrator, click **安装第三方主题** / **Install third-party theme**
   and choose the zip.
3. The theme appears in the list immediately and is selected after install.
4. Use the trash button next to an installed theme to remove it. Removing the
   active theme falls back to FOLIO (`light`). Installing a theme with an existing ID returns
   a conflict; delete the old version first.

Reports opened directly (`/samples/<id>/report`) receive the installed theme
CSS embedded at request time; the report remains self-contained and keeps its
sandbox CSP. Legacy Jinja pages load the same CSS through
`/api/v1/themes/<id>/theme.css`.

### Security model

A theme is CSS, not executable JavaScript, and runs inside the console's
same-origin CSP. Installation is still an administrator action because CSS can
change what users see. The server validates the package and CSS before writing
it to disk, and the CSP blocks external network access even if validation is
bypassed. Do not install untrusted themes on a shared deployment.
