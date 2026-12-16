import { z } from "zod";
import { reportCategories, reportStatuses } from "@/utils/pluginReports";
import type { ReportCategory, ReportStatus } from "@/utils/pluginReports";
import { marketCountSchema } from "./plugin";

const reportIdSchema = z.string().trim().min(1);
const reportTimeSchema = z.iso.datetime({ offset: true });
const reportReceiptSchema = z
  .object({
    id: reportIdSchema,
    status: z.enum(Object.keys(reportStatuses) as ReportStatus[]),
    created_at: reportTimeSchema,
  })
  .loose();

export const pluginReportSubmissionSchema = reportReceiptSchema.extend({
  status: z.literal("pending"),
});

export const adminPluginReportSchema = reportReceiptSchema.extend({
  plugin_id: reportIdSchema,
  plugin_name: z.string(),
  category: z.enum(Object.keys(reportCategories) as ReportCategory[]),
  reason: z.string(),
  reporter_id: reportIdSchema,
  resolution_note: z.string().nullable(),
  resolved_at: reportTimeSchema.nullable(),
  resolved_by: reportIdSchema.nullable(),
});

export const pluginReportPageSchema = z
  .object({
    items: z.array(adminPluginReportSchema),
    total: marketCountSchema,
    limit: z.number().int().min(1).max(100),
    offset: marketCountSchema,
  })
  .loose();

export type ReportReceipt = z.output<typeof reportReceiptSchema>;
export type AdminPluginReport = z.output<typeof adminPluginReportSchema>;
export type PluginReportPage = z.output<typeof pluginReportPageSchema>;
