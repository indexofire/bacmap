(function () {
  var builtin = { dark: 1, light: 1 }
  var alias = { gray: 'light', mist: 'light' }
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
      var script = document.currentScript
      var base = script && script.src ? script.src : window.location.href
      var link = document.createElement('link')
      link.rel = 'stylesheet'
      link.href = new URL(
        '../api/v1/themes/' + encodeURIComponent(resolved) + '/theme.css',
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
