import { writeFileSync } from 'node:fs'
import { join } from 'node:path'
import { fileURLToPath } from 'node:url'
import { defineConfig } from 'vitepress'

const docsOrigin = 'https://astrhub.org'
const market = 'https://plugins.eloina.cn'

function canonicalUrl(relativePath: string): string {
  const normalized = relativePath.replace(/(^|\/)index\.md$/, '$1').replace(/\.md$/, '.html')
  return normalized ? `${docsOrigin}/${normalized}` : `${docsOrigin}/`
}

function tokenizeZh(text: string): string[] {
  if (typeof Intl !== 'undefined' && typeof Intl.Segmenter === 'function') {
    const words = new Intl.Segmenter('zh-CN', { granularity: 'word' }).segment(text)
    const tokens: string[] = []
    for (const word of words) {
      if (word.isWordLike) tokens.push(word.segment)
    }
    return tokens
  }
  return text.match(/[a-zA-Z0-9_.-]+|[\u4e00-\u9fff]/g) ?? []
}

export default defineConfig({
  lang: 'zh-CN',
  title: 'Astrhub 插件市场文档',
  titleTemplate: ':title - Astrhub 插件市场文档',
  description:
    'Astrhub 插件市场使用与运维文档，涵盖在 AstrBot 中安装社区插件、发布与审查插件、自建部署以及 API 接入。',
  srcDir: 'site',
  sitemap: {
    hostname: docsOrigin,
  },
  head: [
    ['link', { rel: 'icon', type: 'image/webp', href: '/logo.webp?v=20261212' }],
    ['meta', { property: 'og:type', content: 'website' }],
    ['meta', { property: 'og:site_name', content: 'Astrhub 插件市场文档' }],
    ['meta', { property: 'og:image', content: `${docsOrigin}/og-cover.png` }],
  ],
  transformHead({ pageData }) {
    const url = canonicalUrl(pageData.relativePath)
    const pageTitle = pageData.title
      ? pageData.frontmatter.titleTemplate === false
        ? pageData.title
        : `${pageData.title} - Astrhub 插件市场文档`
      : 'Astrhub 插件市场文档'
    const pageDesc =
      pageData.description ||
      'Astrhub 插件市场使用与运维文档，涵盖在 AstrBot 中安装社区插件、发布与审查插件、自建部署以及 API 接入。'
    return [
      ['link', { rel: 'canonical', href: url }],
      ['meta', { property: 'og:url', content: url }],
      ['meta', { property: 'og:title', content: pageTitle }],
      ['meta', { property: 'og:description', content: pageDesc }],
    ]
  },
  buildEnd(siteConfig) {
    writeFileSync(
      join(siteConfig.outDir, 'robots.txt'),
      `User-agent: *\nAllow: /\n\nSitemap: ${docsOrigin}/sitemap.xml\n`,
      'utf-8',
    )
  },
  vite: {
    publicDir: fileURLToPath(new URL('../../apps/market-web/public/', import.meta.url)),
  },
  markdown: {
    container: {
      tipLabel: '提示',
      warningLabel: '注意',
      dangerLabel: '警告',
      infoLabel: '说明',
      detailsLabel: '查看详情',
    },
  },
  themeConfig: {
    siteTitle: 'Astrhub 插件市场',
    logo: { src: '/logo.webp?v=20261212', alt: 'Astrhub 插件市场' },
    nav: [
      { text: '使用指南', link: '/guide/install', activeMatch: '^/guide/(install|faq)' },
      {
        text: '开发者发布',
        link: '/guide/publish',
        activeMatch: '^/guide/(publish|metadata|cdn-review)',
      },
      { text: '自建部署', link: '/guide/self-host', activeMatch: '^/guide/self-host' },
      { text: 'API 接入', link: '/guide/api', activeMatch: '^/guide/api' },
      {
        text: '在线服务',
        items: [
          { text: '访问插件市场', link: market },
          { text: '在线 REST API 调试', link: `${market}/docs/rest` },
          { text: 'AstrBot 官方文档', link: 'https://docs.astrbot.app/' },
        ],
      },
    ],
    socialLinks: [
      {
        icon: 'github',
        link: 'https://github.com/Astrhub/Astrbot_Community_Plugins',
        ariaLabel: 'GitHub 仓库',
      },
    ],
    sidebar: {
      '/guide/': [
        {
          text: '使用插件',
          items: [
            { text: '安装与配置插件源', link: '/guide/install' },
            { text: '常见问题', link: '/guide/faq' },
          ],
        },
        {
          text: '开发者发布',
          items: [
            { text: '提交与协同管理', link: '/guide/publish' },
            { text: 'metadata.yaml 元数据规范', link: '/guide/metadata' },
            { text: '社区源 CDN 与版本审查', link: '/guide/cdn-review' },
          ],
        },
        {
          text: '自建与集成',
          items: [
            { text: '自建插件市场', link: '/guide/self-host' },
            { text: 'REST API 与机器可读接入', link: '/guide/api' },
          ],
        },
      ],
    },
    footer: {
      message: '基于 AGPL-3.0-only 开源 · 与 Astrhub 插件市场同步维护',
      copyright: '© 2026 Astrhub',
    },
    search: {
      provider: 'local',
      options: {
        miniSearch: {
          options: {
            tokenize: tokenizeZh,
          },
          searchOptions: { combineWith: 'AND' },
        },
        translations: {
          button: { buttonText: '搜索文档', buttonAriaLabel: '搜索文档' },
          modal: {
            displayDetails: '显示详情',
            resetButtonTitle: '清除搜索',
            backButtonTitle: '返回',
            noResultsText: '没有找到相关章节',
            footer: { selectText: '选择', navigateText: '切换', closeText: '关闭' },
          },
        },
      },
    },
    outline: { label: '本页目录', level: [2, 3] },
    docFooter: { prev: '上一篇', next: '下一篇' },
    sidebarMenuLabel: '章节目录',
    returnToTopLabel: '返回顶部',
    darkModeSwitchLabel: '主题',
    darkModeSwitchTitle: '切换至深色',
    lightModeSwitchTitle: '切换至浅色',
    skipToContentLabel: '跳到正文',
  },
})
