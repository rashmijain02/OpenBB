"""Additive migration: decision, publication and valuation tables (FS-012b, #1553).

Creates data-model 3.9 (``valuation_runs``, ``valuation_components``,
``fx_references``), 3.10 (``source_precedence``, ``approval_policies``,
``reconciliation_decisions``) and 3.11 (``ingest_receipts``,
``canonical_generations``, ``source_lineage``, ``privacy_classifications``,
``legacy_import_runs``). DRY RUN by default; only ``CREATE TABLE IF NOT EXISTS``
and ``ALTER TABLE ... ADD CONSTRAINT``. The legacy-source importer and the read-only
compat views are a separate FS-012b step and are not part of this module.

Ordering: runs AFTER ``portfolio_facts`` (``Migration.requires``; ``--apply`` aborts
with exit code 2 before any DDL when that version row is missing). It also adds the
foreign keys FS-012a deferred: ``generation_id`` of ``realized_lots``,
``activity_revisions`` and ``order_observations`` to ``canonical_generations``, and
``decision_id`` of ``activity_source_links``, ``transfer_links`` and (core's)
``account_source_links`` to ``reconciliation_decisions``. Each is ``ALTER TABLE ... ADD CONSTRAINT`` with a
``Table.guard`` (``information_schema`` check), so a re-run after a partial failure
is safe; the triggers are guarded the same way. All FKs are owner-scoped
``(owner_id, <parent>_id) -> (owner_id, id)``.
``activities.effective_revision_id`` stays FK-less (circular with revisions).

Triggers: ``reconciliation_decisions`` refuses a non-deferred ``auto_policy`` row
unless it names an approval policy of the same owner in the right mode
(``auto_source_cancellation`` for a source cancellation, else
``auto_within_tolerance``; #1606); lineage and
legacy-import evidence refuse UPDATE. A trigger cannot tell which account inserts
(``CURRENT_USER()`` in a trigger is its definer), so "only ``pdp_reconciler`` writes
``auto_policy`` rows" stays a grant-level rule (deferred, see privileges.md).

Owner commands (PDP_PORTFOLIO_DB_* set for the migrator; core and facts first)::

    python -m portfolio_utils.portfolio_db.migrate_publication              # dry run
    python -m portfolio_utils.portfolio_db.migrate_publication --emit-grants=roles
    python -m portfolio_utils.portfolio_db.migrate_publication --apply
    python -m portfolio_utils.portfolio_db.migrate_publication --emit-grants=tables

Design rules: owner_id on every table; nullable ``UNIQUE`` columns (``instrument_id``,
``account_id``) are folded into a generated ``*_scope`` column, because MySQL treats
NULLs as distinct in unique keys; "exactly one effective generation" uses
``effective_marker`` (1 or NULL); a missing price leaves a valuation component
unvalued with a reason (state ``absent``), never a hidden quote fallback.
"""

# CLI: prints are its output (DDL and names only, never credentials).
# ruff: noqa: T201

from __future__ import annotations

import sys

from ._migrate import Migration, Table, fk_guard, run_migration, signal, trigger
from .migrate_core import CCY, ID, SKEY, SOURCE_KINDS, TS
from .migrate_facts import (
    HASH,
    MIGRATION_NAME as FACTS_NAME,
    MIGRATION_VERSION as FACTS_VERSION,
    MONEY,
    RATE,
    ROWID,
    UUID_PK,
    _decs,
    _fk,
    _table,
    immutable_trigger,
)

MIGRATION_NAME = "portfolio_publication"
MIGRATION_VERSION = "1"
DB = "openbb_portfolio"

_GENERATED_ID = "CHAR(36) CHARACTER SET ascii COLLATE ascii_bin"


def _scope(col: str) -> str:
    """Return a generated non-null twin of a nullable id column (for UNIQUE keys)."""
    return (
        f"{col.removesuffix('_id')}_scope {_GENERATED_ID} "
        f"GENERATED ALWAYS AS (COALESCE({col}, '')) STORED NOT NULL"
    )


def _build_tables() -> tuple[Table, ...]:
    t: list[Table] = []

    # 3.10 decisions (parents first) --------------------------------------------
    t.append(
        _table(
            "approval_policies",
            UUID_PK,
            [
                f"account_id {ID} NULL",
                _scope("account_id"),
                "resource VARCHAR(32) NOT NULL",
                # auto_source_cancellation (#1606): a separate, explicit opt-in
                # for publishing source cancellations; off unless the owner adds it
                "mode ENUM('manual','auto_within_tolerance',"
                "'auto_source_cancellation') NOT NULL DEFAULT 'manual'",
                "tolerance JSON NULL",
                f"effective_from {TS} NOT NULL",
                f"effective_to {TS} NULL",
                "policy_epoch BIGINT UNSIGNED NOT NULL",
            ],
            [
                "UNIQUE KEY uq_approval_policies "
                "(owner_id, account_scope, resource, effective_from)",
                _fk("approval_policies", "account_id", "accounts"),
            ],
        )
    )
    t.append(
        _table(
            "source_precedence",
            UUID_PK,
            [
                f"account_id {ID} NOT NULL",
                "resource VARCHAR(32) NOT NULL",
                f"preferred_source_kind {SOURCE_KINDS} NOT NULL",
                "fallback_rule VARCHAR(32) NOT NULL",
                f"effective_from {TS} NOT NULL",
                f"effective_to {TS} NULL",
                "policy_epoch BIGINT UNSIGNED NOT NULL",
            ],
            [
                "UNIQUE KEY uq_source_precedence (account_id, resource, effective_from)",
                _fk("source_precedence", "account_id", "accounts"),
            ],
        )
    )
    t.append(
        _table(
            "reconciliation_decisions",
            UUID_PK,
            [
                f"candidate_ref {SKEY} NOT NULL",
                f"compared_source_kind {SOURCE_KINDS} NOT NULL",
                "tolerance JSON NULL",
                "discrepancy_class VARCHAR(40) NOT NULL",
                "outcome ENUM('accepted','rejected','deferred') NOT NULL",
                "decided_by ENUM('owner','auto_policy') NOT NULL",
                f"approval_policy_id {ID} NULL",
                f"decided_at {TS} NOT NULL",
                "policy_epoch BIGINT UNSIGNED NOT NULL",
            ],
            [
                "INDEX idx_reconciliation_decisions_candidate "
                "(owner_id, candidate_ref)",
                _fk(
                    "reconciliation_decisions",
                    "approval_policy_id",
                    "approval_policies",
                ),
            ],
        )
    )

    # 3.11 publication ----------------------------------------------------------
    t.append(
        _table(
            "ingest_receipts",
            UUID_PK,
            [
                f"candidate_sha256 {HASH} NOT NULL",
                f"source_kind {SOURCE_KINDS} NOT NULL",
                "target VARCHAR(48) NOT NULL",
                f"approval_ref {ID} NULL",
                "policy_epoch BIGINT UNSIGNED NOT NULL",
                "record_counts JSON NOT NULL",  # counts only, never values
                "status ENUM('committed','rejected','failed','archived','erased') "
                "NOT NULL",
                f"committed_at {TS} NOT NULL",
            ],
            [
                # replay of the same candidate cannot publish twice
                "UNIQUE KEY uq_ingest_receipts (owner_id, target, candidate_sha256)",
                _fk("ingest_receipts", "approval_ref", "reconciliation_decisions"),
            ],
        )
    )
    t.append(
        _table(
            "canonical_generations",
            UUID_PK,
            [
                f"account_id {ID} NOT NULL",
                "resource VARCHAR(32) NOT NULL",
                "generation_no BIGINT UNSIGNED NOT NULL",
                f"snapshot_id {ID} NULL",
                f"receipt_id {ID} NOT NULL",
                f"valid_as_of {TS} NOT NULL",
                f"published_at {TS} NOT NULL",
                f"superseded_at {TS} NULL",
                "effective_marker TINYINT NULL",
            ],
            [
                "UNIQUE KEY uq_canonical_generations_no "
                "(account_id, resource, generation_no)",
                # exactly one effective generation: marker is 1 or NULL
                "UNIQUE KEY uq_canonical_generations_effective "
                "(account_id, resource, effective_marker)",
                "CONSTRAINT ck_canonical_generations_marker CHECK "
                "(effective_marker IS NULL OR effective_marker = 1)",
                _fk("canonical_generations", "account_id", "accounts"),
                _fk("canonical_generations", "snapshot_id", "account_snapshots"),
                _fk("canonical_generations", "receipt_id", "ingest_receipts"),
            ],
        )
    )
    t.append(
        _table(
            "source_lineage",
            ROWID,
            [
                "canonical_table VARCHAR(48) NOT NULL",
                "canonical_ref VARCHAR(64) NOT NULL",
                f"source_kind {SOURCE_KINDS} NOT NULL",
                f"source_ref {SKEY} NOT NULL",
                "normalizer_version VARCHAR(32) NULL",
                f"receipt_id {ID} NOT NULL",
            ],
            [
                "INDEX idx_source_lineage_canonical (canonical_table, canonical_ref)",
                _fk("source_lineage", "receipt_id", "ingest_receipts"),
            ],
        )
    )
    t.append(
        _table(
            "privacy_classifications",
            ROWID,
            [
                "subject_table VARCHAR(48) NOT NULL",
                "subject_ref VARCHAR(64) NOT NULL",
                "class ENUM('private_no_model','status_only','public_reference') "
                "NOT NULL DEFAULT 'private_no_model'",
                "propagated_from JSON NULL",
                f"assigned_at {TS} NOT NULL",
            ],
            ["UNIQUE KEY uq_privacy_classifications (subject_table, subject_ref)"],
        )
    )
    t.append(
        _table(
            "legacy_import_runs",
            UUID_PK,
            [
                "legacy_schema VARCHAR(64) NOT NULL",
                "legacy_table VARCHAR(64) NOT NULL",
                "max_legacy_id BIGINT NOT NULL",
                "row_count BIGINT NOT NULL",
                f"checksum {HASH} NOT NULL",
                f"receipt_id {ID} NOT NULL",
                f"imported_at {TS} NOT NULL",
            ],
            [
                "UNIQUE KEY uq_legacy_import_runs "
                "(legacy_table, max_legacy_id, checksum)",
                _fk("legacy_import_runs", "receipt_id", "ingest_receipts"),
            ],
        )
    )

    # 3.9 valuation -------------------------------------------------------------
    t.append(
        _table(
            "valuation_runs",
            UUID_PK,
            [
                "scope_kind ENUM('account','portfolio','household') NOT NULL",
                f"scope_id {ID} NOT NULL",
                f"as_of {TS} NOT NULL",
                "method ENUM('broker_reported','local_marked') NOT NULL",
                "status ENUM('complete','partial','failed') NOT NULL",
                f"generation_id {ID} NULL",
            ],
            [
                "INDEX idx_valuation_runs_scope (owner_id, scope_id, as_of)",
                _fk("valuation_runs", "generation_id", "canonical_generations"),
            ],
        )
    )
    t.append(
        _table(
            "fx_references",
            UUID_PK,
            [
                f"base {CCY} NOT NULL",
                f"quote {CCY} NOT NULL",
                f"rate {RATE} NOT NULL",
                "source VARCHAR(32) NOT NULL",
                f"as_of {TS} NOT NULL",
            ],
            ["UNIQUE KEY uq_fx_references (owner_id, base, quote, source, as_of)"],
        )
    )
    t.append(
        _table(
            "valuation_components",
            ROWID,
            [
                f"run_id {ID} NOT NULL",
                f"account_id {ID} NOT NULL",
                f"instrument_id {ID} NULL",
                _scope("instrument_id"),
                "component VARCHAR(48) NOT NULL",
                f"currency {CCY} NOT NULL",
                *_decs(("amount", MONEY)),
                "unvalued_reason VARCHAR(48) NULL",  # why no amount: no hidden fallback
                "price_source ENUM('broker','fmp_cached','manual') NULL",
                f"price_as_of {TS} NULL",
                f"fx_reference_id {ID} NULL",
            ],
            [
                "UNIQUE KEY uq_valuation_components "
                "(run_id, account_id, instrument_scope, component, currency)",
                _fk("valuation_components", "run_id", "valuation_runs"),
                _fk("valuation_components", "account_id", "accounts"),
                _fk("valuation_components", "instrument_id", "instruments"),
                _fk("valuation_components", "fx_reference_id", "fx_references"),
            ],
            states=("amount",),
        )
    )
    return tuple(t)


# FKs FS-012a deferred: (table, column, parent table).
DEFERRED_FKS = (
    ("realized_lots", "generation_id", "canonical_generations"),
    ("activity_revisions", "generation_id", "canonical_generations"),
    ("order_observations", "generation_id", "canonical_generations"),
    ("activity_source_links", "decision_id", "reconciliation_decisions"),
    ("transfer_links", "decision_id", "reconciliation_decisions"),
    ("account_source_links", "decision_id", "reconciliation_decisions"),
)


def _fk_alters() -> tuple[Table, ...]:
    return tuple(
        Table(
            f"fk_{table}_{col}",
            f"ALTER TABLE {table} ADD {_fk(table, col, parent)}",
            fk_guard(table, f"fk_{table}_{col}"),
        )
        for table, col, parent in DEFERRED_FKS
    )


def _auto_policy_body() -> str:
    # fixed DDL text, no external input. A held (deferred) auto row needs no
    # policy; a source cancellation needs the auto_source_cancellation mode;
    # every other auto row (accepted or rejected) needs auto_within_tolerance.
    return (
        "    IF NEW.decided_by = 'auto_policy' AND NEW.outcome <> 'deferred' "  # noqa: S608
        "AND NOT EXISTS (\n"
        "        SELECT 1 FROM approval_policies p WHERE p.owner_id = NEW.owner_id\n"
        "        AND p.id = NEW.approval_policy_id AND p.mode = (CASE WHEN "
        "NEW.outcome = 'rejected' AND NEW.discrepancy_class = 'cancelled_at_source' "
        "THEN 'auto_source_cancellation' ELSE 'auto_within_tolerance' END)) THEN\n"
        f"        {signal('auto_policy decision needs an auto approval policy')}\n"
        "    END IF;"
    )


def _build_triggers() -> tuple[Table, ...]:
    t = [
        trigger(
            f"trg_reconciliation_decisions_auto_b{event[0].lower()}",
            "reconciliation_decisions",
            event,
            _auto_policy_body(),
        )
        for event in ("INSERT", "UPDATE")
    ]
    t += [immutable_trigger(table) for table in IMMUTABLE_TABLES]
    return tuple(t)


IMMUTABLE_TABLES = ("source_lineage", "legacy_import_runs")
NEW_TABLES = _build_tables()
NEW_TABLE_NAMES = tuple(t.name for t in NEW_TABLES)
TRIGGERS = _build_triggers()
TABLES = (*NEW_TABLES, *_fk_alters())

# Table groups for grants (privileges.md section 2).
DECISION_TABLES = ("source_precedence", "approval_policies", "reconciliation_decisions")
# Exactly the columns the #1606 persister inserts. ``pdp_reconciler`` gets a
# column-restricted INSERT on these only, so it can never set the owner review
# column ``migrate_owner_decisions`` adds (#1571, #1618).
RECONCILER_INSERT_COLUMNS = (
    "id",
    "owner_id",
    "candidate_ref",
    "compared_source_kind",
    "tolerance",
    "discrepancy_class",
    "outcome",
    "decided_by",
    "approval_policy_id",
    "decided_at",
    "policy_epoch",
)
# The owner control plane keeps writing policies. On decisions it gets a
# column-restricted INSERT for the account-mapping repository (#1611: one
# ``account_mapping`` owner row per mapping decision), never UPDATE and never the
# owner review column; reviewed owner decisions on sync batches are written only
# by ``pdp_owner_reviewer`` (``migrate_owner_decisions``, #1571).
OWNER_CONTROL_WRITES = ("source_precedence", "approval_policies")
# An approval policy is only ever ended, never edited (#1578): column UPDATE, no
# table UPDATE, so re-running these grants can never widen what
# migrate_auto_publish narrows. ``ended_reason`` does not exist yet here;
# migrate_auto_publish adds it and grants UPDATE (effective_to, ended_reason).
OWNER_CONTROL_COLUMN_UPDATES = {"approval_policies": ("effective_to",)}
OWNER_CONTROL_DECISION_COLUMNS = (
    "id",
    "owner_id",
    "candidate_ref",
    "compared_source_kind",
    "discrepancy_class",
    "outcome",
    "decided_by",
    "decided_at",
    "policy_epoch",
)
PUBLISHER_WRITES = (
    "ingest_receipts",
    "canonical_generations",
    "source_lineage",
    "privacy_classifications",
    "valuation_runs",
    "valuation_components",
    "fx_references",
)
IMPORTER_TABLES = (
    "ingest_receipts",
    "canonical_generations",
    "source_lineage",
    "privacy_classifications",
    "legacy_import_runs",
)
READER_TABLES = (
    "canonical_generations",
    # configuration only, no amounts: the advisor readers' source choice (#1573)
    "source_precedence",
    "privacy_classifications",
    "valuation_runs",
    "valuation_components",
    "fx_references",
)


def roles_sql() -> str:
    """Phase 1 text: role creation (no per-table grants; core already ran its own)."""
    return (
        "-- openbb_portfolio publication grants (FS-012b). Text only; owner applies "
        "after G2.\n"
        "CREATE ROLE IF NOT EXISTS 'pdp_migrator', 'pdp_publisher', "
        "'pdp_legacy_importer', 'pdp_owner_control', 'pdp_reader', "
        "'pdp_reconciler';"
    )


def table_grants_sql() -> str:
    """Phase 2 text: per-table GRANTs, to run after ``--apply`` created the tables.

    No DELETE, no GRANT OPTION, no ``*.*``. The publisher appends receipts,
    generations, lineage and valuation rows and may move only the two columns that
    retire a generation; it reads (never writes) decisions: ``pdp_reconciler``
    (#1606) is the only automated decision writer, append-only. The sync writer,
    FMP cache and AI service get nothing.
    """
    lines = [
        "-- openbb_portfolio publication per-table grants (FS-012b). Run AFTER "
        "--apply.",
        # the auto-policy trigger's definer reads exactly these columns
        f"GRANT SELECT (id, owner_id, mode) ON {DB}.approval_policies "
        "TO 'pdp_migrator';",
        f"GRANT SELECT (owner_id, decided_by, approval_policy_id, outcome, "
        "discrepancy_class) ON "
        f"{DB}.reconciliation_decisions TO 'pdp_migrator';",
    ]
    for table in PUBLISHER_WRITES:
        lines.append(f"GRANT SELECT, INSERT ON {DB}.{table} TO 'pdp_publisher';")
    lines.append(
        f"GRANT UPDATE (effective_marker, superseded_at) ON {DB}.canonical_generations "
        "TO 'pdp_publisher';"
    )
    for table in DECISION_TABLES:
        lines.append(f"GRANT SELECT ON {DB}.{table} TO 'pdp_publisher';")
    # FS-027 decision persister (#1606): append-only decisions, no UPDATE/DELETE,
    # so a persisted owner, held or rejected row is never rewritten. INSERT is
    # column-restricted (#1571): never the owner review column.
    lines.append(f"GRANT SELECT ON {DB}.reconciliation_decisions TO 'pdp_reconciler';")
    lines.append(
        f"GRANT INSERT ({', '.join(RECONCILER_INSERT_COLUMNS)}) ON "
        f"{DB}.reconciliation_decisions TO 'pdp_reconciler';"
    )
    lines.append(f"GRANT SELECT ON {DB}.approval_policies TO 'pdp_reconciler';")
    for table in IMPORTER_TABLES:
        lines.append(f"GRANT SELECT, INSERT ON {DB}.{table} TO 'pdp_legacy_importer';")
    for table in OWNER_CONTROL_WRITES:
        if table in OWNER_CONTROL_COLUMN_UPDATES:
            cols = ", ".join(OWNER_CONTROL_COLUMN_UPDATES[table])
            lines.append(
                f"GRANT SELECT, INSERT ON {DB}.{table} TO 'pdp_owner_control';"
            )
            lines.append(
                f"GRANT UPDATE ({cols}) ON {DB}.{table} TO 'pdp_owner_control';"
            )
        else:
            lines.append(
                f"GRANT SELECT, INSERT, UPDATE ON {DB}.{table} TO 'pdp_owner_control';"
            )
    # decisions are append-only for the owner role (#1611): column INSERT, no UPDATE
    lines.append(
        f"GRANT SELECT ON {DB}.reconciliation_decisions TO 'pdp_owner_control';"
    )
    lines.append(
        f"GRANT INSERT ({', '.join(OWNER_CONTROL_DECISION_COLUMNS)}) ON "
        f"{DB}.reconciliation_decisions TO 'pdp_owner_control';"
    )
    for table in NEW_TABLE_NAMES:
        if table not in DECISION_TABLES:
            lines.append(f"GRANT SELECT ON {DB}.{table} TO 'pdp_owner_control';")
    for table in READER_TABLES:
        lines.append(f"GRANT SELECT ON {DB}.{table} TO 'pdp_reader';")
    return "\n".join(lines)


def grants_sql() -> str:
    """Both phases (roles, then per-table grants)."""
    return "\n".join([roles_sql(), table_grants_sql()])


MIGRATION = Migration(
    name=MIGRATION_NAME,
    version=MIGRATION_VERSION,
    tables=(*TABLES, *TRIGGERS),
    grants=roles_sql,
    table_grants=table_grants_sql,
    requires=((FACTS_NAME, FACTS_VERSION),),
)


def run(argv: list[str] | None = None, **kwargs) -> int:
    """CLI entry point; ``connect`` and ``out`` are injectable for tests."""
    return run_migration(MIGRATION, argv, **kwargs)


if __name__ == "__main__":
    sys.exit(run())
