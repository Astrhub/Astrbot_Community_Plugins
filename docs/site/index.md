---
layout: page
sidebar: false
aside: false
title: Astrhub 插件市场文档
titleTemplate: false
description: 在 AstrBot 中添加社区插件源并安装插件，了解多平台提交、metadata.yaml 规范与社区源 CDN 审查流程，或搭建属于自己的插件市场。
---

<div class="handbook-home">
  <section class="handbook-hero" aria-labelledby="handbook-hero-title">
    <div class="handbook-hero-inner">
      <div class="handbook-hero-copy">
        <p class="handbook-kicker">
          <span class="handbook-kicker-dot" aria-hidden="true"></span>
          <span>Astrhub 插件市场 · 官方文档</span>
        </p>
        <h1 id="handbook-hero-title">Astrhub 插件市场文档</h1>
        <p class="handbook-lead">
          在 AstrBot 中添加社区插件源并安装插件，了解多平台提交、metadata.yaml 规范与社区源 CDN 审查流程，或搭建属于自己的插件市场。
        </p>
        <div class="handbook-hero-actions">
          <a class="handbook-btn-primary" href="./guide/install.html">
            <span>开始安装插件</span>
            <span aria-hidden="true">→</span>
          </a>
          <a
            class="handbook-btn-secondary"
            href="https://plugins.eloina.cn"
            target="_blank"
            rel="noopener noreferrer"
          >
            <span>访问插件市场</span>
            <span aria-hidden="true">↗</span>
          </a>
        </div>
      </div>
      <PluginSourceCopy />
    </div>
  </section>
  <section class="handbook-section" aria-labelledby="role-guides-heading">
    <div class="handbook-section-head">
      <h2 id="role-guides-heading">按使用场景查阅</h2>
      <p>根据你当前的角色与目标，直接进入对应文档</p>
    </div>
    <div class="handbook-grid">
      <article class="handbook-card">
        <div class="handbook-card-top">
          <span class="handbook-card-icon" aria-hidden="true">
            <svg viewBox="0 0 20 20" fill="none">
              <path
                d="M10 3V12M10 12L6.5 8.5M10 12L13.5 8.5M4 14.5V15.5C4 16.0523 4.44772 16.5 5 16.5H15C15.5523 16.5 16 16.0523 16 15.5V14.5"
                stroke="currentColor"
                stroke-width="1.6"
                stroke-linecap="round"
                stroke-linejoin="round"
              />
            </svg>
          </span>
          <span class="handbook-card-tag">插件用户</span>
        </div>
        <h3 class="handbook-card-title">
          <a href="./guide/install.html">使用社区插件</a>
        </h3>
        <p class="handbook-card-desc">
          在 AstrBot 中添加社区插件源、从插件详情页一键跳转到 WebUI 安装，或复制仓库链接直接安装并确认加载状态。
        </p>
        <div class="handbook-card-links">
          <a href="./guide/install.html">安装与配置插件源</a>
          <a href="./guide/faq.html">常见问题排查</a>
        </div>
      </article>
      <article class="handbook-card">
        <div class="handbook-card-top">
          <span class="handbook-card-icon" aria-hidden="true">
            <svg viewBox="0 0 20 20" fill="none">
              <path
                d="M7 6L3.5 10L7 14M13 6L16.5 10L13 14M11 4.5L9 15.5"
                stroke="currentColor"
                stroke-width="1.6"
                stroke-linecap="round"
                stroke-linejoin="round"
              />
            </svg>
          </span>
          <span class="handbook-card-tag">插件开发者</span>
        </div>
        <h3 class="handbook-card-title">
          <a href="./guide/publish.html">发布与维护插件</a>
        </h3>
        <p class="handbook-card-desc">
          通过五大代码托管平台 OAuth 或 GitHub App 组织授权提交插件，按规范维护 metadata.yaml，并了解可选社区源 CDN 与版本审查流程。
        </p>
        <div class="handbook-card-links">
          <a href="./guide/publish.html">提交与管理插件</a>
          <a href="./guide/metadata.html">metadata.yaml 规范</a>
          <a href="./guide/cdn-review.html">CDN 与版本审查</a>
        </div>
      </article>
      <article class="handbook-card">
        <div class="handbook-card-top">
          <span class="handbook-card-icon" aria-hidden="true">
            <svg viewBox="0 0 20 20" fill="none">
              <rect
                x="3.5"
                y="4"
                width="13"
                height="5"
                rx="1.5"
                stroke="currentColor"
                stroke-width="1.6"
              />
              <rect
                x="3.5"
                y="11"
                width="13"
                height="5"
                rx="1.5"
                stroke="currentColor"
                stroke-width="1.6"
              />
              <circle cx="6.5" cy="6.5" r="0.9" fill="currentColor" />
              <circle cx="6.5" cy="13.5" r="0.9" fill="currentColor" />
            </svg>
          </span>
          <span class="handbook-card-tag">自建运维</span>
        </div>
        <h3 class="handbook-card-title">
          <a href="./guide/self-host.html">自建插件市场</a>
        </h3>
        <p class="handbook-card-desc">
          选择本地单进程版或完整社区版启动自己的市场实例，了解首次初始化向导、环境变量以及审查沙箱边界。
        </p>
        <div class="handbook-card-links">
          <a href="./guide/self-host.html">选择与部署模式</a>
        </div>
      </article>
      <article class="handbook-card">
        <div class="handbook-card-top">
          <span class="handbook-card-icon" aria-hidden="true">
            <svg viewBox="0 0 20 20" fill="none">
              <path
                d="M4.5 6.5H15.5M4.5 10H11.5M4.5 13.5H9.5M14 11.5L16 13.5L14 15.5"
                stroke="currentColor"
                stroke-width="1.6"
                stroke-linecap="round"
                stroke-linejoin="round"
              />
            </svg>
          </span>
          <span class="handbook-card-tag">接口集成</span>
        </div>
        <h3 class="handbook-card-title">
          <a href="./guide/api.html">API 与机器可读接入</a>
        </h3>
        <p class="handbook-card-desc">
          调用公开只读接口获取插件数据，了解 API Key 创建与权限边界，并按当前身份浏览动态裁剪的接口契约。
        </p>
        <div class="handbook-card-links">
          <a href="./guide/api.html">接入说明与权限</a>
          <a href="https://plugins.eloina.cn/docs/rest" target="_blank" rel="noopener noreferrer"
            >在线 REST API 调试 ↗</a
          >
        </div>
      </article>
    </div>
  </section>
  <section class="handbook-section" aria-labelledby="quick-links-heading">
    <div class="handbook-section-head">
      <h2 id="quick-links-heading">常用入口速查</h2>
      <p>官方插件市场实例上的核心页面与接口地址</p>
    </div>
    <div class="handbook-quick-grid">
      <div class="handbook-quick-card">
        <h3>插件源与浏览</h3>
        <ul class="handbook-quick-list">
          <li>
            <a href="https://plugins.eloina.cn" target="_blank" rel="noopener noreferrer"
              >插件市场首页 ↗</a
            >
            <code class="handbook-path-pill">/</code>
          </li>
          <li>
            <a
              href="https://plugins.eloina.cn/plugins.json"
              target="_blank"
              rel="noopener noreferrer"
              >AstrBot 插件源 ↗</a
            >
            <code class="handbook-path-pill">/plugins.json</code>
          </li>
        </ul>
      </div>
      <div class="handbook-quick-card">
        <h3>开发者常用页面</h3>
        <ul class="handbook-quick-list">
          <li>
            <a href="https://plugins.eloina.cn/submit" target="_blank" rel="noopener noreferrer"
              >提交插件 ↗</a
            >
            <code class="handbook-path-pill">/submit</code>
          </li>
          <li>
            <a
              href="https://plugins.eloina.cn/plugin-workbench"
              target="_blank"
              rel="noopener noreferrer"
              >版本审查工作台 ↗</a
            >
            <code class="handbook-path-pill">/plugin-workbench</code>
          </li>
          <li>
            <a
              href="https://plugins.eloina.cn/settings/personal"
              target="_blank"
              rel="noopener noreferrer"
              >个人设置与密钥 ↗</a
            >
            <code class="handbook-path-pill">/settings/personal</code>
          </li>
        </ul>
      </div>
      <div class="handbook-quick-card">
        <h3>接口与延伸阅读</h3>
        <ul class="handbook-quick-list">
          <li>
            <a href="https://plugins.eloina.cn/docs/rest" target="_blank" rel="noopener noreferrer"
              >REST API 文档 ↗</a
            >
            <code class="handbook-path-pill">/docs/rest</code>
          </li>
          <li>
            <a
              href="https://plugins.eloina.cn/openapi.json"
              target="_blank"
              rel="noopener noreferrer"
              >OpenAPI 契约 ↗</a
            >
            <code class="handbook-path-pill">/openapi.json</code>
          </li>
          <li>
            <a href="https://plugins.eloina.cn/llms.txt" target="_blank" rel="noopener noreferrer"
              >LLM 接入索引 ↗</a
            >
            <code class="handbook-path-pill">/llms.txt</code>
          </li>
          <li>
            <a
              href="https://docs.astrbot.app/dev/star/plugin-new.html"
              target="_blank"
              rel="noopener noreferrer"
              >AstrBot 插件开发指南 ↗</a
            >
            <code class="handbook-path-pill">外部文档</code>
          </li>
        </ul>
      </div>
    </div>
  </section>
</div>
