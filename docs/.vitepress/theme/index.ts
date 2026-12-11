import type { Theme } from 'vitepress'
import DefaultTheme from 'vitepress/theme-without-fonts'
import '../../../apps/market-web/src/assets/theme.css'
import PluginSourceCopy from './PluginSourceCopy.vue'
import './handbook.css'

export default {
  extends: DefaultTheme,
  enhanceApp({ app }) {
    app.component('PluginSourceCopy', PluginSourceCopy)
  },
} satisfies Theme
