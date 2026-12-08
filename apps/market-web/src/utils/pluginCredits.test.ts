import { describe, expect, it } from "vite-plus/test";
import {
  PROJECT_LINK_LABELS,
  httpsCreditUrl,
  pluginPublisherHandle,
  pluginPublisherPath,
  resolvePluginCredits,
  sameHttpsUrl,
} from "./pluginCredits";

describe("pluginPublisherHandle", () => {
  it("prefers owner_username and falls back to owner_github_login", () => {
    expect(
      pluginPublisherHandle({
        owner_username: "AlicePublic",
        owner_github_login: "AliceGH",
      }),
    ).toBe("AlicePublic");
    expect(pluginPublisherHandle({ owner_github_login: "AliceGH" })).toBe("AliceGH");
    expect(pluginPublisherPath("AlicePublic")).toBe("/author/AlicePublic");
    expect(pluginPublisherPath("")).toBe("");
  });
});

describe("httpsCreditUrl", () => {
  it("keeps https URLs and drops everything else", () => {
    expect(httpsCreditUrl(" https://bob.example.com ")).toBe("https://bob.example.com");
    expect(httpsCreditUrl("http://insecure.example.com")).toBe("");
    expect(httpsCreditUrl("javascript:alert(1)")).toBe("");
    expect(httpsCreditUrl("")).toBe("");
  });
});

describe("resolvePluginCredits", () => {
  it("splits publisher, repo owner, and unique https credit links", () => {
    const credits = resolvePluginCredits({
      author: "Alice Name",
      owner_username: "AlicePublic",
      owner_github_login: "AliceGH",
      repo: "https://github.com/AliceGH/astrbot_plugin_weather",
      social_link: "https://alice.example.com",
      contributors: [
        { name: "AliceGH" },
        { name: " alicegh " },
        {
          name: "Bob",
          contact: { email: " bob@example.com ", homepage: "https://bob.example.com" },
        },
        { name: "AlicePublic", contact: { homepage: "http://insecure.example.com" } },
        { name: "  " },
        "skip-me",
      ],
      links: {
        homepage: "https://plugin.example.com",
        issues: "http://issues.example.com",
        documentation: "https://docs.example.com",
        community: "https://community.example.com",
        unknown: "https://unknown.example.com",
        funding: {
          github: "https://github.com/sponsors/alice",
          afdian: "http://afdian.example.com",
          open_collective: "https://opencollective.com/demo",
          custom: ["https://custom.example.com/one", "http://custom.example.com/insecure"],
        },
      },
    });

    expect(credits.publisherHandle).toBe("AlicePublic");
    expect(credits.publisherPath).toBe("/author/AlicePublic");
    expect(credits.authorName).toBe("AliceGH");
    expect(credits.authorGitUrl).toBe("https://github.com/AliceGH");
    expect(credits.authorHomepageUrl).toBe("https://alice.example.com");
    expect(credits.contributors).toEqual([
      { name: "Bob", email: "bob@example.com", homepage: "https://bob.example.com" },
      { name: "AlicePublic", email: "", homepage: "" },
    ]);
    expect(PROJECT_LINK_LABELS.issues).toBe("反馈");
    expect(credits.projectLinks.map((link) => link.key)).toEqual([
      "homepage",
      "documentation",
      "community",
    ]);
    expect(
      resolvePluginCredits({
        links: {
          homepage: "https://plugin.example.com",
          issues: "https://issues.example.com",
          documentation: "https://docs.example.com",
          community: "https://community.example.com",
        },
      }).projectLinks,
    ).toEqual([
      { key: "homepage", label: "项目主页", url: "https://plugin.example.com" },
      { key: "documentation", label: "文档", url: "https://docs.example.com" },
      { key: "issues", label: "反馈", url: "https://issues.example.com" },
      { key: "community", label: "社区", url: "https://community.example.com" },
    ]);
    expect(credits.fundingLinks).toEqual([
      { key: "github", label: "GitHub Sponsors", url: "https://github.com/sponsors/alice" },
      {
        key: "open_collective",
        label: "Open Collective",
        url: "https://opencollective.com/demo",
      },
      { key: "custom-0", label: "custom.example.com", url: "https://custom.example.com/one" },
    ]);
  });

  it("keeps GitLab nested-group owners and omits duplicate author homepages", () => {
    const credits = resolvePluginCredits({
      author: "Yaml Author",
      repo: "https://gitlab.com/org/team/sub/astrbot_plugin_b.git",
      social_link: "https://gitlab.com/org/team/sub/",
      links: { homepage: "https://plugin.example.com" },
    });
    expect(credits.authorName).toBe("org/team/sub");
    expect(credits.authorGitUrl).toBe("https://gitlab.com/org/team/sub");
    expect(credits.authorHomepageUrl).toBe("");
    expect(
      resolvePluginCredits({
        repo: "https://github.com/AliceGH/astrbot_plugin_weather",
        social_link: "https://plugin.example.com",
        links: { homepage: "https://plugin.example.com/" },
      }).authorHomepageUrl,
    ).toBe("");
    expect(sameHttpsUrl("https://plugin.example.com/", "https://plugin.example.com")).toBe(true);
    expect(sameHttpsUrl("https://Ex.COM/Docs", "https://ex.com/Docs")).toBe(true);
    expect(sameHttpsUrl("https://ex.com/Docs", "https://ex.com/docs")).toBe(false);
  });

  it("falls back to yaml author without a fake link when the repo cannot be parsed", () => {
    const credits = resolvePluginCredits({
      author: "Alice Name",
      owner_username: "AlicePublic",
      repo: "https://example.com/not-supported/repo",
      contributors: [{ name: "Alice Name" }, { name: "Bob" }, { name: "AlicePublic" }],
    });
    expect(credits.authorName).toBe("Alice Name");
    expect(credits.authorGitUrl).toBe("");
    expect(credits.contributors.map((item) => item.name)).toEqual(["Bob", "AlicePublic"]);
  });

  it("hides contributors when every remaining name matches the displayed author", () => {
    expect(
      resolvePluginCredits({
        repo: "https://github.com/AliceGH/astrbot_plugin_weather",
        contributors: [{ name: "AliceGH" }, { name: " alicegh " }],
      }).contributors,
    ).toEqual([]);
  });

  it("keeps the first contributor when the same name is listed twice", () => {
    expect(
      resolvePluginCredits({
        repo: "https://github.com/AliceGH/astrbot_plugin_weather",
        contributors: [
          { name: "Bob", contact: { homepage: "https://bob.example.com" } },
          { name: " bob ", contact: { homepage: "https://other.example.com" } },
        ],
      }).contributors,
    ).toEqual([{ name: "Bob", email: "", homepage: "https://bob.example.com" }]);
  });
});
