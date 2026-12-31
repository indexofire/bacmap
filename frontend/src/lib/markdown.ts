/**
 * 安全的最小 Markdown 渲染（ADR-16/XSS）：
 * - 所有文本段先转义 HTML，再套用行内标记——用户/LLM 文本永远不可能注入标签；
 * - 链接仅放行 `/`（非 `//`）与 `https?://`；`javascript:`、`data:`、协议相对一律拒收。
 */

function escapeHtml(text: string): string {
  return text
    .replace(/&/g, '&amp;')
    .replace(/</g, '&lt;')
    .replace(/>/g, '&gt;')
    .replace(/"/g, '&quot;')
    .replace(/'/g, '&#39;')
}

function safeHref(href: string): string | null {
  const trimmed = href.trim()
  if (!trimmed) return null
  // 反斜杠在浏览器 URL 规范化中会被当作 '/'（如 `/\evil.example` → `//evil.example`）；同时拒绝控制字符。
  if (trimmed.includes('\\') || /[\u0000-\u001f\u007f]/.test(trimmed)) return null
  if (trimmed.startsWith('/')) {
    if (trimmed.startsWith('//')) return null
    try {
      const base = typeof window !== 'undefined' ? window.location.origin : 'http://localhost'
      const url = new URL(trimmed, base)
      if (url.origin !== base) return null
      if (url.protocol !== 'http:' && url.protocol !== 'https:') return null
      if (url.pathname.startsWith('//')) return null
      return trimmed
    } catch {
      return null
    }
  }
  if (/^https?:\/\//i.test(trimmed)) {
    try {
      const url = new URL(trimmed)
      if (url.protocol !== 'http:' && url.protocol !== 'https:') return null
      return trimmed
    } catch {
      return null
    }
  }
  return null
}

function formatEmphasis(escapedHtml: string): string {
  let html = escapedHtml.replace(/\*\*([^*\n]+)\*\*/g, '<strong>$1</strong>')
  html = html.replace(/(^|[^*])\*([^*\n]+)\*(?!\*)/g, '$1<em>$2</em>')
  return html
}

function restoreCodeSpans(html: string, codeSpans: string[]): string {
  return html.replace(/\u0002CODE(\d+)\u0002/g, (_m, i: string) => codeSpans[Number(i)] ?? '')
}

function renderLinks(text: string, codeSpans: string[]): { working: string; links: string[] } {
  const links: string[] = []
  let working = ''
  let pos = 0
  while (pos < text.length) {
    const openBracket = text.indexOf('[', pos)
    if (openBracket < 0) {
      working += text.slice(pos)
      break
    }
    let closeBracket = -1
    for (let j = openBracket + 1; j < text.length; j += 1) {
      const ch = text[j]
      if (ch === '\n' || ch === '[') break
      if (ch === ']') {
        closeBracket = j
        break
      }
    }
    if (closeBracket < 0 || text[closeBracket + 1] !== '(') {
      working += text.slice(pos, openBracket + 1)
      pos = openBracket + 1
      continue
    }
    // 允许 URL 内成对括号（如 Wikipedia 物种条目），仍拒绝空白字符。
    let depth = 1
    let endParen = -1
    let invalidHref = false
    for (let j = closeBracket + 2; j < text.length; j += 1) {
      const ch = text[j]
      if (/\s/.test(ch)) {
        invalidHref = true
        break
      }
      if (ch === '(') {
        depth += 1
      } else if (ch === ')') {
        depth -= 1
        if (depth === 0) {
          endParen = j
          break
        }
      }
    }
    if (invalidHref || endParen < 0) {
      working += text.slice(pos, openBracket + 1)
      pos = openBracket + 1
      continue
    }
    const rawLabel = text.slice(openBracket + 1, closeBracket)
    const rawHref = text.slice(closeBracket + 2, endParen)
    const safe = rawHref.includes('\u0002') ? null : safeHref(rawHref)
    const renderedLabel = restoreCodeSpans(formatEmphasis(escapeHtml(rawLabel)), codeSpans)
    if (safe === null) {
      links.push(renderedLabel)
    } else {
      const external = /^https?:\/\//i.test(safe)
        ? ' target="_blank" rel="noopener noreferrer"'
        : ''
      links.push(`<a href="${escapeHtml(safe)}"${external}>${renderedLabel}</a>`)
    }
    working += text.slice(pos, openBracket) + `\u0001LINK${links.length - 1}\u0001`
    pos = endParen + 1
  }
  return { working, links }
}

/** 行内标记：链接/粗体/斜体/行内代码。输入是**未转义**文本，输出安全 HTML。 */
function inline(text: string): string {
  // 剥离用户/LLM 文本中的控制占位符，防止伪造 LINK / CODE 令牌。
  const cleaned = text.replace(/[\u0001\u0002]/g, '')
  // 先提取行内代码为占位符：代码段内不解释其他标记，同时支持链接包裹行内代码（如 [`SAM-001`](/samples/SAM-001)）。
  const codeSpans: string[] = []
  const withCodeTokens = cleaned.replace(/`([^`\n]*)`/g, (_m, body: string) => {
    codeSpans.push(`<code>${escapeHtml(body)}</code>`)
    return `\u0002CODE${codeSpans.length - 1}\u0002`
  })
  const { working, links } = renderLinks(withCodeTokens, codeSpans)
  let html = formatEmphasis(escapeHtml(working))
  html = html.replace(/\u0001LINK(\d+)\u0001/g, (_m, i: string) => links[Number(i)] ?? '')
  return restoreCodeSpans(html, codeSpans)
}

function stripOuterPipes(line: string): string {
  let inner = line.trim()
  if (inner.startsWith('|')) inner = inner.slice(1)
  if (inner.endsWith('|')) {
    let slashes = 0
    for (let k = inner.length - 2; k >= 0 && inner[k] === '\\'; k -= 1) {
      slashes += 1
    }
    if (slashes % 2 === 0) inner = inner.slice(0, -1)
  }
  return inner
}

function splitTableCells(line: string): string[] {
  const inner = stripOuterPipes(line)
  const cells: string[] = []
  let buf = ''
  let inCode = false
  for (let i = 0; i < inner.length; i += 1) {
    const ch = inner[i]
    if (ch === '\\' && !inCode && inner[i + 1] === '|') {
      buf += '|'
      i += 1
      continue
    }
    if (ch === '`') {
      inCode = !inCode
      buf += ch
      continue
    }
    if (ch === '|' && !inCode) {
      cells.push(buf.trim())
      buf = ''
      continue
    }
    buf += ch
  }
  cells.push(buf.trim())
  return cells
}

function renderTable(rows: string[]): string {
  const head = splitTableCells(rows[0])
  const body = rows.slice(2).map(splitTableCells)
  const th = head.map((c) => `<th>${inline(c)}</th>`).join('')
  const trs = body
    .map((r) => `<tr>${r.map((c) => `<td>${inline(c)}</td>`).join('')}</tr>`)
    .join('')
  return `<div class="md-table-wrap"><table><thead><tr>${th}</tr></thead><tbody>${trs}</tbody></table></div>`
}

function isTableDivider(line: string): boolean {
  return /^\|?[\s:|-]+\|?$/.test(line) && line.includes('-')
}

function isTableStart(lines: string[], idx: number): boolean {
  if (idx + 1 >= lines.length) return false
  const line = lines[idx]
  return line.includes('|') && line.trim().startsWith('|') && isTableDivider(lines[idx + 1])
}

export function renderSafeMarkdown(source: string): string {
  const lines = source.replace(/\r\n/g, '\n').split('\n')
  const out: string[] = []
  let i = 0
  while (i < lines.length) {
    const line = lines[i]
    //  fenced code block
    if (/^```/.test(line.trimStart())) {
      const rawLang = line.trim().slice(3).trim()
      const lang = /^[A-Za-z0-9_-]+$/.test(rawLang) ? rawLang : ''
      const buf: string[] = []
      i++
      while (i < lines.length && !/^```/.test(lines[i].trimStart())) {
        buf.push(lines[i])
        i++
      }
      i++ // skip closing fence
      const cls = lang ? ` class="lang-${lang}"` : ''
      out.push(`<pre><code${cls}>${escapeHtml(buf.join('\n'))}</code></pre>`)
      continue
    }
    // heading (h1-h6 → h3-h6，避免与页面 h1/h2 争层级)
    const heading = line.match(/^(#{1,6})\s+(.*)$/)
    if (heading) {
      const level = Math.min(6, heading[1].length + 2)
      out.push(`<h${level}>${inline(heading[2])}</h${level}>`)
      i++
      continue
    }
    // table
    if (isTableStart(lines, i)) {
      const rows = [line, lines[i + 1]]
      i += 2
      while (i < lines.length && lines[i].trim().startsWith('|') && lines[i].includes('|')) {
        rows.push(lines[i])
        i++
      }
      out.push(renderTable(rows))
      continue
    }
    // lists
    if (/^\s*[-*]\s+/.test(line)) {
      const items: string[] = []
      while (i < lines.length && /^\s*[-*]\s+/.test(lines[i])) {
        items.push(lines[i].replace(/^\s*[-*]\s+/, ''))
        i++
      }
      out.push(`<ul>${items.map((it) => `<li>${inline(it)}</li>`).join('')}</ul>`)
      continue
    }
    if (/^\s*\d+[.)]\s+/.test(line)) {
      const items: string[] = []
      while (i < lines.length && /^\s*\d+[.)]\s+/.test(lines[i])) {
        items.push(lines[i].replace(/^\s*\d+[.)]\s+/, ''))
        i++
      }
      out.push(`<ol>${items.map((it) => `<li>${inline(it)}</li>`).join('')}</ol>`)
      continue
    }
    // blank / paragraph
    if (!line.trim()) {
      i++
      continue
    }
    const para: string[] = [line]
    i++
    while (
      i < lines.length &&
      lines[i].trim() &&
      !/^(#{1,6})\s+/.test(lines[i]) &&
      !/^```/.test(lines[i].trimStart()) &&
      !/^\s*[-*]\s+/.test(lines[i]) &&
      !/^\s*\d+[.)]\s+/.test(lines[i]) &&
      !isTableStart(lines, i)
    ) {
      para.push(lines[i])
      i++
    }
    out.push(`<p>${inline(para.join('\n')).replace(/\n/g, '<br>')}</p>`)
  }
  return out.join('\n')
}
