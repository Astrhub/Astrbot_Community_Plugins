// @vitest-environment jsdom
import { describe, expect, it } from "vite-plus/test";
import {
  COMMENT_TOOLBARS,
  REPLY_TOOLBARS,
  buildMarkdownImage,
  buildMarkdownLink,
  buildMarkdownTable,
  escapeMarkdownTableCell,
  isAllowedCommentImageUrl,
  sanitizeCommentHtml,
  validateCommentLinkUrl,
} from "./commentMarkdown";

describe("sanitizeCommentHtml", () => {
  it("strips scripts, event handlers, inline styles, and unsafe URLs", () => {
    const dirty = [
      '<p style="color:red">Hello</p>',
      "<script>alert(1)</script>",
      '<img src="https://img.example.com/ok.png" onerror="alert(1)" alt="示例截图">',
      '<a href="javascript:alert(1)">bad</a>',
      '<svg onload="alert(1)"><circle r="10"/></svg>',
      '<input type="text" value="phish">',
    ].join("");

    const result = sanitizeCommentHtml(dirty);

    expect(result).not.toContain("<script");
    expect(result).not.toContain("onerror");
    expect(result).not.toContain("style=");
    expect(result).not.toContain("javascript:");
    expect(result).not.toContain("<svg");
    expect(result).not.toContain("<input");
    expect(result).toContain('src="https://img.example.com/ok.png"');
  });

  it("allows only HTTPS images with descriptive alt text and injects privacy attributes", () => {
    const html = [
      '<figure><img src="http://insecure.example.com/a.png" alt="不安全协议截图"><figcaption>http</figcaption></figure>',
      '<img src="data:image/png;base64,AAA" alt="数据协议截图">',
      '<img src="https://user:pass@img.example.com/auth.png" alt="带凭据链接截图">',
      '<figure><img src="https://cdn.example.com/missing-alt.webp" alt=""><figcaption>missing</figcaption></figure>',
      '<img src="https://cdn.example.com/generic-alt.webp" alt="screenshot">',
      '<img src="https://cdn.example.com/pic.webp" alt="插件配置界面截图">',
    ].join("");

    const wrapper = document.createElement("div");
    wrapper.innerHTML = sanitizeCommentHtml(html);

    const images = wrapper.querySelectorAll("img");
    expect(wrapper.querySelectorAll("img")).toHaveLength(1);
    expect(images[0].getAttribute("src")).toBe("https://cdn.example.com/pic.webp");
    expect(images[0].getAttribute("referrerpolicy")).toBe("no-referrer");
    expect(images[0].getAttribute("loading")).toBe("lazy");
    expect(images[0].getAttribute("decoding")).toBe("async");
    expect(images[0].getAttribute("alt")).toBe("插件配置界面截图");
    expect(wrapper.querySelectorAll("figure")).toHaveLength(0);
  });

  it("downgrades h1-h3 headings so comment content never emits an extra h1", () => {
    const html = "<h1>一级</h1><h2>二级</h2><h3>三级</h3><h4>四级</h4>";

    const wrapper = document.createElement("div");
    wrapper.innerHTML = sanitizeCommentHtml(html);

    expect(wrapper.querySelectorAll("h1, h2, h3")).toHaveLength(0);
    expect(wrapper.querySelector("h4")?.textContent).toBe("一级");
    expect(wrapper.querySelector("h5")?.textContent).toBe("二级");
    expect(wrapper.querySelector("h6")?.textContent).toBe("三级");
  });

  it("forces safe rel and target attributes on external links while preserving md-editor code icons", () => {
    const html = [
      '<a href="https://example.com/docs">文档</a>',
      '<details class="md-editor-code" open><summary class="md-editor-code-head"><span class="md-editor-copy-button"><svg class="md-editor-icon"><rect width="4" height="4"/></svg></span></summary><pre><code>const x = 1;</code></pre></details>',
      '<ul class="contains-task-list"><li class="task-list-item"><input class="task-list-item-checkbox" type="checkbox" checked> Done</li></ul>',
    ].join("");

    const wrapper = document.createElement("div");
    wrapper.innerHTML = sanitizeCommentHtml(html);

    const link = wrapper.querySelector("a");
    expect(link?.getAttribute("target")).toBe("_blank");
    expect(link?.getAttribute("rel")).toBe("noopener noreferrer nofollow ugc");
    expect(wrapper.querySelector("details.md-editor-code svg.md-editor-icon")).not.toBeNull();
    expect(
      wrapper.querySelector("li.task-list-item input[type='checkbox']")?.hasAttribute("disabled"),
    ).toBe(true);
  });

  it("strips external SVG references even inside spoofed md-editor-code-head containers", () => {
    const spoofed = [
      '<div class="md-editor-code-head">',
      '<svg class="md-editor-icon" href="https://evil.example/outer.svg">',
      '<image href="https://evil.example/track.png" />',
      '<use xlink:href="https://evil.example/sprite.svg#icon" />',
      '<path d="M0 0h10" href="https://evil.example/path" />',
      "</svg>",
      '<svg class="spoofed"><circle r="4" /></svg>',
      "</div>",
    ].join("");

    const wrapper = document.createElement("div");
    wrapper.innerHTML = sanitizeCommentHtml(spoofed);

    expect(wrapper.querySelector("svg.spoofed")).toBeNull();
    expect(wrapper.querySelector("image")).toBeNull();
    expect(wrapper.querySelector("use")).toBeNull();
    const iconSvg = wrapper.querySelector("svg.md-editor-icon");
    expect(iconSvg).not.toBeNull();
    expect(iconSvg?.hasAttribute("href")).toBe(false);
    const pathEl = iconSvg?.querySelector("path");
    expect(pathEl).not.toBeNull();
    expect(pathEl?.hasAttribute("href")).toBe(false);
  });
});

describe("comment markdown table helpers", () => {
  it("replaces built-in link, image, and table toolbars with custom slots in comment toolbars", () => {
    expect(COMMENT_TOOLBARS).not.toContain("link");
    expect(COMMENT_TOOLBARS).not.toContain("image");
    expect(COMMENT_TOOLBARS).not.toContain("table");
    expect(COMMENT_TOOLBARS).toEqual(expect.arrayContaining([0, 1, 2]));
    expect(REPLY_TOOLBARS).not.toContain("link");
    expect(REPLY_TOOLBARS).not.toContain("image");
    expect(REPLY_TOOLBARS).not.toContain("table");
    expect(REPLY_TOOLBARS).toEqual(expect.arrayContaining([0, 1]));
  });

  it("allows uploaded storage image URLs with descriptive alt and blocks traversal or scheme-relative URLs", () => {
    expect(isAllowedCommentImageUrl("/v1/storage/public/stobj_123?v=abcdef")).toBe(true);
    expect(isAllowedCommentImageUrl("/v1/storage/public/../secret")).toBe(false);
    expect(isAllowedCommentImageUrl("//evil.example/a.png")).toBe(false);

    const html = [
      '<img src="/v1/storage/public/stobj_123" alt="配置效果图">',
      '<img src="/v1/storage/public/stobj_456" alt="截图">',
      '<img src="/v1/storage/public/../secret" alt="越权地址">',
    ].join("");
    const wrapper = document.createElement("div");
    wrapper.innerHTML = sanitizeCommentHtml(html);

    const images = wrapper.querySelectorAll("img");
    expect(images).toHaveLength(1);
    expect(images[0].getAttribute("src")).toBe("/v1/storage/public/stobj_123");
    expect(images[0].getAttribute("alt")).toBe("配置效果图");
  });

  it("validates and serializes links and images cleanly", () => {
    expect(validateCommentLinkUrl("https://docs.example.com/guide")).toBe(
      "https://docs.example.com/guide",
    );
    expect(validateCommentLinkUrl("#usage")).toBe("#usage");
    expect(validateCommentLinkUrl("mailto:hi@example.com")).toBe("mailto:hi@example.com");
    expect(validateCommentLinkUrl("javascript:alert(1)")).toBeNull();

    expect(buildMarkdownLink("说明 [v2]\n文档", "https://example.com/a(1)")).toBe(
      "[说明 \\[v2\\] 文档](https://example.com/a%281%29)",
    );
    expect(buildMarkdownImage("配置 截图示例", "/v1/storage/public/stobj_1")).toBe(
      "![配置 截图示例](/v1/storage/public/stobj_1)",
    );
  });

  it("escapes pipes and newlines in table cells", () => {
    expect(escapeMarkdownTableCell("  a | b\nc\r\nd  ")).toBe("a \\| b c d");
  });

  it("serializes headers, alignments, and ragged rows into a GFM table", () => {
    const markdown = buildMarkdownTable({
      headers: ["功能", "", "a|b\nc"],
      alignments: ["left", "center", "right"],
      rows: [["支持", "99%", "是"], ["仅一项"]],
    });

    expect(markdown).toBe(
      [
        "| 功能 | 列 2 | a\\|b c |",
        "| --- | :---: | ---: |",
        "| 支持 | 99% | 是 |",
        "| 仅一项 |  |  |",
      ].join("\n"),
    );
  });
});
