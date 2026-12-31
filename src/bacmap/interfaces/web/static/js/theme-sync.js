/* bacmap legacy 页面主题同步（v1.10.23 / v1.10.71 / v1.10.112）。
 *
 * 与 Vue 控制台同源共享 localStorage（bacmap-theme）；经 CSP
 * script-src 'self' 允许（外置同源文件，内联会被拦）。嵌入 iframe
 * （控制台 LegacyEmbedView）时自动跟随控制台当前主题；第三方主题
 * 通过同一 /api/v1/themes/<id>/theme.css 资源加载。
 */
(function () {
  var builtin = { dark: 1, light: 1 }
  var alias = { gray: 'light', mist: 'light' }
  var script = document.currentScript
  try {
    var saved = localStorage.getItem('bacmap-theme')
    var pref = /^[a-z][a-z0-9-]{1,31}$/.test(saved || '') ? saved : 'light'
    if (alias[pref]) {
      pref = alias[pref]
      try {
        localStorage.setItem('bacmap-theme', pref)
      } catch (e2) {}
    }
    var systemDark = window.matchMedia('(prefers-color-scheme: dark)').matches
    var resolved = pref === 'system' ? (systemDark ? 'dark' : 'light') : pref
    document.documentElement.dataset.theme = resolved
    if (!builtin[resolved]) {
      var base = script && script.src ? script.src : window.location.href
      var link = document.createElement('link')
      link.rel = 'stylesheet'
      link.href = new URL(
        '../../api/v1/themes/' + encodeURIComponent(resolved) + '/theme.css',
        base,
      ).href
      document.head.appendChild(link)
    }
    var scheme = localStorage.getItem('bacmap-theme-scheme')
    if (!scheme && builtin[resolved]) {
      scheme = resolved === 'dark' ? 'dark' : 'light'
    }
    if (scheme) document.documentElement.style.colorScheme = scheme
  } catch (e) {
    document.documentElement.dataset.theme = 'light'
  }
})()
