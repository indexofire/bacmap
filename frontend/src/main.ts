import { createApp } from 'vue'
import App from './App.vue'
import router from './router'
import { initDensity } from './lib/prefs'
import { initTheme } from './composables/useTheme'
import './styles/tokens.css'
import './styles/app.css'
import './styles/themes/light.css'
import './styles/themes/gray.css'
import './styles/themes/mist.css'
import './styles/themes/ink.css'

initTheme()
initDensity()
createApp(App).use(router).mount('#app')
