"""控制日志允许的查房目录计数；绑定和文书号只留在受保护的处理端。"""

FALLBACK_REASONS = frozenset(
    {
        "clinical_missing",
        "cross_type_only",
        "multiple_senior_candidates",
        "cross_type_collision",
        "clinical_lifecycle_review",
        "native_time_unconfirmed",
        "cache_receipt_unconfirmed",
        "cache_revision_not_current",
        "cache_revision_mismatch",
        "cache_standard_row_mismatch",
        "cache_operation_missing",
        "cache_contract_not_ready",
        "binding_unconfirmed",
        "standard_missing",
    }
)
DOCUMENT_COUNTS = (
    "count",
    "eligible",
    "inserted",
    "updated",
    "invalidated",
    "unchanged",
    "fallback",
)
SENIOR_COUNTS = frozenset(
    {"senior_" + name for name in DOCUMENT_COUNTS}
    | {"senior_fallback_" + name for name in FALLBACK_REASONS}
    | {
        "senior_binding_missing",
        "senior_binding_conflicts",
        "senior_pending_retry",
        "senior_technical_failures",
    }
)
CONSULT_COUNTS = frozenset(
    "consult_" + name
    for name in (
        "inserted",
        "would_insert",
        "unchanged",
        "deleted",
        "template_review",
        "status_review",
        "time_review",
        "binding_review",
        "visit_index_unavailable",
        "institution_mismatch",
        "duplicate_source",
        "identity_conflict",
        "target_conflict",
        "version_or_identity_conflict",
        "delete_review",
    )
)
