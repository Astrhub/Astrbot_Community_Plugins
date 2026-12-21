export type {
  ArtifactDecision,
  ArtifactDetail,
  ArtifactFinding,
  ArtifactGroup,
  ArtifactPublicationStatus,
  ArtifactQueuePage,
  ArtifactReviewLabel,
  ArtifactReviewRun,
  ArtifactReviewRunStatus,
  ArtifactReviewRunType,
  ArtifactReviewStatus,
  ArtifactRiskLevel,
  ArtifactSourceType,
  AuthorRereviewMode,
  AuthorRereviewResult,
  ExternalReviewPhase,
  ExternalReviewRequestState,
  ExternalReviewStatus,
  PluginArtifact,
  RetryReviewPreview,
  ReviewContextResponse,
  ReviewDecisionSource,
  ReviewFindingStatus,
  ReviewPluginMetadata,
  ReviewSeverity,
} from "@/schemas/artifacts";
export type {
  ArtifactDiff,
  ArtifactDiffChangeType,
  ArtifactDiffContentResponse,
  ArtifactDiffHunk,
  ArtifactDiffLine,
  ArtifactDiffListResponse,
  ArtifactDiffNewline,
  ArtifactDiffStats,
  ArtifactFile,
  ArtifactFileContentResponse,
  ArtifactFileListResponse,
  ArtifactGraphStatus,
  ArtifactTextLine,
  ReviewComment,
  ReviewCommentEvent,
  ReviewCommentEventRole,
  ReviewCommentListResponse,
  ReviewCommentRole,
  ReviewCommentSide,
  ReviewHistoryEvent,
  ReviewHistoryEventType,
  ReviewHistoryResponse,
  StableRiskEvidence,
  StableRiskEvidenceKind,
  StableRiskResponse,
} from "@/schemas/reviewWorkspace";
export type {
  ReviewOperationsResponse,
  ReviewOcrMode,
  ReviewPluginCategory,
  ReviewPolicyDiff,
  ReviewPolicyDocument,
  ReviewPolicyRecord,
  ReviewPolicySeverity,
  ReviewPolicyStage,
  ReviewPolicyValidationIssue,
  ReviewPolicyValidationSummary,
  ReviewToolFailureAction,
  ReviewToolHealth,
  ReviewWorkerHealth,
} from "@/schemas/reviewPolicy";

import type { ArtifactReviewStatus } from "@/schemas/artifacts";
import type { ReviewCommentSide } from "@/schemas/reviewWorkspace";

/** 队列筛选参数，在审查状态之外还能选择全部或仅异常。 */
export type ArtifactQueueStatus = ArtifactReviewStatus | "all" | "exceptions";

/** 队列翻页游标。 */
export interface ArtifactGroupBoundary {
  after?: string;
  before?: string;
}

export type ReviewWorkspaceView = "summary" | "files" | "diff" | "comments" | "history" | "policy";

/** 工作台里定位一条评论的锚点。 */
export interface ReviewAnchor {
  fileId: string;
  filePath: string;
  side: ReviewCommentSide;
  lineStart: number;
  lineEnd: number;
  diffId?: string;
  hunkId?: string;
}

export interface ReviewCommentCreateInput {
  file_id: string;
  side: ReviewCommentSide;
  line_start: number;
  line_end: number;
  body: string;
  diff_id?: string;
  hunk_id?: string;
  source_thread_id?: string;
}
