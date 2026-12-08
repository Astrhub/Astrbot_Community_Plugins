// @vitest-environment jsdom
import { describe, expect, it } from "vite-plus/test";
import { formatBytes, formatShortDate, renderSafePluginMarkdown } from "./markdown";

describe("markdown utility", () => {
  it("demotes H1 headings to H2 and strips XSS payloads", () => {
    const html = renderSafePluginMarkdown(
      "# Release 1.2.0\n\n<script>alert('xss')</script>\n\n[Bad](javascript:alert(1))",
    );
    expect(html).not.toContain("<h1");
    expect(html).toContain("<h2>Release 1.2.0</h2>");
    expect(html).not.toContain("<script");
    expect(html).not.toContain("javascript:");
  });

  it("resolves relative repo links and marks external links with noopener noreferrer", () => {
    const html = renderSafePluginMarkdown(
      "[Guide](docs/guide.md) [Site](https://example.com) ![img](assets/pic.png)",
      { repoUrl: "https://github.com/alice/astrbot_plugin_demo", filePath: "CHANGELOG.md" },
    );
    const container = document.createElement("div");
    container.innerHTML = html;

    const links = container.querySelectorAll("a");
    expect(links).toHaveLength(2);
    expect(links[0].getAttribute("href")).toBe(
      "https://github.com/alice/astrbot_plugin_demo/blob/HEAD/docs/guide.md",
    );
    expect(links[0].getAttribute("target")).toBe("_blank");
    expect(links[0].getAttribute("rel")).toBe("noopener noreferrer");
    expect(links[1].getAttribute("href")).toBe("https://example.com");

    const img = container.querySelector("img");
    expect(img).not.toBeNull();
    expect(img?.getAttribute("loading")).toBe("lazy");
    expect(img?.getAttribute("referrerpolicy")).toBe("no-referrer");
  });

  it("wraps fenced code blocks with copy buttons and formats bytes/dates", () => {
    const html = renderSafePluginMarkdown("```bash\necho hello\n```");
    expect(html).toContain("markdown-code-block");
    expect(html).toContain('data-copy-code="true"');
    expect(formatBytes(0)).toBe("");
    expect(formatBytes(512)).toBe("512 B");
    expect(formatBytes(2048)).toBe("2.0 KB");
    expect(formatBytes(2 * 1024 * 1024)).toBe("2.00 MB");
    expect(formatShortDate("2026-12-05T10:00:00Z")).toBe("2026-12-05");
  });
});
