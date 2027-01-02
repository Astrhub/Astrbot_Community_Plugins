import { Inflate, unzipSync, zipSync, type Zippable } from "fflate";
import { isAlias, isMap, isNode, isScalar, isSeq, LineCounter, parseDocument } from "yaml";
import { parseGitRepository } from "./github";
import type {
  ZipPrecheckIssue,
  ZipPrecheckReport,
  ZipPrecheckStructure,
} from "@/schemas/artifacts";

export const ZIP_MAX_UPLOAD_BYTES = 32 * 1024 * 1024;
export const ZIP_MAX_UNPACKED_BYTES = 128 * 1024 * 1024;
export const ZIP_MAX_FILE_BYTES = 8 * 1024 * 1024;
export const ZIP_MAX_FILES = 2_000;
export const ZIP_MAX_PATH_DEPTH = 16;
export const ZIP_MAX_PLUGIN_TAGS = 20;

export const ZIP_PLUGIN_CATEGORIES = [
  "utility",
  "ai_context",
  "entertainment",
  "game",
  "media",
  "productivity",
  "integration",
  "platform_adapter",
  "provider_adapter",
  "other",
] as const;

const LEGACY_CATEGORIES: Record<string, string> = {
  ai_tools: "ai_context",
  integrations: "integration",
  utilities: "utility",
};
const NATIVE_SUFFIXES = new Set([
  ".a",
  ".app",
  ".bin",
  ".com",
  ".dll",
  ".dylib",
  ".exe",
  ".msi",
  ".o",
  ".pyd",
  ".so",
  ".wasm",
]);
const REDUNDANT_DIRECTORIES = new Set(["__MACOSX", "__pycache__", ".git"]);
const MAX_METADATA_BYTES = 1024 * 1024;
const METADATA_FILES = ["metadata.yaml", "metadata.yml"] as const;
const textDecoder = new TextDecoder("utf-8", { fatal: true });
const textEncoder = new TextEncoder();

export interface ZipPrecheckOptions {
  hostingMode?: "git" | "zip";
  expectedName?: string;
  expectedAuthor?: string;
  expectedRepo?: string;
  maxPluginTags?: number;
  maxUploadBytes?: number;
  maxUnpackedBytes?: number;
  maxFiles?: number;
  maxFileBytes?: number;
  maxCompressionRatio?: number;
  maxPathDepth?: number;
}

export interface ZipMetadataDraft {
  name: string;
  display_name?: string;
  desc: string;
  short_desc?: string;
  version: string;
  author: string;
  repo?: string;
  category?: string;
  tags?: string[];
  astrbot_version?: string;
  social_link?: string;
  [key: string]: unknown;
}

export interface ZipRewriteOptions extends ZipPrecheckOptions {
  metadataFile?: "metadata.yaml" | "metadata.yml";
}

export interface ZipRewriteResult {
  file: File;
  report: ZipPrecheckReport;
  idempotencyKeyReset: true;
}

function issue(
  code: string,
  severity: "error" | "warning",
  category: ZipPrecheckIssue["category"],
  message: string,
  path = "",
  field = "",
  hint = "",
): ZipPrecheckIssue {
  return { code, severity, category, message, path, field, hint };
}

function decode(bytes: Uint8Array): string {
  return textDecoder.decode(bytes).replace(/^\uFEFF/, "");
}

function hasControlCharacter(value: string): boolean {
  return Array.from(value).some((character) => {
    const code = character.charCodeAt(0);
    return code < 32 || code === 127;
  });
}
class ZipError extends Error {
  constructor(readonly problem: ZipPrecheckIssue) {
    super(problem.message);
  }
}

function fail(code: string, message: string, path = ""): never {
  throw new ZipError(
    issue(code, "error", code === "metadata_too_large" ? "metadata" : "archive", message, path),
  );
}

function invalidZip(): never {
  fail("invalid_zip", "ZIP 文件结构无效或使用了不支持的 ZIP64、分卷格式");
}

class PathIndex {
  private files = new Set<string>();
  private directories = new Set<string>();
  private explicit = new Set<string>();

  add(raw: string, directory: boolean, maxDepth: number): string {
    const parts = raw
      .normalize("NFC")
      .split("/")
      .filter((part) => part && part !== ".");
    if (
      !parts.length ||
      raw.startsWith("/") ||
      raw.includes("\0") ||
      raw.includes("\\") ||
      parts.some((part) => part === ".." || /^[a-z]:/i.test(part))
    ) {
      fail("path_traversal", "插件包包含非法路径", raw);
    }
    if (parts.length > maxDepth) fail("path_too_deep", "插件包目录层级超过限制", raw);
    const path = parts.join("/");
    let key = "";
    for (const part of parts) {
      if (key) {
        if (this.files.has(key)) fail("duplicate_path", "文件不能作为父目录", path);
        this.directories.add(key);
      }
      const folded = part.toLowerCase().toUpperCase().toLowerCase().replaceAll("ς", "σ");
      key = key ? key + "/" + folded : folded;
    }
    if (this.files.has(key) || (directory ? this.explicit : this.directories).has(key)) {
      fail("duplicate_path", "插件包包含重复、大小写或文件与目录冲突路径", path);
    }
    if (directory) {
      this.directories.add(key);
      this.explicit.add(key);
    } else this.files.add(key);
    return path;
  }
}

interface ZipEntry {
  raw: string;
  path: string;
  directory: boolean;
  method: number;
  size: number;
  compressed: number;
  crc: number;
  offset: number;
  start: number;
  recordEnd: number;
}

function checkBudget(
  path: string,
  size: number,
  compressed: number,
  total: number,
  options: ZipPrecheckOptions,
) {
  if (size > (options.maxFileBytes ?? ZIP_MAX_FILE_BYTES))
    fail("file_too_large", "插件包中的单个文件超过限制", path);
  if (total > (options.maxUnpackedBytes ?? ZIP_MAX_UNPACKED_BYTES))
    fail("archive_unpacked_too_large", "插件包解压后大小超过限制", path);
  if (/(?:^|\/)metadata\.ya?ml$/.test(path) && size > MAX_METADATA_BYTES)
    fail("metadata_too_large", "metadata.yaml 超过大小限制", path);
  if (size / Math.max(compressed, 1) > (options.maxCompressionRatio ?? 100))
    fail("zip_bomb_suspected", "插件包压缩比异常", path);
}

function readDirectory(bytes: Uint8Array, options: ZipPrecheckOptions): ZipEntry[] {
  const view = new DataView(bytes.buffer, bytes.byteOffset, bytes.length);
  const u16 = (pos: number) => view.getUint16(pos, true);
  const u32 = (pos: number) => view.getUint32(pos, true);
  function checkExtra(start: number, end: number) {
    for (let pos = start; pos < end;) {
      if (pos + 4 > end || u16(pos) === 1) invalidZip();
      pos += 4 + u16(pos + 2);
      if (pos > end) invalidZip();
    }
  }
  let end = bytes.length - 22;
  const min = Math.max(0, end - 65535);
  while (end >= min && u32(end) !== 0x06054b50) end--;
  if (
    end < min ||
    end + 22 + u16(end + 20) !== bytes.length ||
    u32(end + 4) !== 0 ||
    (end >= 20 && u32(end - 20) === 0x07064b50)
  )
    invalidZip();
  const count = u16(end + 10);
  const central = u32(end + 16);
  if (count === 0xffff || u16(end + 8) !== count || central + u32(end + 12) !== end) invalidZip();
  const maxFiles = options.maxFiles ?? ZIP_MAX_FILES;
  if (count > Math.max(maxFiles * 2, maxFiles + 256))
    fail("too_many_files", "插件包条目数量超过限制");

  const entries: ZipEntry[] = [];
  const paths = new PathIndex();
  let files = 0;
  let total = 0;
  let pos = central;
  for (let i = 0; i < count; i++) {
    if (pos + 46 > end || u32(pos) !== 0x02014b50 || u16(pos + 34)) invalidZip();
    const nameLength = u16(pos + 28);
    const next = pos + 46 + nameLength + u16(pos + 30) + u16(pos + 32);
    if (next > end) invalidZip();
    checkExtra(pos + 46 + nameLength, next - u16(pos + 32));
    const flags = u16(pos + 8);
    const method = u16(pos + 10);
    const crc = u32(pos + 16);
    const compressed = u32(pos + 20);
    const size = u32(pos + 24);
    const offset = u32(pos + 42);
    if ([compressed, size, offset].includes(0xffffffff)) invalidZip();
    const name = bytes.subarray(pos + 46, pos + 46 + nameLength);
    if (!(flags & 0x800) && name.some((b) => b >= 128)) invalidZip();
    const raw = textDecoder.decode(name);
    const directory = raw.endsWith("/");
    const path = paths.add(raw, directory, options.maxPathDepth ?? ZIP_MAX_PATH_DEPTH);
    if (!directory && ++files > maxFiles) fail("too_many_files", "插件包文件数量超过限制");
    if (method !== 0 && method !== 8)
      fail("unsupported_compression", "插件包使用了不支持的压缩算法", path);
    if (flags & 1) fail("encrypted_entry", "插件包不能包含加密文件", path);
    if ((u16(pos + 40) & 0xf000) === 0xa000)
      fail("symlink_not_allowed", "插件包不能包含符号链接", path);
    total += size;
    checkBudget(path, size, compressed, total, options);
    if (directory && (size !== 0 || crc !== 0)) invalidZip();
    if (offset + 30 > central || u32(offset) !== 0x04034b50) invalidZip();
    const localFlags = u16(offset + 6);
    const start = offset + 30 + u16(offset + 26) + u16(offset + 28);
    if (
      start + compressed > central ||
      u16(offset + 26) !== nameLength ||
      !name.every((b, j) => bytes[offset + 30 + j] === b) ||
      (localFlags !== flags && localFlags !== (flags | 8)) ||
      u16(offset + 8) !== method
    )
      invalidZip();
    checkExtra(offset + 30 + nameLength, start);
    // 流式 ZIP 在文件内容之后写入 CRC 和大小，描述符的签名可省略。
    let recordEnd = start + compressed;
    let checksumOffset = offset + 14;
    if (localFlags & 8) {
      checksumOffset = recordEnd + (u32(recordEnd) === 0x08074b50 ? 4 : 0);
      recordEnd = checksumOffset + 12;
      if (recordEnd > central) invalidZip();
    }
    if (
      (method === 0 && compressed !== size) ||
      u32(checksumOffset + 4) !== compressed ||
      u32(checksumOffset + 8) !== size
    )
      fail("zip_size_mismatch", "插件包文件大小校验失败", path);
    if (u32(checksumOffset) !== crc) fail("zip_read_failed", "插件包文件校验失败", path);
    entries.push({ raw, path, directory, method, size, compressed, crc, offset, start, recordEnd });
    pos = next;
  }
  if (pos !== end) invalidZip();
  if (!files) fail("empty_archive", "插件包为空");
  let previousEnd = 0;
  for (const entry of [...entries].sort((a, b) => a.offset - b.offset)) {
    if (entry.offset < previousEnd) invalidZip();
    previousEnd = entry.recordEnd;
  }
  return entries;
}

const crcTable = Uint32Array.from({ length: 256 }, (_, value) => {
  for (let i = 0; i < 8; i++) value = (value >>> 1) ^ (value & 1 ? 0xedb88320 : 0);
  return value;
});

function crc32(bytes: Uint8Array): number {
  let crc = 0xffffffff;
  for (const byte of bytes) crc = (crc >>> 8) ^ crcTable[(crc ^ byte) & 255];
  return (crc ^ 0xffffffff) >>> 0;
}

// fflate 的定长输出会截断超出声明的字节，因此按小块输入并在写入前核对实际长度。
function inflateEntry(bytes: Uint8Array, entry: ZipEntry): Uint8Array {
  const output = new Uint8Array(entry.size);
  let written = 0;
  const stream = new Inflate((chunk) => {
    if (written + chunk.length > output.length)
      fail("zip_size_mismatch", "实际解压大小超过声明", entry.path);
    output.set(chunk, written);
    written += chunk.length;
  });
  const end = entry.start + entry.compressed;
  if (!entry.compressed) fail("zip_read_failed", "压缩数据为空", entry.path);
  for (let pos = entry.start; pos < end; pos += 4096) {
    const next = Math.min(end, pos + 4096);
    stream.push(bytes.subarray(pos, next), next === end);
  }
  return output.subarray(0, written);
}

async function readArchive(file: File, options: ZipPrecheckOptions) {
  if (!file.name.toLowerCase().endsWith(".zip")) fail("invalid_zip", "请选择 ZIP 文件");
  const limit = options.maxUploadBytes ?? ZIP_MAX_UPLOAD_BYTES;
  if (file.size > limit) fail("archive_too_large", "插件包超过上传大小限制");
  const bytes = new Uint8Array(await file.arrayBuffer());
  if (bytes.length > limit) fail("archive_too_large", "插件包超过上传大小限制");
  let entries: ZipEntry[];
  try {
    entries = readDirectory(bytes, options);
  } catch (error) {
    if (error instanceof ZipError) throw error;
    invalidZip();
  }
  const files = new Map<string, Uint8Array>();
  const storedNames = new Set(entries.filter((e) => !e.directory && !e.method).map((e) => e.raw));
  let total = 0;
  try {
    const stored = unzipSync(bytes, {
      filter: (entry) => storedNames.has(entry.name) && entry.compression === 0,
    });
    for (const entry of entries) {
      if (entry.directory) continue;
      const content = entry.method === 0 ? stored[entry.raw] : inflateEntry(bytes, entry);
      if (!content || content.length !== entry.size)
        fail("zip_size_mismatch", "插件包文件大小校验失败", entry.path);
      total += content.length;
      checkBudget(entry.path, content.length, entry.compressed, total, options);
      if (crc32(content) !== entry.crc) fail("zip_read_failed", "插件包文件校验失败", entry.path);
      files.set(entry.path, content);
    }
  } catch (error) {
    if (error instanceof ZipError) throw error;
    fail("zip_read_failed", "插件包文件读取失败");
  }
  return { entries, files, total };
}

type Archive = Awaited<ReturnType<typeof readArchive>>;

function redundantEntry({ path, directory }: ZipEntry): string {
  const parts = path.split("/");
  const index = parts.findIndex(
    (part, i) => (directory || i < parts.length - 1) && REDUNDANT_DIRECTORIES.has(part),
  );
  if (index >= 0) return parts.slice(0, index + 1).join("/") + "/";
  return parts.at(-1) === ".DS_Store" ? path : "";
}

function detectWrapper(paths: string[]): string | null {
  const relevant = paths.filter(
    (path) => !path.startsWith("__MACOSX/") && path.split("/").at(-1) !== ".DS_Store",
  );
  const root = relevant[0]?.split("/")[0];
  if (!root || !relevant.every((path) => path.startsWith(root + "/"))) return null;
  return ["main.py", ...METADATA_FILES].some((name) => relevant.includes(root + "/" + name))
    ? root
    : null;
}

function firstError(issues: ZipPrecheckIssue[]): boolean {
  return issues.some((item) => item.severity === "error");
}

const PEP440 =
  /^v?(?:\d+!)?\d+(?:\.\d+)*(?:[-_.]?(?:alpha|a|beta|b|preview|pre|c|rc)[-_.]?\d*)?(?:-\d+|[-_.]?(?:post|rev|r)[-_.]?\d*)?(?:[-_.]?dev[-_.]?\d*)?(?:\+[a-z0-9]+(?:[-_.][a-z0-9]+)*)?$/i;
const VIEW_TARGETS = new Set([
  "chat_message",
  "chat_workbench",
  "chat_workbench_with_launcher",
  "plugin_page",
]);
const VIEW_FIELDS = new Set(["name", "target", "title", "description", "version", "actions"]);

function validHttps(value: unknown): value is string {
  if (
    typeof value !== "string" ||
    hasControlCharacter(value) ||
    /[\s\\]/.test(value) ||
    !/^https:\/\/[^/]/i.test(value)
  )
    return false;
  try {
    const url = new URL(value);
    return Boolean(url.hostname) && url.port !== "0";
  } catch {
    return false;
  }
}

function repositoryKey(value: unknown): string | null {
  const parsed = validHttps(value) && parseGitRepository(value);
  return parsed && parsed.host
    ? [parsed.host, parsed.owner, parsed.repo].join("/").toLowerCase()
    : null;
}

function isRecord(value: unknown): value is Record<string, unknown> {
  return value !== null && typeof value === "object" && !Array.isArray(value);
}

function viewWarnings(field: string, declarations: unknown): string[] {
  if (!Array.isArray(declarations)) return [field + " 必须是列表"];
  const warnings: string[] = [];
  const names = new Set<string>();
  const duplicates = new Set<string>();
  for (const [index, view] of declarations.entries()) {
    if (warnings.length >= 200) break;
    const label = field + "[" + index + "]";
    if (!isRecord(view)) {
      warnings.push(label + " 必须是对象");
      continue;
    }
    const unknown = Object.keys(view).filter((key) => !VIEW_FIELDS.has(key));
    if (unknown.length) warnings.push(label + " 包含未知字段：" + unknown.sort().join(", "));
    const {
      name,
      target = "plugin_page",
      title = "",
      description = "",
      version = 1,
      actions = [],
    } = view;
    if (typeof name !== "string" || !/^[a-zA-Z0-9_-]+$/.test(name))
      warnings.push(label + ".name 必须匹配 ^[a-zA-Z0-9_-]+$");
    else if (names.has(name)) duplicates.add(name);
    else names.add(name);
    if (typeof target !== "string" || !VIEW_TARGETS.has(target))
      warnings.push(label + ".target 只能是 " + [...VIEW_TARGETS].join(", "));
    if (typeof title !== "string" || Array.from(title).length > 200)
      warnings.push(label + ".title 必须是不超过 200 字符的字符串");
    if (typeof description !== "string" || Array.from(description).length > 500)
      warnings.push(label + ".description 必须是不超过 500 字符的字符串");
    if (typeof version !== "number" || !Number.isInteger(version) || version < 1)
      warnings.push(label + ".version 必须是大于等于 1 的整数");
    if (!Array.isArray(actions) || actions.some((action) => typeof action !== "string"))
      warnings.push(label + ".actions 必须是字符串列表");
    else if (target === "plugin_page" && actions.length)
      warnings.push(label + " 的 target 为 plugin_page 时不能声明 actions");
  }
  if (duplicates.size) warnings.push(field + " 的视图名重复：" + [...duplicates].sort().join(", "));
  return warnings.slice(0, 200);
}

function validateMetadata(
  metadata: Record<string, unknown>,
  issues: ZipPrecheckIssue[],
  path: string,
  options: ZipPrecheckOptions,
) {
  const error = (code: string, field: string, message: string) =>
    issues.push(issue(code, "error", "metadata", message, path, field));
  const required = (field: string): string => {
    const value = metadata[field];
    if (typeof value === "string" && value.trim()) return value.trim();
    error("metadata_required_field_missing", field, "metadata 缺少必填字段：" + field);
    return "";
  };
  const name = required("name");
  required("desc");
  const version = required("version");
  const author = required("author");
  if (name && !/^astrbot_plugin_[a-z0-9][a-z0-9_]{0,95}$/i.test(name))
    error("plugin_name_invalid", "name", "插件名必须匹配 astrbot_plugin_<name>");
  if (
    typeof metadata.author === "string" &&
    (metadata.author.includes("/") || hasControlCharacter(metadata.author))
  )
    error("plugin_author_invalid", "author", "metadata author 不能包含斜杠或控制字符");
  if (Array.from(author).length > 120)
    error("metadata_author_too_large", "author", "metadata author 长度不能超过 120 个字符");
  if (version && !/^[A-Za-z0-9._-]+$/.test(version))
    error("version_path_unsafe", "version", "metadata 版本号不能安全用于 CDN 路径");
  if (version && !PEP440.test(version))
    error("version_invalid", "version", "metadata version 不是合法版本号");
  for (const [field, actual, expected] of [
    ["name", name, options.expectedName],
    ["author", author, options.expectedAuthor],
  ] as const) {
    if (expected?.trim() && actual.toLowerCase() !== expected.trim().toLowerCase())
      error("plugin_identity_mismatch", field, "metadata " + field + " 与目标插件不一致");
  }
  if (options.hostingMode !== "zip") {
    if (required("repo")) {
      const repo = repositoryKey(metadata.repo);
      if (!repo) error("repo_invalid", "repo", "metadata repo 必须是受支持平台的 HTTPS 仓库地址");
      else if (options.expectedRepo && repo !== repositoryKey(options.expectedRepo))
        error("metadata_repo_mismatch", "repo", "metadata repo 与登记仓库不一致");
    }
  } else if (metadata.repo != null && metadata.repo !== "" && !validHttps(metadata.repo)) {
    issues.push(
      issue(
        "metadata_repo_invalid_hint",
        "warning",
        "metadata",
        "metadata repo 建议填写有效的 HTTPS 地址",
        path,
        "repo",
        "纯 ZIP 托管不绑定或同步 Git 仓库，可留空",
      ),
    );
  }
  for (const field of ["display_name", "short_desc", "astrbot_version"]) {
    if (metadata[field] !== undefined && typeof metadata[field] !== "string")
      error("metadata_field_type_invalid", field, "metadata " + field + " 必须是字符串");
  }
  const { tags, category, social_link } = metadata;
  const maxTags = options.maxPluginTags ?? ZIP_MAX_PLUGIN_TAGS;
  if (tags !== undefined) {
    if (
      !Array.isArray(tags) ||
      !tags.length ||
      tags.some((tag) => typeof tag !== "string" || !tag.trim())
    )
      error("metadata_tags_invalid", "tags", "metadata tags 必须是非空字符串组成的列表");
    else if (tags.length > maxTags)
      issues.push(
        issue(
          "metadata_tags_warning",
          "warning",
          "metadata",
          "插件标签超过建议上限 " + maxTags + " 个，不阻断发布",
          path,
          "tags",
        ),
      );
  }
  if (social_link !== undefined && !validHttps(social_link))
    error(
      "metadata_social_link_invalid",
      "social_link",
      "metadata social_link 必须是有效的 HTTPS 地址",
    );
  if (category !== undefined && !ZIP_PLUGIN_CATEGORIES.some((value) => value === category)) {
    let message = "metadata category 必须是官方分类 ID 字符串";
    if (typeof category === "string")
      message = Object.hasOwn(LEGACY_CATEGORIES, category)
        ? "历史分类 " + category + " 建议改为官方分类 " + LEGACY_CATEGORIES[category]
        : "分类 " + category + " 不是官方分类 ID";
    issues.push(
      issue("metadata_category_warning", "warning", "metadata", message, path, "category"),
    );
  }
  const field = Object.hasOwn(metadata, "views") ? "views" : "pages";
  if (Object.hasOwn(metadata, field)) {
    for (const message of viewWarnings(field, metadata[field]))
      issues.push(issue("metadata_view_warning", "warning", "metadata", message, path, field));
  }
}

function metadataDocument(raw: string, path = "metadata.yaml") {
  if (textEncoder.encode(raw).length > MAX_METADATA_BYTES)
    fail("metadata_too_large", "metadata.yaml 超过大小限制", path);
  const lines = new LineCounter();
  const invalid = (message: string, offset?: number, code = "metadata_invalid"): never => {
    if (offset !== undefined) {
      const { line, col } = lines.linePos(offset);
      message += "（第 " + line + " 行，第 " + col + " 列）";
    }
    throw new ZipError(issue(code, "error", "metadata", message, path));
  };
  // 在遍历节点时用每个映射自己的键集合检查重复，避免对长映射逐对比较。
  const doc = parseDocument(raw, {
    version: "1.1",
    uniqueKeys: false,
    intAsBigInt: true,
    lineCounter: lines,
    prettyErrors: false,
  });
  const problem = doc.errors[0] ?? doc.warnings[0];
  if (problem) invalid("无法安全解析 metadata.yaml：" + problem.message, problem.pos[0]);
  function normalize(node: unknown, depth: number): unknown {
    if (depth > 32) invalid("metadata 嵌套深度不能超过 32 层");
    if (isAlias(node))
      invalid("metadata.yaml 不能使用 YAML alias", node.range?.[0], "metadata_alias_not_allowed");
    if (node === null) return null;
    if (
      !isNode(node) ||
      (node.tag &&
        !/^tag:yaml\.org,2002:(?:str|int|float|null|bool|timestamp|seq|map)$/.test(node.tag))
    )
      return invalid("metadata.yaml 包含不支持的扩展类型");
    if (isSeq(node)) return node.items.map((item) => normalize(item, depth + 1));
    if (isMap(node)) {
      const result: Record<string, unknown> = Object.create(null);
      for (const pair of node.items) {
        const value = normalize(pair.value, depth + 1);
        const key = normalize(pair.key, depth + 1);
        if (!isScalar(pair.key)) return invalid("metadata.yaml 键名必须是标量");
        const field = String(key);
        if (Object.hasOwn(result, field))
          invalid("metadata.yaml 包含重复字段 " + field, pair.key.range?.[0]);
        result[field] = value;
      }
      return result;
    }
    if (!isScalar(node)) return invalid("metadata.yaml 包含不支持的节点");
    const value = node.value;
    if (value instanceof Date) return value.toISOString();
    if (value === null || typeof value === "string" || typeof value === "boolean") return value;
    if (typeof value === "bigint" || typeof value === "number") {
      if (Number.isFinite(Number(value))) return Number(value);
    }
    return invalid("metadata.yaml 包含非有限数字或不可 JSON 化的值", node.range?.[0]);
  }
  const metadata = normalize(doc.contents, 0);
  if (!isRecord(metadata)) return invalid("metadata.yaml 顶层必须是对象");
  if (!("desc" in metadata) && "description" in metadata) metadata.desc = metadata.description;
  return { doc, metadata };
}

const REQUIRED_FIELDS = ["name", "desc", "version", "author"];
const OPTIONAL_FIELDS = [
  "display_name",
  "short_desc",
  "repo",
  "category",
  "astrbot_version",
  "social_link",
];

export function zipMetadataDraft(metadata: Record<string, unknown>): ZipMetadataDraft {
  const draft: ZipMetadataDraft = { name: "", desc: "", version: "", author: "" };
  for (const field of [...REQUIRED_FIELDS, ...OPTIONAL_FIELDS]) {
    if (typeof metadata[field] === "string") draft[field] = metadata[field];
  }
  if (Array.isArray(metadata.tags) && metadata.tags.every((tag) => typeof tag === "string"))
    draft.tags = [...metadata.tags];
  return draft;
}

export function parseZipMetadataDraft(raw: string): ZipMetadataDraft {
  return zipMetadataDraft(metadataDocument(raw).metadata);
}

export function updateZipMetadata(raw: string, draft: ZipMetadataDraft): string {
  const { doc, metadata } = metadataDocument(raw || "{}");
  const original = zipMetadataDraft(metadata);
  let changed = false;
  for (const field of [...REQUIRED_FIELDS, ...OPTIONAL_FIELDS, "tags"]) {
    if (!Object.hasOwn(draft, field)) continue;
    const value = draft[field];
    if (JSON.stringify(value) === JSON.stringify(original[field])) continue;
    changed = true;
    if (
      !REQUIRED_FIELDS.includes(field) &&
      (value == null || value === "" || (Array.isArray(value) && !value.length))
    )
      doc.delete(field);
    else doc.set(field, Array.isArray(value) ? doc.createNode(value) : value);
  }
  return changed ? doc.toString({ lineWidth: 0, flowCollectionPadding: false }) : raw;
}

function parseMetadata(
  raw: string,
  issues: ZipPrecheckIssue[],
  path: string,
  options: ZipPrecheckOptions,
): Record<string, unknown> | null {
  try {
    const { metadata } = metadataDocument(raw, path);
    validateMetadata(metadata, issues, path, options);
    return metadata;
  } catch (error) {
    issues.push(
      error instanceof ZipError
        ? error.problem
        : issue("metadata_invalid", "error", "metadata", "无法安全解析 metadata.yaml", path),
    );
    return null;
  }
}

function inspectEntries(archive: Archive, options: ZipPrecheckOptions): ZipPrecheckReport {
  const { files, entries, total } = archive;
  const issues: ZipPrecheckIssue[] = [];
  const paths = [...files.keys()];
  const pointer = textEncoder.encode("version https://git-lfs.github.com/spec/v1");
  for (const { path, directory } of entries) {
    if (path.split("/").at(-1) === ".gitmodules")
      issues.push(
        issue("submodule_not_supported", "error", "archive", "插件包不支持 Git submodule", path),
      );
    if (directory) continue;
    if (NATIVE_SUFFIXES.has(path.slice(path.lastIndexOf(".")).toLowerCase()))
      issues.push(
        issue(
          "native_binary_not_supported",
          "error",
          "archive",
          "插件包不接受原生可执行制品",
          path,
        ),
      );
    const content = files.get(path)!;
    if (pointer.every((byte, i) => byte === content[i]))
      issues.push(
        issue("git_lfs_not_supported", "error", "archive", "插件包不支持 Git LFS 指针", path),
      );
  }
  const names = new Set(paths);
  const metadataPaths = METADATA_FILES.filter((name) => names.has(name));
  const metadataFile = metadataPaths.length === 1 ? metadataPaths[0] : null;
  if (!metadataPaths.length)
    issues.push(
      issue("metadata_missing", "error", "structure", "插件包根目录缺少 metadata.yaml/yml"),
    );
  if (metadataPaths.length > 1)
    issues.push(
      issue(
        "metadata_ambiguous",
        "error",
        "structure",
        "插件包同时包含 metadata.yaml 和 metadata.yml",
      ),
    );
  const main = files.get("main.py");
  if (!names.has("main.py"))
    issues.push(
      issue("entrypoint_missing", "error", "structure", "插件包根目录缺少 main.py", "main.py"),
    );
  else if (!main?.length)
    issues.push(
      issue("entrypoint_empty", "error", "structure", "插件包根目录的 main.py 不能为空", "main.py"),
    );
  const wrapper = !names.has("main.py") || !metadataFile ? detectWrapper(paths) : null;
  if (wrapper)
    issues.push(
      issue(
        "archive_wrapper_dir_detected",
        "error",
        "structure",
        `检测到插件内容多套了一层目录 ${wrapper}`,
        wrapper,
        "",
        `请进入 ${wrapper} 目录内部重新打包后上传`,
      ),
    );
  const redundant = [...new Set(entries.map(redundantEntry).filter(Boolean))].slice(0, 20);
  if (redundant.length)
    issues.push(
      issue(
        "redundant_archive_entry",
        "warning",
        "structure",
        "插件包包含冗余文件或目录",
        redundant[0],
        "",
        "请清理系统文件、Python 缓存和 Git 目录后重新打包",
      ),
    );
  let metadata: Record<string, unknown> | null = null;
  let metadataRawText: string | null = null;
  if (metadataFile) {
    const bytes = files.get(metadataFile)!;
    try {
      metadataRawText = decode(bytes);
      metadata = parseMetadata(metadataRawText, issues, metadataFile, options);
    } catch {
      issues.push(
        issue(
          "metadata_invalid",
          "error",
          "metadata",
          "metadata.yaml 必须使用 UTF-8 编码",
          metadataFile,
        ),
      );
    }
  }
  const structure: ZipPrecheckStructure = {
    has_root_main_py: names.has("main.py"),
    metadata_file: metadataFile,
    detected_wrapper_dir: wrapper,
    file_count: files.size,
    unpacked_bytes: total,
    redundant_entries: redundant,
  };
  return {
    valid: !firstError(issues),
    issues,
    structure,
    metadata,
    metadata_raw_text: metadataRawText,
  };
}

export async function precheckZipPackage(
  file: File,
  options: ZipPrecheckOptions = {},
): Promise<ZipPrecheckReport> {
  try {
    return inspectEntries(await readArchive(file, options), options);
  } catch (error) {
    return {
      valid: false,
      issues: [
        error instanceof ZipError
          ? error.problem
          : issue("invalid_zip", "error", "archive", "插件包不是可读取的 ZIP 文件"),
      ],
      structure: {
        has_root_main_py: false,
        metadata_file: null,
        detected_wrapper_dir: null,
        file_count: 0,
        unpacked_bytes: 0,
        redundant_entries: [],
      },
      metadata: null,
      metadata_raw_text: null,
    };
  }
}

async function repack(
  file: File,
  options: ZipRewriteOptions,
  metadata?: string | ZipMetadataDraft,
): Promise<ZipRewriteResult> {
  const archive = await readArchive(file, options);
  const before = inspectEntries(archive, options);
  const unsafe = before.issues.find(
    (item) => item.category === "archive" && item.severity === "error",
  );
  if (unsafe) throw new ZipError(unsafe);
  const wrapper = before.structure.detected_wrapper_dir;
  const flatten = metadata === undefined;
  if (flatten && !wrapper) throw new Error("没有可平铺的单层外包目录");
  if (!flatten && wrapper) throw new Error("请先平铺根目录");
  const paths = new PathIndex();
  const depth = options.maxPathDepth ?? ZIP_MAX_PATH_DEPTH;
  const contents: Zippable = Object.create(null);
  for (const entry of archive.entries) {
    if (flatten && entry.directory && entry.path === wrapper) continue;
    const target =
      flatten && wrapper && entry.path.startsWith(wrapper + "/")
        ? entry.path.slice(wrapper.length + 1)
        : entry.path;
    const path = paths.add(target, entry.directory, depth);
    if (entry.directory) contents[path + "/"] = [new Uint8Array(), { level: 0 }];
    else contents[path] = [archive.files.get(entry.path)!, { level: entry.method === 0 ? 0 : 6 }];
  }
  if (!flatten) {
    const existing = before.structure.metadata_file;
    if (
      before.issues.some((item) => item.code === "metadata_ambiguous") ||
      (existing && options.metadataFile && options.metadataFile !== existing)
    )
      throw new Error("请只保留一份根目录元数据文件");
    const name = existing ?? options.metadataFile ?? "metadata.yaml";
    if (!existing) paths.add(name, false, depth);
    const raw =
      typeof metadata === "string"
        ? metadata
        : updateZipMetadata(before.metadata_raw_text ?? "", metadata);
    const bytes = textEncoder.encode(raw);
    checkBudget(
      name,
      bytes.length,
      bytes.length,
      archive.total - (archive.files.get(name)?.length ?? 0) + bytes.length,
      options,
    );
    contents[name] = [bytes, { level: 0 }];
  }
  const output = zipSync(contents);
  const nextFile = new File([output], file.name, { type: "application/zip" });
  const report = await precheckZipPackage(nextFile, options);
  const problem = report.issues.find(
    (item) => item.category === "archive" || item.code === "metadata_too_large",
  );
  if (problem) throw new ZipError(problem);
  return { file: nextFile, report, idempotencyKeyReset: true };
}

export function flattenZipWrapper(
  file: File,
  options: ZipPrecheckOptions = {},
): Promise<ZipRewriteResult> {
  return repack(file, options);
}

export function rewriteZipMetadata(
  file: File,
  rawMetadata: string | ZipMetadataDraft,
  options: ZipRewriteOptions = {},
): Promise<ZipRewriteResult> {
  return repack(file, options, rawMetadata);
}

export function downloadZipFile(file: File): void {
  const url = URL.createObjectURL(file);
  try {
    const anchor = document.createElement("a");
    anchor.href = url;
    const name = file.name
      .replace(/[/\\\p{Cc}]/gu, "")
      .trim()
      .replace(/\.zip$/i, "");
    anchor.download = (name || "plugin") + ".zip";
    anchor.click();
  } finally {
    setTimeout(() => URL.revokeObjectURL(url), 1000);
  }
}
