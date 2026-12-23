import { describe, it } from 'node:test'
import assert from 'node:assert/strict'
import { renderSafeMarkdown } from '../src/lib/markdown.ts'

describe('renderSafeMarkdown', () => {
  it('escapes raw HTML tags and dangerous attributes', () => {
    const html = renderSafeMarkdown('<script>alert(1)</script> & <img src=x onerror=alert(1)>')
    assert.ok(!html.includes('<script>'))
    assert.ok(!html.includes('<img'))
    assert.ok(html.includes('&lt;script&gt;alert(1)&lt;/script&gt;'))
  })

  it('allows safe internal and https links while stripping dangerous protocols', () => {
    const html = renderSafeMarkdown(
      [
        '[task](/console/tasks/abc)',
        '[docs](https://example.org/doc)',
        '[xss](javascript:alert(1))',
        '[proto](//evil.example/a)',
        '[slash](/\\evil.example/a)',
        '[data](data:text/html,hi)',
      ].join(' '),
    )
    assert.ok(html.includes('<a href="/console/tasks/abc">task</a>'))
    assert.ok(
      html.includes(
        '<a href="https://example.org/doc" target="_blank" rel="noopener noreferrer">docs</a>',
      ),
    )
    assert.ok(!html.includes('javascript:'))
    assert.ok(!html.includes('evil.example'))
    assert.ok(!html.includes('data:text/html'))
    assert.ok(html.includes('xss'))
  })

  it('restricts fenced code block language to [A-Za-z0-9_-]+ to prevent class injection', () => {
    const safe = renderSafeMarkdown('```python\nprint(1)\n```')
    assert.equal(safe, '<pre><code class="lang-python">print(1)</code></pre>')

    const safeHyphen = renderSafeMarkdown('```vue-html_2\n<div></div>\n```')
    assert.equal(safeHyphen, '<pre><code class="lang-vue-html_2">&lt;div&gt;&lt;/div&gt;</code></pre>')

    const multiClass = renderSafeMarkdown('```python extra-class\nprint(1)\n```')
    assert.equal(multiClass, '<pre><code>print(1)</code></pre>')

    const injection = renderSafeMarkdown('```js" onclick="alert(1)\nx()\n```')
    assert.equal(injection, '<pre><code>x()</code></pre>')
  })

  it('renders headings h1 through h6 mapped safely to h3-h6', () => {
    const md = [
      '# H1',
      '## H2',
      '### H3',
      '#### H4',
      '##### H5',
      '###### H6',
    ].join('\n')
    const html = renderSafeMarkdown(md)
    assert.equal(
      html,
      [
        '<h3>H1</h3>',
        '<h4>H2</h4>',
        '<h5>H3</h5>',
        '<h6>H4</h6>',
        '<h6>H5</h6>',
        '<h6>H6</h6>',
      ].join('\n'),
    )
  })

  it('stops paragraph collection when a table immediately follows and wraps table in .md-table-wrap', () => {
    const md = [
      'Summary paragraph before table',
      '| Sample | ST |',
      '| --- | --- |',
      '| S1 | 11 |',
    ].join('\n')
    const html = renderSafeMarkdown(md)
    assert.equal(
      html,
      [
        '<p>Summary paragraph before table</p>',
        '<div class="md-table-wrap"><table><thead><tr><th>Sample</th><th>ST</th></tr></thead><tbody><tr><td>S1</td><td>11</td></tr></tbody></table></div>',
      ].join('\n'),
    )
  })

  it('preserves inline code and strips forged placeholder control bytes', () => {
    const html = renderSafeMarkdown('Use `*not italic*` and \u0001LINK0\u0001 [a*b](/samples/S1)')
    assert.ok(html.includes('<code>*not italic*</code>'))
    assert.ok(html.includes('LINK0'))
    assert.ok(html.includes('<a href="/samples/S1">a*b</a>'))
  })
})
