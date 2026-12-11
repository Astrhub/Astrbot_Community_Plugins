# 市场使用文档

`site/` 是公开文档站的 Markdown 源目录，主题配色与品牌素材直接复用同仓库 `apps/market-web/` 的样式和静态资源。

## 目录维护说明

- 主页入口位于 `site/index.md`，右侧一键复制卡片组件位于 `.vitepress/theme/PluginSourceCopy.vue`。
- 新增或调整章节后，需要在 `.vitepress/config.mts` 的 `sidebar['/guide/']` 中登记对应条目；桌面端左侧栏、移动端目录抽屉和本地搜索索引会在构建时自动同步。

## 本地构建与预览

在仓库根目录执行以下命令（需提前安装 Node.js、npm 与 Python 3）：

```sh
npm --prefix docs ci
npm --prefix docs run build
npm --prefix docs run preview
```

执行后访问 `http://127.0.0.1:4174/` 即可查看页面。修改文档后重新运行 `npm --prefix docs run build` 并刷新浏览器即可生效。
