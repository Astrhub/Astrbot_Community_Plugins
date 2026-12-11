function validIdentityPart(value: unknown): value is string {
  return (
    typeof value === "string" &&
    value.length > 0 &&
    value === value.trim() &&
    !/[/\p{Cc}\p{Cs}]/u.test(value)
  );
}

function parseHttpUrl(value: string): URL | null {
  const authority = /^https?:\/\/([^/?#]+)/i.exec(value)?.[1];
  if (!authority || authority.includes("@") || /[\\\s\p{Cc}]/u.test(value)) return null;

  try {
    return new URL(value);
  } catch {
    return null;
  }
}

export function normalizeWebUiBase(value: string): string | null {
  const url = parseHttpUrl(value.trim());
  return url ? `${url.origin}${url.pathname.replace(/\/+$/, "")}` : null;
}

export function buildAstrBotInstallLinks(
  plugin: { author?: unknown; name?: unknown },
  registryUrl: string,
  webUiAddress = "",
) {
  if (!validIdentityPart(plugin.author) || !validIdentityPart(plugin.name)) return null;
  if (parseHttpUrl(registryUrl)?.protocol !== "https:" || registryUrl.includes("#")) return null;

  const marketPluginId = `${plugin.author}/${plugin.name}`;
  const query = new URLSearchParams({
    market_plugin_id: marketPluginId,
    registry_url: registryUrl,
  });
  const route = `extension/plugins?${query}`;
  const base = normalizeWebUiBase(webUiAddress);
  return {
    marketPluginId,
    webui: base ? `${base}/#/${route}` : null,
    desktop: `astrbot://${route}`,
    launcher: `astrbot-launcher://${route}`,
  };
}
