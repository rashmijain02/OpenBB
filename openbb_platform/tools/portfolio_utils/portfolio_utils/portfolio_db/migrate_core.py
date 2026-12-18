"""Additive migration: canonical core of ``openbb_portfolio`` (FS-011, #1551).

Creates data-model 3.1-3.4 (ownership and access, consent and policy epochs,
connector bindings, accounts and source links, portfolios, instruments). DRY RUN
by default; it only ever ``CREATE TABLE IF NOT EXISTS`` and never touches a
legacy table (``owner_config_*``, ``advisor_account_register`` land here later
through the FS-012b legacy importer as a *source*).

Owner commands (PDP_PORTFOLIO_DB_HOST/PORT/USER/PASSWORD set for the migrator
account; the empty ``openbb_portfolio`` schema must already exist; ``DB_*`` is
never read)::

    python -m portfolio_utils.portfolio_db.migrate_core                      # dry run
    python -m portfolio_utils.portfolio_db.migrate_core --emit-grants=roles  # 1: before
    python -m portfolio_utils.portfolio_db.migrate_core --apply
    python -m portfolio_utils.portfolio_db.migrate_core --emit-grants=tables # 2: after

Design rules enforced here (see specs/gh-1540-m1-offline-contract/data-model.md):
opaque ``CHAR(36)`` UUID keys; ``owner_id`` on every table; remote provider ids
only as namespaced aliases in ``account_source_links`` (``remote_account_id``) and
``instrument_source_aliases`` (``source_key``); local notes/mapping in tables
separate from provider-owned fields. Only this migration's target,
``openbb_portfolio``, is accepted; the live FMP schemas and the mirror are refused.
"""

# CLI: prints are its output (DDL and names only, never credentials).
# ruff: noqa: T201

from __future__ import annotations

import sys

from ._migrate import (
    Migration,
    Table,
    run_migration,
    signal,
    trigger,
    version_table_grant_sql,
)

MIGRATION_NAME = "portfolio_core"
MIGRATION_VERSION = "1"

ID = "CHAR(36) CHARACTER SET ascii COLLATE ascii_bin"
RID = "VARCHAR(128) CHARACTER SET utf8mb4 COLLATE utf8mb4_bin"
SKEY = "VARCHAR(200) CHARACTER SET utf8mb4 COLLATE utf8mb4_bin"
CCY = "CHAR(3) CHARACTER SET ascii"
TS = "DATETIME(6)"
SOURCE_KINDS = "ENUM('snaptrade','csv_legacy','csv_import','manual')"
TAIL = "ENGINE=InnoDB DEFAULT CHARSET=utf8mb4"
CREATED = "created_at DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6)"


def owner_id_key(table: str) -> str:
    """Return ``UNIQUE (owner_id, id)``, the target of every owner-scoped FK."""
    return f"UNIQUE KEY uq_{table}_owner_id (owner_id, id)"


def _table(name: str, columns: list[str], keys: list[str]) -> Table:
    """Render one ``CREATE TABLE IF NOT EXISTS`` (``owner_id`` is checked in tests).

    Every table with a UUID ``id`` (except ``owners``, whose ``owner_id = id``)
    gets :func:`owner_id_key`, so children reference ``(owner_id, id)``.
    """
    if columns[0].startswith(f"id {ID}") and name != "owners":
        keys = [owner_id_key(name), *keys]
    body = ",\n    ".join([*columns, CREATED, *keys])
    ddl = f"CREATE TABLE IF NOT EXISTS {name} (\n    {body}\n) {TAIL}"
    return Table(name, ddl)


def _owner_fk(table: str) -> str:
    return (
        f"CONSTRAINT fk_{table}_owner FOREIGN KEY (owner_id) " "REFERENCES owners (id)"
    )


def fk(table: str, col: str, parent: str) -> str:
    """Owner-scoped composite FK: a child row can only reference its own owner's parent.

    MySQL skips the check when ``col`` is NULL (MATCH SIMPLE), so optional links
    stay optional.
    """
    return (
        f"CONSTRAINT fk_{table}_{col} FOREIGN KEY (owner_id, {col}) "
        f"REFERENCES {parent} (owner_id, id)"
    )


_fk = fk


def _build_tables() -> tuple[Table, ...]:
    t: list[Table] = []

    # 3.1 ownership and access ------------------------------------------------
    t.append(
        _table(
            "owners",
            [
                f"id {ID} NOT NULL PRIMARY KEY",
                f"owner_id {ID} NOT NULL",
                "label VARCHAR(64) NOT NULL",
                "status ENUM('active','disabled') NOT NULL DEFAULT 'active'",
            ],
            [
                "CONSTRAINT ck_owners_scope CHECK (owner_id = id)",
                "UNIQUE KEY uq_owners_label (label)",
            ],
        )
    )
    t.append(
        _table(
            "households",
            [
                f"id {ID} NOT NULL PRIMARY KEY",
                f"owner_id {ID} NOT NULL",
                "slug VARCHAR(40) NOT NULL",
            ],
            ["UNIQUE KEY uq_households_slug (owner_id, slug)", _owner_fk("households")],
        )
    )
    t.append(
        _table(
            "owner_memberships",
            [
                f"id {ID} NOT NULL PRIMARY KEY",
                f"owner_id {ID} NOT NULL",
                f"household_id {ID} NOT NULL",
                "role ENUM('primary','spouse','joint','dependent','other') NOT NULL",
                "effective_from DATE NOT NULL",
                "effective_to DATE NULL",
            ],
            [
                "UNIQUE KEY uq_owner_memberships (owner_id, household_id, effective_from)",
                _owner_fk("owner_memberships"),
                _fk("owner_memberships", "household_id", "households"),
            ],
        )
    )
    t.append(
        _table(
            "application_grants",
            [
                f"id {ID} NOT NULL PRIMARY KEY",
                f"owner_id {ID} NOT NULL",
                "app_principal VARCHAR(64) NOT NULL",
                "scope_kind ENUM('household','account','portfolio') NOT NULL",
                f"scope_id {ID} NOT NULL",
                "capabilities JSON NOT NULL",
                f"granted_at {TS} NOT NULL",
                f"revoked_at {TS} NULL",
                "policy_epoch BIGINT UNSIGNED NOT NULL",
            ],
            [
                "UNIQUE KEY uq_application_grants (owner_id, app_principal, "
                "scope_kind, scope_id, granted_at)",
                _owner_fk("application_grants"),
            ],
        )
    )
    t.append(
        _table(
            "consent_policies",
            [
                f"id {ID} NOT NULL PRIMARY KEY",
                f"owner_id {ID} NOT NULL",
                "provider VARCHAR(32) CHARACTER SET ascii NOT NULL",
                "policy_version VARCHAR(32) NOT NULL",
                "mode ENUM('personal_key_read_only') NOT NULL",
                "approved_resources JSON NOT NULL",
                f"approved_at {TS} NOT NULL",
                f"revoked_at {TS} NULL",
                "gate_ref VARCHAR(16) NULL",
            ],
            [
                "UNIQUE KEY uq_consent_policies (owner_id, provider, policy_version)",
                _owner_fk("consent_policies"),
            ],
        )
    )
    t.append(
        _table(
            "policy_epochs",
            [
                f"owner_id {ID} NOT NULL",
                "epoch BIGINT UNSIGNED NOT NULL",
                f"changed_at {TS} NOT NULL",
                "reason_class VARCHAR(40) NOT NULL",
            ],
            ["PRIMARY KEY (owner_id, epoch)", _owner_fk("policy_epochs")],
        )
    )
    t.append(
        _table(
            "connector_bindings",
            [
                f"id {ID} NOT NULL PRIMARY KEY",
                f"owner_id {ID} NOT NULL",
                "provider VARCHAR(32) CHARACTER SET ascii NOT NULL",
                "secret_ref VARCHAR(128) NOT NULL",  # secret-store name, never a value
                "state ENUM('unconfigured','consent_required','awaiting_owner_link',"
                "'discovered','mapping_required','ready','disabled',"
                "'reconnect_required','verifying','paused','disconnected') "
                "NOT NULL DEFAULT 'unconfigured'",
                f"read_only_evidence_at {TS} NULL",
                f"disconnected_at {TS} NULL",
            ],
            [
                "UNIQUE KEY uq_connector_bindings (owner_id, provider, secret_ref)",
                _owner_fk("connector_bindings"),
            ],
        )
    )
    t.append(
        _table(
            "connector_lifecycle_events",
            [
                "id BIGINT UNSIGNED NOT NULL AUTO_INCREMENT PRIMARY KEY",
                f"owner_id {ID} NOT NULL",
                f"binding_id {ID} NOT NULL",
                "`event` ENUM('pause','resume','reconnect','revoke','disconnect',"
                "'erase_request') NOT NULL",
                "actor ENUM('owner','system') NOT NULL",
                f"`at` {TS} NOT NULL",
                "outcome_class VARCHAR(40) NOT NULL",
            ],
            [
                "INDEX idx_connector_lifecycle_owner_at (owner_id, `at`)",
                _owner_fk("connector_lifecycle_events"),
                _fk("connector_lifecycle_events", "binding_id", "connector_bindings"),
            ],
        )
    )

    # 3.2 accounts --------------------------------------------------------------
    t.append(
        _table(
            "accounts",
            [
                f"id {ID} NOT NULL PRIMARY KEY",
                f"owner_id {ID} NOT NULL",
                f"household_id {ID} NOT NULL",
                "account_kind ENUM('investment','deposit','credit','line_of_credit',"
                "'annuity','mortgage','other') NOT NULL",
                "institution VARCHAR(40) NOT NULL",
                "masked_label VARCHAR(100) NOT NULL",
                f"base_currency {CCY} NOT NULL",
                "lifecycle ENUM('active','closed','excluded') NOT NULL "
                "DEFAULT 'active'",
                "legacy_label VARCHAR(100) NULL",
            ],
            [
                "UNIQUE KEY uq_accounts_legacy_label (owner_id, legacy_label)",
                "UNIQUE KEY uq_accounts_masked_label (owner_id, masked_label)",
                _owner_fk("accounts"),
                _fk("accounts", "household_id", "households"),
            ],
        )
    )
    t.append(
        _table(
            "account_source_links",
            [
                f"id {ID} NOT NULL PRIMARY KEY",
                f"owner_id {ID} NOT NULL",
                f"account_id {ID} NULL",  # NULL: discovered, not yet mapped (FS-016)
                f"source_kind {SOURCE_KINDS} NOT NULL",
                f"binding_id {ID} NULL",
                f"remote_account_id {RID} NULL",
                "legacy_label VARCHAR(100) NULL",
                f"source_key {SKEY} NOT NULL",  # namespaced, e.g. snaptrade:<b>:<r>
                "link_state ENUM('candidate','included','excluded','superseded') "
                "NOT NULL DEFAULT 'excluded'",  # new SnapTrade accounts excluded
                f"decision_id {ID} NULL",
                f"effective_from {TS} NOT NULL",
                f"effective_to {TS} NULL",
                "active_marker TINYINT NULL",  # 1 or NULL; NULLs never collide
                "CHECK (active_marker = 1)",
                "CONSTRAINT ck_account_source_links_included CHECK "
                "(link_state <> 'included' OR account_id IS NOT NULL)",
            ],
            [
                "UNIQUE KEY uq_account_source_links_active (source_key, active_marker)",
                "INDEX idx_account_source_links_account (owner_id, account_id)",
                "INDEX idx_account_source_links_remote (binding_id, remote_account_id)",
                _owner_fk("account_source_links"),
                _fk("account_source_links", "account_id", "accounts"),
                _fk("account_source_links", "binding_id", "connector_bindings"),
            ],
        )
    )
    t.append(
        _table(
            "account_classifications",
            [
                f"id {ID} NOT NULL PRIMARY KEY",
                f"owner_id {ID} NOT NULL",
                f"account_id {ID} NOT NULL",
                "tax_type VARCHAR(20) NULL",
                "account_subtype VARCHAR(32) NULL",
                "owner_role VARCHAR(20) NULL",
                "is_liability TINYINT(1) NOT NULL",
                "in_net_worth TINYINT(1) NOT NULL",
                "cadence_days INT NULL",
                "source ENUM('owner','register_import','owner_config_import') NOT NULL",
                f"effective_from {TS} NOT NULL",
                f"effective_to {TS} NULL",
            ],
            [
                "UNIQUE KEY uq_account_classifications (account_id, effective_from)",
                _owner_fk("account_classifications"),
                _fk("account_classifications", "account_id", "accounts"),
            ],
        )
    )
    t.append(
        _table(
            "account_annotations",  # local notes only; never provider fields (FR-019)
            [
                f"id {ID} NOT NULL PRIMARY KEY",
                f"owner_id {ID} NOT NULL",
                f"account_id {ID} NOT NULL",
                "note_kind VARCHAR(20) NOT NULL",
                "body TEXT NOT NULL",
                "updated_at DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6) "
                "ON UPDATE CURRENT_TIMESTAMP(6)",
            ],
            [
                "INDEX idx_account_annotations_account (account_id)",
                _owner_fk("account_annotations"),
                _fk("account_annotations", "account_id", "accounts"),
            ],
        )
    )

    # 3.3 portfolios ------------------------------------------------------------
    t.append(
        _table(
            "portfolios",
            [
                f"id {ID} NOT NULL PRIMARY KEY",
                f"owner_id {ID} NOT NULL",
                f"household_id {ID} NOT NULL",
                "label VARCHAR(100) NOT NULL",
                "purpose VARCHAR(40) NOT NULL",
                f"reporting_currency {CCY} NOT NULL",
                "grouping_policy JSON NOT NULL",
                f"archived_at {TS} NULL",
            ],
            [
                "UNIQUE KEY uq_portfolios_label (owner_id, label)",
                _owner_fk("portfolios"),
                _fk("portfolios", "household_id", "households"),
            ],
        )
    )
    t.append(
        _table(
            "portfolio_account_assignments",
            [
                f"id {ID} NOT NULL PRIMARY KEY",
                f"owner_id {ID} NOT NULL",
                f"portfolio_id {ID} NOT NULL",
                f"account_id {ID} NOT NULL",
                "role ENUM('member','reference') NOT NULL",
                "allocation_weight DECIMAL(13,10) NULL",
                "effective_from DATE NOT NULL",
                "effective_to DATE NULL",
            ],
            [
                "UNIQUE KEY uq_portfolio_account_assignments "
                "(portfolio_id, account_id, effective_from)",
                _owner_fk("portfolio_account_assignments"),
                _fk("portfolio_account_assignments", "portfolio_id", "portfolios"),
                _fk("portfolio_account_assignments", "account_id", "accounts"),
            ],
        )
    )
    t.append(
        _table(
            "portfolio_groupings",
            [
                f"id {ID} NOT NULL PRIMARY KEY",
                f"owner_id {ID} NOT NULL",
                f"portfolio_id {ID} NULL",
                "kind VARCHAR(20) NOT NULL",
                "item_key VARCHAR(160) NOT NULL",
                "payload JSON NOT NULL",
                "legacy_config_version_id BIGINT NULL",
                "effective_from DATE NOT NULL",
                "effective_to DATE NULL",
            ],
            [
                "UNIQUE KEY uq_portfolio_groupings "
                "(owner_id, kind, item_key, effective_from)",
                _owner_fk("portfolio_groupings"),
                _fk("portfolio_groupings", "portfolio_id", "portfolios"),
            ],
        )
    )

    # 3.4 instruments -----------------------------------------------------------
    t.append(
        _table(
            "instruments",
            [
                f"id {ID} NOT NULL PRIMARY KEY",
                f"owner_id {ID} NOT NULL",
                "kind VARCHAR(32) NOT NULL",
                "primary_symbol VARCHAR(64) NULL",  # display only, never identity
                "exchange_mic VARCHAR(16) NULL",
                f"currency {CCY} NOT NULL",
                "cusip CHAR(9) CHARACTER SET ascii NULL",
                "isin CHAR(12) CHARACTER SET ascii NULL",
                "figi CHAR(12) CHARACTER SET ascii NULL",
                "description VARCHAR(255) NULL",
                "fmp_symbol VARCHAR(32) NULL",
                f"fmp_matched_at {TS} NULL",
                "analytics_support ENUM('supported','partial','unsupported') "
                "NOT NULL DEFAULT 'unsupported'",
            ],
            [
                "INDEX idx_instruments_cusip (owner_id, cusip)",
                "INDEX idx_instruments_symbol (owner_id, primary_symbol)",
                _owner_fk("instruments"),
            ],
        )
    )
    t.append(
        _table(
            "instrument_source_aliases",
            [
                f"id {ID} NOT NULL PRIMARY KEY",
                f"owner_id {ID} NOT NULL",
                f"instrument_id {ID} NOT NULL",
                f"source_kind {SOURCE_KINDS} NOT NULL",
                f"source_key {SKEY} NOT NULL",  # snaptrade:<remote id> | csv_legacy:<sym>
                "active_marker TINYINT NULL",
                "CHECK (active_marker = 1)",
            ],
            [
                "UNIQUE KEY uq_instrument_source_aliases_active "
                "(owner_id, source_key, active_marker)",
                _owner_fk("instrument_source_aliases"),
                _fk("instrument_source_aliases", "instrument_id", "instruments"),
            ],
        )
    )
    return tuple(t)


TABLES = _build_tables()
TABLE_NAMES = tuple(t.name for t in TABLES)

DB = "openbb_portfolio"

READER_TABLES = tuple(n for n in TABLE_NAMES if n != "connector_bindings")
OWNER_MUTABLE = (
    "consent_policies",
    "connector_bindings",
    "account_source_links",
    "account_classifications",
    "account_annotations",
    "portfolios",
    "portfolio_account_assignments",
    "portfolio_groupings",
)
OWNER_APPEND_ONLY = ("policy_epochs", "connector_lifecycle_events")
# Column-level UPDATE instead of table UPDATE, limited to what the control plane
# (connector_control_mysql, #1558) and the mapping repository (#1611) change.
# policy_epochs.changed_at exists only because MySQL 8 needs UPDATE (or DELETE /
# LOCK TABLES) for commit_change's SELECT ... FOR UPDATE; trg_policy_epochs_bu
# refuses every update, so epochs stay append-only.
OWNER_COLUMN_UPDATES = {
    "consent_policies": ("revoked_at",),
    # secret_ref / disconnected_at: local disconnect and reconnect (#1579)
    "connector_bindings": ("state", "secret_ref", "disconnected_at"),
    "account_source_links": ("effective_to", "link_state", "active_marker"),
    "policy_epochs": ("changed_at",),
}
# No table INSERT for the control plane: no code inserts a binding as
# pdp_owner_control (#1678); migrate_owner_control_binding_insert_revoke
# revokes the INSERT the first text granted.
OWNER_NO_INSERT = ("connector_bindings",)
TRIGGERS = (
    trigger(
        "trg_policy_epochs_bu",
        "policy_epochs",
        "UPDATE",
        f"    {signal('policy_epochs is append-only: rows are never updated')}",
    ),
)
IMPORTER_TABLES = (
    "households",
    "owner_memberships",
    "accounts",
    "account_source_links",
    "account_classifications",
    "portfolio_groupings",
    "instruments",
    "instrument_source_aliases",
)
BINDING_PUBLIC_COLUMNS = (
    "id, owner_id, provider, state, read_only_evidence_at, created_at, "
    "disconnected_at"
)


def _roles_sql() -> str:
    return "\n".join(
        [
            "-- openbb_portfolio core grants (FS-011). Text only; owner applies after G2.",
            "CREATE ROLE IF NOT EXISTS 'pdp_migrator', 'pdp_sync_writer', "
            "'pdp_publisher', 'pdp_legacy_importer', 'pdp_owner_control', "
            "'pdp_reader';",
            f"GRANT CREATE, ALTER, INDEX, CREATE VIEW, TRIGGER, REFERENCES ON {DB}.* "
            "TO 'pdp_migrator';",
            "-- owner-run: schema_migrations must exist before it can be granted on",
            version_table_grant_sql(DB, "pdp_migrator"),
        ]
    )


def _tables_sql() -> str:
    lines = [
        "-- openbb_portfolio per-table grants (FS-011). Run AFTER --apply created "
        "the tables.",
        f"GRANT SELECT ON {DB}.consent_policies TO 'pdp_sync_writer';",
        f"GRANT SELECT ON {DB}.policy_epochs TO 'pdp_sync_writer';",
        f"GRANT SELECT (id, owner_id, provider, secret_ref, state) ON "
        f"{DB}.connector_bindings TO 'pdp_sync_writer';",
        f"GRANT SELECT ON {DB}.account_source_links TO 'pdp_sync_writer';",
    ]
    for table in IMPORTER_TABLES:
        lines.append(f"GRANT SELECT, INSERT ON {DB}.{table} TO 'pdp_legacy_importer';")
    # Unmatched positions link to an `unsupported` instrument; confirm at G2.
    for table in ("instruments", "instrument_source_aliases"):
        lines.append(f"GRANT SELECT, INSERT ON {DB}.{table} TO 'pdp_publisher';")
    for table in TABLE_NAMES:
        if table in OWNER_COLUMN_UPDATES:
            privs = "SELECT" if table in OWNER_NO_INSERT else "SELECT, INSERT"
            lines.append(f"GRANT {privs} ON {DB}.{table} TO 'pdp_owner_control';")
            lines.append(
                f"GRANT UPDATE ({', '.join(OWNER_COLUMN_UPDATES[table])}) ON "
                f"{DB}.{table} TO 'pdp_owner_control';"
            )
        elif table in OWNER_MUTABLE:
            lines.append(
                f"GRANT SELECT, INSERT, UPDATE ON {DB}.{table} TO 'pdp_owner_control';"
            )
        elif table in OWNER_APPEND_ONLY:
            lines.append(
                f"GRANT SELECT, INSERT ON {DB}.{table} TO 'pdp_owner_control';"
            )
        else:
            lines.append(f"GRANT SELECT ON {DB}.{table} TO 'pdp_owner_control';")
    for table in READER_TABLES:
        lines.append(f"GRANT SELECT ON {DB}.{table} TO 'pdp_reader';")
    lines.append(
        f"GRANT SELECT ({BINDING_PUBLIC_COLUMNS}) ON {DB}.connector_bindings "
        "TO 'pdp_reader';"
    )
    return "\n".join(lines)


def grants_sql(phase: str = "all") -> str:
    """Return role GRANT text (text only; never executed here).

    ``phase`` is ``roles`` (phase 1: roles, migrator; before ``--apply``),
    ``tables`` (phase 2: per-table grants; after ``--apply``) or ``all``.
    No DELETE, no GRANT OPTION, no ``*.*``. Principals of the FMP cache, the AI
    service and widgets receive nothing. ``pdp_reader`` is denied
    ``connector_bindings.secret_ref`` by a column-level grant.
    """
    if phase == "roles":
        return _roles_sql()
    if phase == "tables":
        return _tables_sql()
    return _roles_sql() + "\n" + _tables_sql()


MIGRATION = Migration(
    name=MIGRATION_NAME,
    version=MIGRATION_VERSION,
    tables=(*TABLES, *TRIGGERS),
    grants=_roles_sql,
    table_grants=_tables_sql,
)


def run(argv: list[str] | None = None, **kwargs) -> int:
    """CLI entry point; ``connect`` and ``out`` are injectable for tests."""
    return run_migration(MIGRATION, argv, **kwargs)


if __name__ == "__main__":
    sys.exit(run())
