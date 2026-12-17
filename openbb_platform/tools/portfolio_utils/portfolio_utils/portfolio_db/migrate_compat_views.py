"""Read-only compat views in ``openbb_portfolio`` (FS-012b, #1553, task T026).

DRY RUN by default (prints the view DDL, never connects). Creates only
``CREATE VIEW`` objects (each guarded by an ``information_schema`` check) inside ``openbb_portfolio``; nothing is ever
created in the legacy schema (data-model 4.1 item 3).

* ``legacy_equity_grants``, ``legacy_equity_vests``, ``legacy_bank_transactions``:
  ``SQL SECURITY DEFINER`` views over the legacy tables, which stay the only
  writable copy. Explicit column lists (never ``SELECT *``); provenance columns
  (source file hash, line, receipt id, importer) are not exposed. The legacy
  tables are single-tenant, so these views carry no ``owner_id``.
* ``compat_portfolio_positions``: the legacy ``Portfolio_Positions`` column shape
  over the EFFECTIVE canonical position generation (``canonical_generations`` with
  ``effective_marker = 1``). Owner-scoped (``owner_id`` is the first column; every
  read must filter on it). Values the canonical model does not carry stay NULL, never
  an invented ``0``: ``total_gain_loss`` is derived only when both the market value
  and the total cost are reported; ``pct_gain_loss`` is NULL; ``basket_name`` is
  empty; the stock-plan dates are NULL.

The legacy schema name is a parameter (``--legacy-schema``, validated as a plain
identifier, required) used only in view bodies. Owner commands::

    python -m portfolio_utils.portfolio_db.migrate_compat_views \
        --legacy-schema <schema>                      # dry run
    python -m portfolio_utils.portfolio_db.migrate_compat_views \
        --legacy-schema <schema> --emit-grants=roles  # definer + SELECT grants
    python -m portfolio_utils.portfolio_db.migrate_compat_views \
        --legacy-schema <schema> --apply              # owner gate
"""

# CLI: prints are its output (DDL and names only).
# The view DDL is built from fixed names and a validated identifier.
# ruff: noqa: T201, S608

from __future__ import annotations

import re
import sys

from ._migrate import Migration, Table, run_migration
from .migrate_core import DB
from .migrate_publication import (
    MIGRATION_NAME as PUBLICATION_NAME,
    MIGRATION_VERSION as PUBLICATION_VERSION,
)

MIGRATION_NAME = "portfolio_compat_views"
MIGRATION_VERSION = "1"
DEFINER = "'pdp_view_definer'@'localhost'"
CREATOR_ROLE = "pdp_view_creator"
CANONICAL_SOURCES = (
    "position_snapshots",
    "account_snapshots",
    "canonical_generations",
    "accounts",
    "instruments",
)
_IDENT = re.compile(r"^[A-Za-z0-9_]{1,64}$")

LEGACY_VIEW_COLUMNS: dict[str, tuple[str, str, tuple[str, ...]]] = {
    # view name: (legacy table, (id column), columns)
    "legacy_equity_grants": (
        "equity_grants",
        "id",
        (
            "id",
            "institution",
            "account_name",
            "plan_type",
            "grant_ref",
            "symbol",
            "grant_date",
            "granted_quantity",
            "offering_start",
            "offering_end",
            "fingerprint",
            "created_at",
        ),
    ),
    "legacy_equity_vests": (
        "equity_vests",
        "id",
        (
            "id",
            "institution",
            "account_name",
            "grant_fingerprint",
            "plan_type",
            "symbol",
            "event_type",
            "event_date",
            "quantity",
            "status",
            "fmv",
            "purchase_price",
            "qualified_disposition_date",
            "fingerprint",
            "created_at",
        ),
    ),
    "legacy_bank_transactions": (
        "bank_transactions",
        "id",
        (
            "id",
            "institution",
            "account_type",
            "account_name",
            "posted_date",
            "description",
            "payee",
            "amount",
            "running_balance",
            "reference_number",
            "currency",
            "txn_fingerprint",
            "created_at",
        ),
    ),
}

COMPAT_POSITIONS_VIEW = "compat_portfolio_positions"


_VIEW_EXISTS = (
    "SELECT 1 FROM information_schema.VIEWS WHERE TABLE_SCHEMA = DATABASE() "
    "AND TABLE_NAME = %s"
)


def _view_guard(name: str) -> tuple[str, tuple[str, ...]]:
    return (_VIEW_EXISTS, (name,))


def _view_head(name: str) -> str:
    return f"CREATE DEFINER = {DEFINER} SQL SECURITY DEFINER VIEW {name} AS"


def legacy_view(name: str, legacy_schema: str) -> Table:
    """One ``legacy_*`` definer view over ``<legacy_schema>.<table>``."""
    if not _IDENT.match(legacy_schema):
        raise ValueError("invalid legacy schema name")
    table, _, cols = LEGACY_VIEW_COLUMNS[name]
    collist = ", ".join(f"`{c}`" for c in cols)
    ddl = f"{_view_head(name)}\nSELECT {collist}\nFROM `{legacy_schema}`.`{table}`"
    return Table(name, ddl, _view_guard(name))


def positions_view() -> Table:
    """``compat_portfolio_positions``: legacy shape over effective generations."""
    ddl = f"""{_view_head(COMPAT_POSITIONS_VIEW)}
SELECT
    ps.owner_id AS owner_id,
    ps.id AS id,
    s.valid_as_of AS snapshot_date,
    a.legacy_label AS account_name,
    '' AS basket_name,
    i.primary_symbol AS symbol,
    COALESCE(i.description, '') AS description,
    ps.acquired_date AS acquired,
    COALESCE(ps.term, '') AS term,
    CASE WHEN ps.market_value_state = 'value'
          AND ps.cost_basis_total_state = 'value'
         THEN ps.market_value - ps.cost_basis_total END AS total_gain_loss,
    NULL AS pct_gain_loss,
    ps.market_value AS current_value,
    ps.units AS quantity,
    ps.cost_basis_per_unit AS avg_cost_basis,
    ps.cost_basis_total AS cost_basis_total,
    NULL AS transfer_avail_date,
    COALESCE(ps.share_source, '') AS share_source,
    NULL AS grant_date,
    ps.created_at AS created_at
FROM position_snapshots ps
JOIN account_snapshots s
  ON s.owner_id = ps.owner_id AND s.id = ps.snapshot_id
JOIN canonical_generations g
  ON g.owner_id = s.owner_id AND g.snapshot_id = s.id
 AND g.resource = 'positions' AND g.effective_marker = 1
JOIN accounts a
  ON a.owner_id = s.owner_id AND a.id = s.account_id
JOIN instruments i
  ON i.owner_id = ps.owner_id AND i.id = ps.instrument_id"""
    return Table(COMPAT_POSITIONS_VIEW, ddl, _view_guard(COMPAT_POSITIONS_VIEW))


def view_names() -> tuple[str, ...]:
    """Every view this migration creates, in creation order."""
    return (*LEGACY_VIEW_COLUMNS, COMPAT_POSITIONS_VIEW)


def build_migration(legacy_schema: str) -> Migration:
    """Migration for ``legacy_schema`` (a plain identifier, validated)."""
    if not _IDENT.match(legacy_schema):
        raise ValueError("invalid legacy schema name")
    tables = (
        *(legacy_view(n, legacy_schema) for n in LEGACY_VIEW_COLUMNS),
        positions_view(),
    )

    def roles_sql() -> str:
        lines = [
            "-- Compat views (FS-012b). Text only; owner applies. Phase 1, before --apply.",
            f"CREATE USER IF NOT EXISTS {DEFINER} ACCOUNT LOCK;",
            f"CREATE ROLE IF NOT EXISTS '{CREATOR_ROLE}';",
            "-- View creator: CREATE VIEW only (no DROP, no write). A DEFINER other than",
            "-- the creator needs SET_ANY_DEFINER (MySQL 8.2+; SET_USER_ID before), a",
            "-- global privilege: grant this role ONLY to a short-lived owner-run",
            "-- account, never to pdp_migrator or an app.",
            f"GRANT CREATE VIEW ON {DB}.* TO '{CREATOR_ROLE}';",
            f"GRANT SET_ANY_DEFINER ON *.* TO '{CREATOR_ROLE}';",
            "-- schema_migrations: CREATE (IF NOT EXISTS check), SELECT, INSERT.",
            f"GRANT CREATE, SELECT, INSERT ON {DB}.schema_migrations TO '{CREATOR_ROLE}';",
        ]
        lines.append(
            "-- CREATE VIEW needs the creator to hold SELECT on what the view reads"
        )
        lines.append(
            "-- (MySQL checks it), so creator and definer get the same read grants."
        )
        lines.append("-- Revoke the creator role after --apply.")
        for principal in (f"'{CREATOR_ROLE}'", DEFINER):
            for table, _, cols in LEGACY_VIEW_COLUMNS.values():
                collist = ", ".join(f"`{c}`" for c in cols)
                lines.append(
                    f"GRANT SELECT ({collist}) ON `{legacy_schema}`.{table} "
                    f"TO {principal};"
                )
            if principal != DEFINER:
                for table in CANONICAL_SOURCES:
                    lines.append(f"GRANT SELECT ON {DB}.{table} TO {principal};")
        lines += [
            "-- Definer: table-level SELECT on the canonical tables was NOT honoured when a",
            "-- role-based reader selects compat_portfolio_positions (MySQL 8.4.13, live",
            "-- test: error 1143 for the definer), a schema-level grant is. The account is",
            "-- locked (no login) and no view body reads connector_bindings.secret_ref.",
            f"GRANT SELECT ON {DB}.* TO {DEFINER};",
        ]
        return "\n".join(lines)

    def table_grants_sql() -> str:
        return "\n".join(
            f"GRANT SELECT ON {DB}.{name} TO 'pdp_reader';" for name in view_names()
        )

    return Migration(
        name=MIGRATION_NAME,
        version=MIGRATION_VERSION,
        tables=tables,
        grants=roles_sql,
        table_grants=table_grants_sql,
        requires=((PUBLICATION_NAME, PUBLICATION_VERSION),),
    )


def run(argv: list[str] | None = None, **kwargs) -> int:
    """CLI entry point: ``--legacy-schema`` plus the shared migration flags."""
    args = list(sys.argv[1:] if argv is None else argv)
    schema = None
    rest: list[str] = []
    it = iter(args)
    for arg in it:
        if arg == "--legacy-schema":
            schema = next(it, None)
        elif arg.startswith("--legacy-schema="):
            schema = arg.split("=", 1)[1]
        else:
            rest.append(arg)
    out = kwargs.get("out", print)
    if not schema or not _IDENT.match(schema):
        out("refused: --legacy-schema <identifier> is required")
        return 2
    return run_migration(build_migration(schema), rest, **kwargs)


if __name__ == "__main__":
    sys.exit(run())
