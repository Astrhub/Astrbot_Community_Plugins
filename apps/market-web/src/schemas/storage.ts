import { z } from "zod";

export const storageBackendSchema = z.enum(["local", "s3", "webdav", "imgbed"]);

export const storageProfileStatusSchema = z.enum(["active", "draining", "retired", "removed"]);

export const storagePurposeSchema = z.enum([
  "artifact-quarantine",
  "artifact-published",
  "avatar",
  "comment-image",
]);

export const localStorageModeSchema = z.enum(["filesystem", "sqlite", "postgresql"]);

export type StorageBackend = z.output<typeof storageBackendSchema>;
export type StorageProfileStatus = z.output<typeof storageProfileStatusSchema>;
export type StoragePurpose = z.output<typeof storagePurposeSchema>;
export type LocalStorageMode = z.output<typeof localStorageModeSchema>;

export const storageCapabilitiesSchema = z
  .object({
    conditional_create: z.boolean().optional(),
    range_read: z.boolean().optional(),
    public_read: z.boolean().optional(),
    image_variants: z.boolean().optional(),
    list_objects: z.boolean().optional(),
  })
  .loose();

export type StorageCapabilities = z.output<typeof storageCapabilitiesSchema>;

/** 存储 Profile 条目；config 按后端类型返回不同键，时间戳与状态文本只按字符串校验。 */
export const storageProfileItemSchema = z
  .object({
    id: z.string().min(1),
    name: z.string().min(1),
    backend: storageBackendSchema,
    status: storageProfileStatusSchema,
    config: z.record(z.string(), z.unknown()),
    has_secret: z.boolean(),
    legacy: z.boolean(),
    health_status: z.string(),
    health_message: z.string(),
    last_checked_at: z.string(),
    created_by: z.string(),
    updated_by: z.string(),
    created_at: z.string(),
    updated_at: z.string(),
    bound_purposes: z.array(storagePurposeSchema),
    active_object_count: z.number().int(),
    pending_object_count: z.number().int(),
    has_active_migrations: z.boolean(),
    capabilities: storageCapabilitiesSchema,
  })
  .loose();

export type StorageProfileItem = z.output<typeof storageProfileItemSchema>;

export const storageBindingItemSchema = z
  .object({
    purpose: storagePurposeSchema,
    profile_id: z.string(),
    generation: z.number().int(),
    updated_by: z.string(),
    updated_at: z.string(),
  })
  .loose();

export type StorageBindingItem = z.output<typeof storageBindingItemSchema>;

export const storageBindingDeleteResponseSchema = z
  .object({
    binding: storageBindingItemSchema.extend({
      purpose: z.literal("comment-image"),
      profile_id: z.literal(""),
    }),
    fallback_purpose: z.literal("avatar"),
  })
  .loose();

export const storageUnknownObjectSchema = z
  .object({
    namespace: z.string(),
    key: z.string(),
    size_bytes: z.number().int(),
  })
  .loose();

export type StorageUnknownObject = z.output<typeof storageUnknownObjectSchema>;

export const storageMigrationItemSchema = z
  .object({
    id: z.string().min(1),
    purpose: storagePurposeSchema,
    source_profile_id: z.string(),
    target_profile_id: z.string(),
    binding_generation: z.number().int(),
    status: z.enum([
      "queued",
      "running",
      "paused",
      "completed",
      "completed_with_errors",
      "failed",
      "cancelled",
    ]),
    total_count: z.number().int(),
    completed_count: z.number().int(),
    failed_count: z.number().int(),
    skipped_count: z.number().int(),
    unknown_objects: z.array(storageUnknownObjectSchema),
    last_error: z.string(),
    created_by: z.string(),
    created_at: z.string(),
    updated_at: z.string(),
    completed_at: z.string(),
  })
  .loose();

export type StorageMigrationItem = z.output<typeof storageMigrationItemSchema>;

export const storageMigrationEntrySchema = z
  .object({
    id: z.string(),
    migration_id: z.string(),
    object_id: z.string(),
    source_profile_id: z.string(),
    source_namespace: z.string(),
    source_key: z.string(),
    source_public_url: z.string(),
    target_profile_id: z.string(),
    target_namespace: z.string(),
    target_key: z.string(),
    target_public_url: z.string(),
    expected_sha256: z.string(),
    status: z.enum(["pending", "running", "completed", "failed", "skipped"]),
    attempts: z.number().int(),
    last_error: z.string(),
    created_at: z.string(),
    updated_at: z.string(),
  })
  .loose();

export type StorageMigrationEntry = z.output<typeof storageMigrationEntrySchema>;

export const storageMigrationDetailSchema = storageMigrationItemSchema
  .extend({
    items: z.array(storageMigrationEntrySchema),
  })
  .loose();

export type StorageMigrationDetail = z.output<typeof storageMigrationDetailSchema>;

export const storageProfileTestResultSchema = z
  .object({
    ok: z.boolean(),
    profile_id: z.string(),
    health_status: z.string(),
    health_message: z.string(),
    checked_at: z.string(),
    checks: z.record(z.string(), z.boolean()),
  })
  .loose();

export type StorageProfileTestResult = z.output<typeof storageProfileTestResultSchema>;

export const storageProfileCreatePayloadSchema = z.object({
  id: z.string().min(1).max(64),
  name: z.string().min(1).max(120),
  backend: storageBackendSchema,
  config: z.record(z.string(), z.unknown()),
  secret: z.record(z.string(), z.string()),
});

export type StorageProfileCreatePayload = z.output<typeof storageProfileCreatePayloadSchema>;

export const storageProfileUpdatePayloadSchema = z.object({
  name: z.string().min(1).max(120).optional(),
  config: z.record(z.string(), z.unknown()).optional(),
  secret: z.record(z.string(), z.string()).optional(),
});

export type StorageProfileUpdatePayload = z.output<typeof storageProfileUpdatePayloadSchema>;

export const storageBindingUpdatePayloadSchema = z.object({
  profile_id: z.string().min(1).max(64),
  run_immediately: z.boolean().optional(),
});

export type StorageBindingUpdatePayload = z.output<typeof storageBindingUpdatePayloadSchema>;

export const storageBindingUpdateResponseSchema = z
  .object({
    binding: storageBindingItemSchema,
    migration: storageMigrationItemSchema.nullable(),
  })
  .loose();

// 解析失败时返回 null，开发环境下把被拒绝的字段路径打到控制台。
function parseOrReject<T>(label: string, schema: z.ZodType<T>, raw: unknown): T | null {
  const parsed = schema.safeParse(raw);
  if (parsed.success) return parsed.data;
  if (import.meta.env.DEV) {
    console.warn(
      `[storage] ${label}响应格式异常`,
      parsed.error.issues.map((issue) => issue.path.join(".")),
    );
  }
  return null;
}

export function parseStorageProfileListResponse(
  raw: unknown,
): { items: StorageProfileItem[] } | null {
  return parseOrReject("存储配置列表", z.object({ items: z.array(storageProfileItemSchema) }), raw);
}

export function parseStorageBindingListResponse(
  raw: unknown,
): { items: StorageBindingItem[] } | null {
  return parseOrReject("用途绑定列表", z.object({ items: z.array(storageBindingItemSchema) }), raw);
}

export function parseStorageMigrationListResponse(
  raw: unknown,
): { items: StorageMigrationItem[] } | null {
  return parseOrReject(
    "迁移任务列表",
    z.object({ items: z.array(storageMigrationItemSchema) }),
    raw,
  );
}

export function parseStorageBindingUpdateResponse(
  raw: unknown,
): z.output<typeof storageBindingUpdateResponseSchema> | null {
  return parseOrReject("用途绑定回执", storageBindingUpdateResponseSchema, raw);
}

export function parseStorageMigrationDetail(raw: unknown): StorageMigrationDetail | null {
  return parseOrReject("迁移详情", storageMigrationDetailSchema, raw);
}

export function parseStorageProfileTestResult(raw: unknown): StorageProfileTestResult | null {
  return parseOrReject("连接测试回执", storageProfileTestResultSchema, raw);
}

export function parseStorageProfileCreatePayload(raw: unknown): StorageProfileCreatePayload | null {
  return parseOrReject("新建存储配置", storageProfileCreatePayloadSchema, raw);
}

export function parseStorageProfileUpdatePayload(raw: unknown): StorageProfileUpdatePayload | null {
  return parseOrReject("编辑存储配置", storageProfileUpdatePayloadSchema, raw);
}
