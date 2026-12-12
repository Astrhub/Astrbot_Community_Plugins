import type { Theme } from 'vitepress'
import DefaultTheme from 'vitepress/theme-without-fonts'
import '../../../apps/market-web/src/assets/theme.css'
import HandbookIcon from './HandbookIcon.vue'
import PluginSourceCopy from './PluginSourceCopy.vue'
import './handbook.css'

export default {
  extends: DefaultTheme,
  enhanceApp({ app }) {
    app.component('HandbookIcon', HandbookIcon)
    app.component('PluginSourceCopy', PluginSourceCopy)
  },
} satisfies Theme
