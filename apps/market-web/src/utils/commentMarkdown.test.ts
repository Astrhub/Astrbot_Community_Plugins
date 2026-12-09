// @vitest-environment jsdom
import { describe, expect, it } from "vite-plus/test";
import { sanitizeCommentHtml } from "./commentMarkdown";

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

  it("allows only HTTPS images without credentials and injects privacy and fallback attributes", () => {
    const html = [
      '<figure><img src="http://insecure.example.com/a.png" alt="http"><figcaption>http</figcaption></figure>',
      '<img src="data:image/png;base64,AAA" alt="data">',
      '<img src="https://user:pass@img.example.com/auth.png" alt="auth">',
      '<img src="https://cdn.example.com/pic.webp" alt="">',
    ].join("");

    const wrapper = document.createElement("div");
    wrapper.innerHTML = sanitizeCommentHtml(html);

    const images = wrapper.querySelectorAll("img");
    expect(images).toHaveLength(1);
    expect(images[0].getAttribute("src")).toBe("https://cdn.example.com/pic.webp");
    expect(images[0].getAttribute("referrerpolicy")).toBe("no-referrer");
    expect(images[0].getAttribute("loading")).toBe("lazy");
    expect(images[0].getAttribute("decoding")).toBe("async");
    expect(images[0].getAttribute("alt")).toBe("评论附图");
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
});
