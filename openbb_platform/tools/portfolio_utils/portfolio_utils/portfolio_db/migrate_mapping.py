"""Additive migration: persisted account mapping in ``openbb_portfolio`` (#1611).

Persists the FS-016 mapping engine (#1557) so the Workspace mapping review
(#1566) can run on MySQL. It reuses the canonical tables where they exist and adds
only what the engine needs beyond them:

* ``accounts`` (core): canonical accounts. ``include_new`` inserts one.
* ``account_source_links`` (core): link state, closed and never deleted. Its
  ``decision_id`` already references ``reconciliation_decisions`` (FS-012b). This
  migration adds ``link_seq`` (AUTO_INCREMENT, guarded ``ALTER``) so history can be
  read in insertion order.
* ``reconciliation_decisions`` (FS-012b): one row per mapping decision
  (``discrepancy_class = 'account_mapping'``, ``decided_by = 'owner'``,
  ``policy_epoch`` = the owner's epoch at decision time), so link rows keep a
  valid ``decision_id``.
* New: ``account_discoveries`` (masked discovered accounts; institution
  reference as an HMAC digest only), ``account_discovery_rejections``,
  ``account_mapping_profiles`` (account type and opening date, which ``accounts``
  lacks), ``account_review_items`` and ``account_mapping_decisions`` (the
  decision detail: action, target, review item and the evidence the owner saw;
  same id as its ``reconciliation_decisions`` row; a trigger refuses UPDATE and
  no role gets UPDATE or DELETE, so decisions are append-only).

Every table carries ``owner_id`` and every child references ``(owner_id, id)`` of
its parent, so a row can only point at its own owner's rows. DRY RUN by default.
Runs after ``portfolio_publication`` (``requires``).

Role: the existing ``pdp_owner_control`` (the import-wizard control plane process,
which already writes links, decisions and epochs) gets the extra grants; no new
role, one user per process (privileges.md).

Owner commands (``PDP_PORTFOLIO_DB_*`` set for the migrator)::

    python -m portfolio_utils.portfolio_db.migrate_mapping                  # dry run
    python -m portfolio_utils.portfolio_db.migrate_mapping --emit-grants=roles
    python -m portfolio_utils.portfolio_db.migrate_mapping --apply
    python -m portfolio_utils.portfolio_db.migrate_mapping --emit-grants=tables
"""

# CLI: prints are its output (DDL and names only, never credentials).
# ruff: noqa: T201

from __future__ import annotations

import sys

from ._migrate import Migration, Table, run_migration, signal, trigger
from .migrate_core import CCY, CREATED, ID, SKEY, TAIL, TS, fk
from .migrate_facts import UUID_PK, _table, immutable_trigger
from .migrate_publication import (
    MIGRATION_NAME as PUBLICATION_NAME,
    MIGRATION_VERSION as PUBLICATION_VERSION,
)

MIGRATION_NAME = "portfolio_mapping"
MIGRATION_VERSION = "1"
DB = "openbb_portfolio"
ROLE = "pdp_owner_control"

RID = "VARCHAR(128) CHARACTER SET utf8mb4 COLLATE utf8mb4_bin"
DIGEST = "CHAR(64) CHARACTER SET ascii"
REASON = "VARCHAR(40) CHARACTER SET ascii"
SEQ = "seq BIGINT UNSIGNED NOT NULL AUTO_INCREMENT"

# Columns a re-discovery may refresh. Identity (owner, binding, remote id and the
# source key built from them) never changes.
DISCOVERY_REFRESH_COLUMNS = (
    "connection_id",
    "institution_name",
    "masked_number",
    "account_type",
    "category",
    "status",
    "opening_date",
    "institution_ref",
    "currency",
)
ACTIONS_ENUM = "ENUM('exclude','include_new','map_existing','confirm_continuity')"

_COLUMN_EXISTS = (
    "SELECT 1 FROM information_schema.COLUMNS WHERE TABLE_SCHEMA = DATABASE() "
    "AND TABLE_NAME = %s AND COLUMN_NAME = %s"
)


def _seq_key(table: str) -> str:
    return f"UNIQUE KEY uq_{table}_seq (seq)"


def _build_tables() -> tuple[Table, ...]:
    t: list[Table] = [
        _table(
            "account_discoveries",
            UUID_PK,
            [
                SEQ,
                f"source_key {SKEY} NOT NULL",
                f"binding_id {ID} NOT NULL",
                f"provider_account_id {RID} NOT NULL",
                f"connection_id {RID} NULL",
                "institution_name VARCHAR(100) NULL",
                "masked_number VARCHAR(64) NOT NULL",
                "account_type VARCHAR(64) NULL",
                "category VARCHAR(32) NULL",
                "status VARCHAR(32) NULL",
                "opening_date DATE NULL",
                f"institution_ref {DIGEST} NULL",  # HMAC-SHA-256 hex, never the ref
                f"currency {CCY} NULL",
            ],
            [
                "UNIQUE KEY uq_account_discoveries_source (owner_id, source_key)",
                _seq_key("account_discoveries"),
                fk("account_discoveries", "binding_id", "connector_bindings"),
            ],
        ),
        _table(
            "account_discovery_rejections",
            UUID_PK,
            [
                SEQ,
                f"source_key {SKEY} NOT NULL",
                f"provider_account_id {RID} NOT NULL",
                f"reason {REASON} NOT NULL",
            ],
            [
                "INDEX idx_account_discovery_rejections_source (owner_id, source_key)",
                _seq_key("account_discovery_rejections"),
            ],
        ),
        Table(
            "account_mapping_profiles",
            "CREATE TABLE IF NOT EXISTS account_mapping_profiles (\n    "
            + ",\n    ".join(
                [
                    f"owner_id {ID} NOT NULL",
                    f"account_id {ID} NOT NULL",
                    "account_type VARCHAR(64) NULL",
                    "opening_date DATE NULL",
                    CREATED,
                    "PRIMARY KEY (owner_id, account_id)",
                    fk("account_mapping_profiles", "account_id", "accounts"),
                    "CONSTRAINT fk_account_mapping_profiles_owner FOREIGN KEY "
                    "(owner_id) REFERENCES owners (id)",
                ]
            )
            + f"\n) {TAIL}",
        ),
        _table(
            "account_review_items",
            UUID_PK,
            [
                SEQ,
                f"source_key {SKEY} NOT NULL",
                "kind ENUM('mapping_required','joint_duplicate','continuity') NOT NULL",
                "suggestions JSON NOT NULL",  # account ids + evidence outcomes only
                f"opened_at {TS} NOT NULL",
                "status ENUM('open','resolved') NOT NULL DEFAULT 'open'",
                "open_marker TINYINT GENERATED ALWAYS AS "
                "(IF(status = 'open', 1, NULL)) STORED",
                f"related_source_key {SKEY} NULL",
                f"predecessor_source_key {SKEY} NULL",
                f"resolved_by_decision_id {ID} NULL",
            ],
            [
                "INDEX idx_account_review_items_source (owner_id, source_key)",
                "UNIQUE KEY uq_account_review_items_open "
                "(owner_id, source_key, open_marker)",
                _seq_key("account_review_items"),
                fk(
                    "account_review_items",
                    "resolved_by_decision_id",
                    "reconciliation_decisions",
                ),
            ],
        ),
        _table(
            "account_mapping_decisions",
            UUID_PK,
            [
                SEQ,
                f"source_key {SKEY} NOT NULL",
                f"action {ACTIONS_ENUM} NOT NULL",
                "decided_by ENUM('owner') NOT NULL",
                f"decided_at {TS} NOT NULL",
                f"target_account_id {ID} NULL",
                f"review_item_id {ID} NULL",
                "evidence JSON NOT NULL",
            ],
            [
                "INDEX idx_account_mapping_decisions_source (owner_id, source_key)",
                _seq_key("account_mapping_decisions"),
                fk("account_mapping_decisions", "id", "reconciliation_decisions"),
                fk("account_mapping_decisions", "target_account_id", "accounts"),
                fk(
                    "account_mapping_decisions",
                    "review_item_id",
                    "account_review_items",
                ),
            ],
        ),
    ]
    return tuple(t)


NEW_TABLES = _build_tables()
NEW_TABLE_NAMES = tuple(t.name for t in NEW_TABLES)

LINK_SEQ = Table(
    "account_source_links.link_seq",
    "ALTER TABLE account_source_links ADD COLUMN link_seq BIGINT UNSIGNED NOT NULL "
    "AUTO_INCREMENT, ADD UNIQUE KEY uq_account_source_links_seq (link_seq)",
    (_COLUMN_EXISTS, ("account_source_links", "link_seq")),
)
_REVIEW_ITEM_RULE = (
    "    IF OLD.status <> 'open' OR NEW.status <> 'resolved' "
    "OR NEW.resolved_by_decision_id IS NULL THEN\n"
    f"        {signal('review items only move from open to resolved, once')}\n"
    "    END IF;"
)
TRIGGERS = (
    immutable_trigger("account_mapping_decisions"),
    trigger(
        "trg_account_review_items_bu",
        "account_review_items",
        "UPDATE",
        _REVIEW_ITEM_RULE,
    ),
)


def roles_sql() -> str:
    """Phase 1 text: the role this migration grants to (it already exists)."""
    return (
        "-- openbb_portfolio account-mapping grants (#1611). Text only; owner "
        "applies after review.\n"
        f"CREATE ROLE IF NOT EXISTS '{ROLE}';"
    )


def table_grants_sql() -> str:
    """Phase 2 text: per-table grants for ``pdp_owner_control`` (after ``--apply``).

    No DELETE, no GRANT OPTION, no ``*.*``. Decisions: SELECT, INSERT only (a
    trigger also refuses UPDATE). Column UPDATE only where state moves: the
    discovery refresh columns and a review item's resolution. Existing grants
    already cover ``account_source_links`` and ``reconciliation_decisions``
    (column UPDATE on link state; decisions SELECT and a column-restricted
    INSERT without ``owner_review_sha256``, ``approval_policy_id`` or
    ``tolerance``, see ``migrate_owner_decisions``) and
    ``policy_epochs`` (SELECT, INSERT, plus the trigger-frozen column UPDATE that
    the epoch bump's locking read needs). The migrator gets column SELECT on what
    the review-item trigger reads. The reader, the sync
    writer, the publisher and the AI service get nothing here.
    """
    lines = [
        "-- openbb_portfolio account-mapping per-table grants (#1611). Run AFTER "
        "--apply.",
        f"GRANT INSERT ON {DB}.accounts TO '{ROLE}';",
    ]
    for table in NEW_TABLE_NAMES:
        lines.append(f"GRANT SELECT, INSERT ON {DB}.{table} TO '{ROLE}';")
    lines.append(
        f"GRANT UPDATE ({', '.join(DISCOVERY_REFRESH_COLUMNS)}) ON "
        f"{DB}.account_discoveries TO '{ROLE}';"
    )
    lines.append(
        f"GRANT UPDATE (status, resolved_by_decision_id) ON "
        f"{DB}.account_review_items TO '{ROLE}';"
    )
    # the review-item trigger's definer reads exactly these columns
    lines.append(
        f"GRANT SELECT (status, resolved_by_decision_id) ON "
        f"{DB}.account_review_items TO 'pdp_migrator';"
    )
    return "\n".join(lines)


MIGRATION = Migration(
    name=MIGRATION_NAME,
    version=MIGRATION_VERSION,
    tables=(*NEW_TABLES, LINK_SEQ, *TRIGGERS),
    grants=roles_sql,
    table_grants=table_grants_sql,
    requires=((PUBLICATION_NAME, PUBLICATION_VERSION),),
)


def run(argv: list[str] | None = None, **kwargs) -> int:
    """CLI entry point; ``connect`` and ``out`` are injectable for tests."""
    return run_migration(MIGRATION, argv, **kwargs)


if __name__ == "__main__":
    sys.exit(run())
