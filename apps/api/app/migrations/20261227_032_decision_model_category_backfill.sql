-- Add decision-model evidence to external review run persistence.
-- Existing rows remain unchanged.

ALTER TABLE review_runs
    DROP CONSTRAINT IF EXISTS review_runs_type_check;

ALTER TABLE review_runs
    ADD CONSTRAINT review_runs_type_check
    CHECK (
        type IN (
            'precheck', 'static', 'diff', 'import_graph', 'runtime',
            'category', 'clamav', 'yara', 'dependency',
            'llm_package', 'llm_file', 'llm_summary', 'routing',
            'archive_verify', 'egress_observation', 'decision_model',
            'triage_small_llm', 'ocr_deep_review', 'pyright_typecheck'
        )
    );
