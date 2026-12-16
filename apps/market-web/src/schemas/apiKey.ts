import { z } from "zod";
import { marketIdSchema } from "./plugin";

const apiKeyMetadataSchema = z
  .object({
    id: marketIdSchema,
    name: z.string(),
    scopes: z.array(z.string()),
    created_at: z.string(),
    last_used_at: z.string().nullable().optional(),
  })
  .loose();

const listedApiKeySchema = apiKeyMetadataSchema.transform(({ key: _key, ...metadata }) => metadata);

export const apiKeysResponseSchema = z.object({ items: z.array(listedApiKeySchema) }).loose();

export const createdApiKeySchema = apiKeyMetadataSchema.extend({ key: z.string().regex(/\S/) });

export const apiKeyDeleteSchema = z
  .object({
    deleted: z.union([z.literal(0), z.literal(1)]),
    id: marketIdSchema.optional(),
    api_key_id: marketIdSchema.optional(),
  })
  .loose();

export type ApiKey = z.output<typeof listedApiKeySchema>;
export type CreatedApiKey = z.output<typeof createdApiKeySchema>;
