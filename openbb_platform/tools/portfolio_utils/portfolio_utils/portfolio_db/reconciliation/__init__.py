"""CSV/API reconciliation with effective-dated source precedence (FS-027, #1568).

Pure, deterministic and offline. See ``types`` for the two-layer model,
``precedence`` for the PRD 11.3 default table, ``thresholds`` for PRD 11.4,
``engine`` for the decision flow and ``repository`` for the persistence seam.
"""

from .adapters import (
    CSV_ACTION_KIND,
    csv_activity_evidence,
    csv_position_snapshots,
    snaptrade_activity_evidence,
    snaptrade_position_snapshot,
)
from .engine import reconcile_activities, reconcile_positions
from .precedence import (
    DEFAULT_PRECEDENCE_POLICY,
    Cutover,
    PolicyRow,
    PrecedenceError,
    PrecedenceRule,
    PrecedenceTable,
    build_precedence_table,
)
from .repository import (
    InMemoryReconciliationRepository,
    ReconciliationRepository,
    run_reconciliation,
)
from .thresholds import (
    account_value_threshold,
    account_value_within,
    cash_within_minor_unit,
    quantity_equal,
)
from .types import (
    CanonicalFact,
    Decision,
    Evidence,
    EvidenceConflictError,
    InstrumentRef,
    OwnerDecision,
    ReconciliationError,
    ReconciliationResult,
    SnapshotEvidence,
)

__all__ = [
    "CSV_ACTION_KIND",
    "DEFAULT_PRECEDENCE_POLICY",
    "CanonicalFact",
    "Cutover",
    "Decision",
    "Evidence",
    "EvidenceConflictError",
    "InMemoryReconciliationRepository",
    "InstrumentRef",
    "OwnerDecision",
    "PolicyRow",
    "PrecedenceError",
    "PrecedenceRule",
    "PrecedenceTable",
    "ReconciliationError",
    "ReconciliationRepository",
    "ReconciliationResult",
    "SnapshotEvidence",
    "account_value_threshold",
    "account_value_within",
    "build_precedence_table",
    "cash_within_minor_unit",
    "csv_activity_evidence",
    "csv_position_snapshots",
    "quantity_equal",
    "reconcile_activities",
    "reconcile_positions",
    "run_reconciliation",
    "snaptrade_activity_evidence",
    "snaptrade_position_snapshot",
]
