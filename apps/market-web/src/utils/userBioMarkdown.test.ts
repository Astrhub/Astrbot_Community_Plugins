// @vitest-environment jsdom
import { describe, expect, it } from "vite-plus/test";
import {
  bioMarkdownToPlainText,
  renderSafeUserBioMarkdown,
  truncatePlainText,
} from "./userBioMarkdown";

describe("renderSafeUserBioMarkdown", () => {
  it("renders allowed basic Markdown and safe external / mailto links", () => {
    const html = renderSafeUserBioMarkdown(
      [
        "维护 **AstrBot** *插件*、~~旧项~~ 与 `astrbot_plugin_demo`。",
        "",
        "- [个人主页](https://alice.dev/path?a=1)",
        "- [联系邮箱](mailto:alice@example.com)",
        "",
        "> 欢迎反馈与交流",
      ].join("\n"),
    );

    const container = document.createElement("div");
    container.innerHTML = html;

    expect(container.querySelector("strong")?.textContent).toBe("AstrBot");
    expect(container.querySelector("em")?.textContent).toBe("插件");
    expect(container.querySelector("del")?.textContent).toBe("旧项");
    expect(container.querySelector("code")?.textContent).toBe("astrbot_plugin_demo");
    expect(container.querySelectorAll("ul li")).toHaveLength(2);
    expect(container.querySelector("blockquote")?.textContent?.trim()).toBe("欢迎反馈与交流");

    const anchors = container.querySelectorAll("a");
    expect(anchors).toHaveLength(2);

    const externalLink = anchors[0];
    expect(externalLink.getAttribute("href")).toBe("https://alice.dev/path?a=1");
    expect(externalLink.getAttribute("target")).toBe("_blank");
    expect(externalLink.getAttribute("rel")).toBe("noopener noreferrer nofollow ugc");
    expect(externalLink.getAttribute("data-external-bio-link")).toBe("true");

    const mailtoLink = anchors[1];
    expect(mailtoLink.getAttribute("href")).toBe("mailto:alice@example.com");
    expect(mailtoLink.getAttribute("target")).toBeNull();
    expect(mailtoLink.getAttribute("data-external-bio-link")).toBeNull();
  });

  it("blocks images, headings, tables, fenced code blocks, raw HTML, and unsafe link schemes", () => {
    const html = renderSafeUserBioMarkdown(
      [
        "# 一级标题",
        "![违规图片](https://evil.example/avatar.png)",
        "[![嵌套图片链接](https://evil.example/badge.svg)](https://evil.example)",
        '<img src="https://evil.example/raw.png" onerror="alert(1)" />',
        '<script>alert("xss")</script>',
        "```js\nconsole.log('hi')\n```",
        "| 列A | 列B |\n| --- | --- |\n| 值1 | 值2 |",
        "[脚本链接](javascript:alert(1))",
        "[相对路径](/admin)",
        "[带凭证](https://user:pass@example.com)",
      ].join("\n\n"),
    );

    const container = document.createElement("div");
    container.innerHTML = html;

    expect(container.querySelector("img")).toBeNull();
    expect(container.querySelector("h1, h2, h3, h4, h5, h6")).toBeNull();
    expect(container.querySelector("pre")).toBeNull();
    expect(container.querySelector("table")).toBeNull();
    expect(container.querySelector("script")).toBeNull();
    expect(container.querySelector("a")).toBeNull();
    expect(container.textContent).toContain("一级标题");
    expect(container.textContent).toContain("console.log('hi')");
    expect(container.textContent).toContain("脚本链接");
    expect(container.textContent).not.toContain("evil.example");
    expect(container.textContent).not.toContain("xss");
  });

  it("returns empty string when content only has disallowed image or HTML tags", () => {
    expect(renderSafeUserBioMarkdown("![only](https://example.com/a.png)")).toBe("");
    expect(renderSafeUserBioMarkdown("<img src='https://example.com/a.png' />")).toBe("");
  });

  it("extracts space-separated plain text and truncates cleanly", () => {
    const plain = bioMarkdownToPlainText(
      "第一段 **加粗**\n\n- 列表项 [博客](https://alice.dev)\n- ![图](https://evil.example/x.png)",
    );
    expect(plain).toBe("第一段 加粗 列表项 博客");
    expect(truncatePlainText("1234567890", 6)).toBe("12345…");
  });
});
