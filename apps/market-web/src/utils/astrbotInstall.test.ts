import { describe, expect, it } from "vite-plus/test";
import { buildAstrBotInstallLinks, normalizeWebUiBase } from "./astrbotInstall";

const plugin = { author: "饰乐 +&%#𠀀", name: "AstrBot_MiX+%2F?&" };
const registry = "https://market.example:8443/self/源.json?team=A%2BB&channel=x%26y";

describe("AstrBot market install links", () => {
  it("round-trips the exact metadata identity and custom registry once in all three clients", () => {
    const links = buildAstrBotInstallLinks(plugin, registry, "http://[::1]:6185/proxy/bot/")!;
    const webui = new URL(links.webui!);
    expect(webui.origin).toBe("http://[::1]:6185");
    expect(webui.pathname).toBe("/proxy/bot/");
    expect(webui.search).toBe("");
    const route = new URL(webui.hash.slice(1), webui.origin);
    expect(route.pathname).toBe("/extension/plugins");

    const desktop = new URL(links.desktop);
    const launcher = new URL(links.launcher);
    expect(desktop.protocol).toBe("astrbot:");
    expect(launcher.protocol).toBe("astrbot-launcher:");
    for (const native of [desktop, launcher]) {
      expect(native.host).toBe("extension");
      expect(native.pathname).toBe("/plugins");
      expect(native.hash).toBe("");
    }
    for (const url of [route, desktop, launcher]) {
      expect([...url.searchParams]).toEqual([
        ["market_plugin_id", "饰乐 +&%#𠀀/AstrBot_MiX+%2F?&"],
        ["registry_url", registry],
      ]);
    }
  });

  it.each([
    undefined,
    null,
    1,
    "",
    " leading",
    "trailing ",
    "two/parts",
    "a\nb",
    "a\u007fb",
    "a\u0085b",
    "\ud800",
  ])("does not repair an invalid metadata component: %j", (value) => {
    expect(buildAstrBotInstallLinks({ ...plugin, author: value }, registry)).toBeNull();
    expect(buildAstrBotInstallLinks({ ...plugin, name: value }, registry)).toBeNull();
  });

  it.each([
    "",
    "/plugins.json",
    "//other.example/plugins.json",
    "https:example.org",
    "https:///feed",
    "http://market.example/feed",
    "https://user@market.example/feed",
    "https://user:pass@market.example/feed",
    "https://market.example/feed#",
    "https://market.example/feed#latest",
    "https://market.example\\feed",
  ])("does not generate a default-source link for an invalid registry: %j", (url) => {
    expect(buildAstrBotInstallLinks(plugin, url, "https://bot.example")).toBeNull();
  });

  it("uses only the WebUI origin and path, even when a dashboard URL is pasted", () => {
    expect(
      normalizeWebUiBase(" https://bot.example:8080/sub%20path/ui/?token=secret#/settings "),
    ).toBe("https://bot.example:8080/sub%20path/ui");
    expect(buildAstrBotInstallLinks(plugin, registry, "http://localhost:6185")?.webui).toMatch(
      /^http:\/\/localhost:6185\/#\/extension\/plugins\?/,
    );
  });

  it.each([
    "",
    "localhost:6185",
    "//bot.example",
    "file:///bot",
    "javascript:void(0)",
    "https://user:pass@bot.example",
    "https://@bot.example",
    "https:///bot",
    "https://bot.example:99999",
    "https://bot.example\\other",
  ])("keeps both native targets available for an invalid WebUI address: %j", (address) => {
    const links = buildAstrBotInstallLinks(plugin, registry, address)!;
    expect(links.webui).toBeNull();
    expect(links.desktop).toMatch(/^astrbot:\/\//);
    expect(links.launcher).toMatch(/^astrbot-launcher:\/\//);
  });
});
