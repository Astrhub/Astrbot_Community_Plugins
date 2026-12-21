---
layout: page
sidebar: false
aside: false
title: Astrhub 插件市场文档
titleTemplate: false
description: 在 AstrBot 中添加社区插件源并安装插件，了解多平台提交、团队协同管理、metadata.yaml 规范与社区源 CDN 审查流程，或搭建属于自己的插件市场。
---

<div class="handbook-home">
  <section class="handbook-hero" aria-labelledby="handbook-hero-title">
    <div class="handbook-hero-inner">
      <div class="handbook-hero-copy">
        <h1 id="handbook-hero-title">插件安装、发布与运维指南</h1>
        <p class="handbook-lead">
          面向 AstrBot 生态的官方文档，对应公开市场实例 plugins.eloina.cn 与开源自建版本。
        </p>
        <div class="handbook-hero-actions">
          <a class="handbook-btn-primary" href="./guide/install.html">
            <span>开始安装插件</span>
            <HandbookIcon name="arrow-right" :size="14" class="handbook-btn-icon" />
          </a>
          <a
            class="handbook-btn-secondary"
            href="https://plugins.eloina.cn"
            target="_blank"
            rel="noopener noreferrer"
          >
            <span>访问插件市场</span>
            <HandbookIcon name="external-link" :size="13" class="handbook-btn-icon" />
          </a>
        </div>
      </div>
      <PluginSourceCopy />
    </div>
  </section>
  <section class="handbook-section" aria-labelledby="role-guides-heading">
    <div class="handbook-section-head">
      <h2 id="role-guides-heading">按场景查阅</h2>
    </div>
    <div class="handbook-grid">
      <article class="handbook-card">
        <div class="handbook-card-top">
          <span class="handbook-card-icon" aria-hidden="true">
            <HandbookIcon name="download" :size="15" />
          </span>
          <span class="handbook-card-tag">用户</span>
        </div>
        <h3 class="handbook-card-title">
          <a href="./guide/install.html">使用社区插件</a>
        </h3>
        <p class="handbook-card-desc">
          支持面板配置插件源、详情页一键跳转 WebUI 或粘贴单仓库链接直接安装。
        </p>
        <div class="handbook-card-links">
          <a href="./guide/install.html">
            <span>安装与配置插件源</span>
            <HandbookIcon name="arrow-right" :size="13" class="handbook-inline-arrow" />
          </a>
          <a href="./guide/faq.html">
            <span>常见问题</span>
            <HandbookIcon name="arrow-right" :size="13" class="handbook-inline-arrow" />
          </a>
        </div>
      </article>
      <article class="handbook-card">
        <div class="handbook-card-top">
          <span class="handbook-card-icon handbook-card-icon--indigo" aria-hidden="true">
            <HandbookIcon name="code" :size="15" />
          </span>
          <span class="handbook-card-tag">开发者</span>
        </div>
        <h3 class="handbook-card-title">
          <a href="./guide/publish.html">发布与协作维护</a>
        </h3>
        <p class="handbook-card-desc">
          覆盖五大 Git 平台 OAuth、GitHub App 组织仓库授权与主号显式邀请协作。
        </p>
        <div class="handbook-card-links">
          <a href="./guide/publish.html">
            <span>提交与协同管理</span>
            <HandbookIcon name="arrow-right" :size="13" class="handbook-inline-arrow" />
          </a>
          <a href="./guide/metadata.html">
            <span>metadata.yaml 规范</span>
            <HandbookIcon name="arrow-right" :size="13" class="handbook-inline-arrow" />
          </a>
          <a href="./guide/cdn-review.html">
            <span>CDN 与版本审查</span>
            <HandbookIcon name="arrow-right" :size="13" class="handbook-inline-arrow" />
          </a>
        </div>
      </article>
      <article class="handbook-card">
        <div class="handbook-card-top">
          <span class="handbook-card-icon handbook-card-icon--teal" aria-hidden="true">
            <HandbookIcon name="server" :size="15" />
          </span>
          <span class="handbook-card-tag">运维</span>
        </div>
        <h3 class="handbook-card-title">
          <a href="./guide/self-host.html">自建插件市场</a>
        </h3>
        <p class="handbook-card-desc">
          提供本地单进程与完整社区两种 Docker Compose 模式，以及外部审查隔离边界说明。
        </p>
        <div class="handbook-card-links">
          <a href="./guide/self-host.html">
            <span>部署模式与配置</span>
            <HandbookIcon name="arrow-right" :size="13" class="handbook-inline-arrow" />
          </a>
        </div>
      </article>
      <article class="handbook-card">
        <div class="handbook-card-top">
          <span class="handbook-card-icon handbook-card-icon--amber" aria-hidden="true">
            <HandbookIcon name="terminal" :size="15" />
          </span>
          <span class="handbook-card-tag">集成</span>
        </div>
        <h3 class="handbook-card-title">
          <a href="./guide/api.html">API 与机器可读接入</a>
        </h3>
        <p class="handbook-card-desc">
          提供公开只读接口、作用域隔离的 API Key，以及按身份动态裁剪的 OpenAPI 契约。
        </p>
        <div class="handbook-card-links">
          <a href="./guide/api.html">
            <span>接入说明与权限</span>
            <HandbookIcon name="arrow-right" :size="13" class="handbook-inline-arrow" />
          </a>
          <a href="https://plugins.eloina.cn/docs/rest" target="_blank" rel="noopener noreferrer">
            <span>在线 REST API 调试</span>
            <HandbookIcon name="external-link" :size="12" />
          </a>
        </div>
      </article>
    </div>
  </section>
  <section class="handbook-section" aria-labelledby="quick-links-heading">
    <div class="handbook-section-head">
      <h2 id="quick-links-heading">常用入口</h2>
    </div>
    <div class="handbook-quick-grid">
      <div class="handbook-quick-card">
        <h3 class="handbook-quick-head">
          <HandbookIcon name="compass" :size="14" class="handbook-quick-head-icon" />
          <span>插件源与浏览</span>
        </h3>
        <ul class="handbook-quick-list">
          <li>
            <a
              class="handbook-quick-link"
              href="https://plugins.eloina.cn"
              target="_blank"
              rel="noopener noreferrer"
            >
              <span class="handbook-quick-label">
                <span>插件市场首页</span>
                <HandbookIcon name="external-link" :size="11" class="handbook-quick-ext" />
              </span>
              <code class="handbook-path-pill">/</code>
            </a>
          </li>
          <li>
            <a
              class="handbook-quick-link"
              href="https://plugins.eloina.cn/plugins.json"
              target="_blank"
              rel="noopener noreferrer"
            >
              <span class="handbook-quick-label">
                <span>AstrBot 插件源</span>
                <HandbookIcon name="external-link" :size="11" class="handbook-quick-ext" />
              </span>
              <code class="handbook-path-pill">/plugins.json</code>
            </a>
          </li>
        </ul>
      </div>
      <div class="handbook-quick-card">
        <h3 class="handbook-quick-head">
          <HandbookIcon name="layers" :size="14" class="handbook-quick-head-icon" />
          <span>开发者与协作</span>
        </h3>
        <ul class="handbook-quick-list">
          <li>
            <a
              class="handbook-quick-link"
              href="https://plugins.eloina.cn/submit"
              target="_blank"
              rel="noopener noreferrer"
            >
              <span class="handbook-quick-label">
                <span>提交插件</span>
                <HandbookIcon name="external-link" :size="11" class="handbook-quick-ext" />
              </span>
              <code class="handbook-path-pill">/submit</code>
            </a>
          </li>
          <li>
            <a
              class="handbook-quick-link"
              href="https://plugins.eloina.cn/plugin-workbench"
              target="_blank"
              rel="noopener noreferrer"
            >
              <span class="handbook-quick-label">
                <span>版本审查工作台</span>
                <HandbookIcon name="external-link" :size="11" class="handbook-quick-ext" />
              </span>
              <code class="handbook-path-pill">/plugin-workbench</code>
            </a>
          </li>
          <li>
            <a
              class="handbook-quick-link"
              href="https://plugins.eloina.cn/settings/personal?section=collaboration"
              target="_blank"
              rel="noopener noreferrer"
            >
              <span class="handbook-quick-label">
                <span>协同管理</span>
                <HandbookIcon name="external-link" :size="11" class="handbook-quick-ext" />
              </span>
              <code class="handbook-path-pill">?section=collaboration</code>
            </a>
          </li>
          <li>
            <a
              class="handbook-quick-link"
              href="https://plugins.eloina.cn/settings/personal"
              target="_blank"
              rel="noopener noreferrer"
            >
              <span class="handbook-quick-label">
                <span>个人设置与密钥</span>
                <HandbookIcon name="external-link" :size="11" class="handbook-quick-ext" />
              </span>
              <code class="handbook-path-pill">/settings/personal</code>
            </a>
          </li>
        </ul>
      </div>
      <div class="handbook-quick-card">
        <h3 class="handbook-quick-head">
          <HandbookIcon name="book-open" :size="14" class="handbook-quick-head-icon" />
          <span>接口与延伸阅读</span>
        </h3>
        <ul class="handbook-quick-list">
          <li>
            <a
              class="handbook-quick-link"
              href="https://plugins.eloina.cn/docs/rest"
              target="_blank"
              rel="noopener noreferrer"
            >
              <span class="handbook-quick-label">
                <span>REST API 文档</span>
                <HandbookIcon name="external-link" :size="11" class="handbook-quick-ext" />
              </span>
              <code class="handbook-path-pill">/docs/rest</code>
            </a>
          </li>
          <li>
            <a
              class="handbook-quick-link"
              href="https://plugins.eloina.cn/openapi.json"
              target="_blank"
              rel="noopener noreferrer"
            >
              <span class="handbook-quick-label">
                <span>OpenAPI 契约</span>
                <HandbookIcon name="external-link" :size="11" class="handbook-quick-ext" />
              </span>
              <code class="handbook-path-pill">/openapi.json</code>
            </a>
          </li>
          <li>
            <a
              class="handbook-quick-link"
              href="https://plugins.eloina.cn/llms.txt"
              target="_blank"
              rel="noopener noreferrer"
            >
              <span class="handbook-quick-label">
                <span>LLM 接入索引</span>
                <HandbookIcon name="external-link" :size="11" class="handbook-quick-ext" />
              </span>
              <code class="handbook-path-pill">/llms.txt</code>
            </a>
          </li>
          <li>
            <a
              class="handbook-quick-link"
              href="https://docs.astrbot.app/dev/star/plugin-new.html"
              target="_blank"
              rel="noopener noreferrer"
            >
              <span class="handbook-quick-label">
                <span>AstrBot 插件开发指南</span>
                <HandbookIcon name="external-link" :size="11" class="handbook-quick-ext" />
              </span>
            </a>
          </li>
        </ul>
      </div>
    </div>
  </section>
</div>
