"""Legacy compat projection over effective snapshot generations (FS-028, #1569).

Creates two read-only views in ``openbb_portfolio`` (data-model 4.1 item 3) so
legacy readers can switch from ``Portfolio_Positions`` / ``portfolio_basket`` to
the canonical publisher's chosen generation, and nothing else:

* ``compat_portfolio_positions``: the legacy ``Portfolio_Positions`` column shape
  (``snapshot_date``, ``account_name``, ``symbol``, ``quantity``,
  ``current_value``, ``avg_cost_basis``, ``cost_basis_total``,
  ``total_gain_loss``, ...) over rows of the **effective** positions generation of
  each account (``effective_marker = 1``), plus the canonical ids, the VSTATE of
  each value and an exact ``position_key`` (snapshot id + instrument id +
  discriminator; never the float-rounded legacy ``position_key()``). A
  ``complete_empty`` generation contributes no rows, so old holdings disappear.
* ``compat_portfolio_basket``: per owner, instrument and currency totals computed
  from the **identical query** (so both always show the same generation). A total is NULL
  when any contributing value is not ``value`` (no NULL-as-zero sums); currencies
  are never summed together; ``mixed_as_of`` flags totals that span different
  account as-of times (PRD 11.1).

Nothing is rounded or cast: ``total_gain_loss`` is an exact DECIMAL subtraction,
and the legacy percentage columns (``pct_gain_loss``, ``pct_return``,
``portfolio_weight_pct``) are not projected because they need a rounding division;
readers derive them (owner question).

Ownership and security (lead decision for #1569, shared pattern of #1553): both
views are ``SQL SECURITY DEFINER`` with the locked ``pdp_view_definer`` account as
definer, created by a short-lived owner-run account holding ``pdp_view_creator``
(CREATE VIEW + SET_ANY_DEFINER; set up by
``migrate_compat_views.definer_setup_lines``, reused here, not duplicated).
MySQL requires the creator to hold SELECT on what a view reads, so phase 1 grants
it the exact columns the views read. The locked definer (cannot log in) gets
schema-level SELECT on ``openbb_portfolio``: with only table/column grants MySQL
8.4 rejects a joining DEFINER view (1143/1356) for readers whose view grant comes
through a role. Readers get SELECT on the views only.
Each view is guarded (``information_schema``), so a re-run never needs DROP.
DRY RUN by default; ``--apply`` opt-in; refuses the live FMP schemas and the
mirror as targets.

Owner commands (after ``portfolio_publication``)::

    python -m portfolio_utils.portfolio_db.migrate_compat                  # dry run
    python -m portfolio_utils.portfolio_db.migrate_compat --emit-grants=roles
    python -m portfolio_utils.portfolio_db.migrate_compat --apply   # as the creator
    python -m portfolio_utils.portfolio_db.migrate_compat --emit-grants=tables
"""

# CLI: prints are its output (DDL and names only, never credentials).
# S608: the view DDL is fixed text with no external input.
# ruff: noqa: T201, S608

from __future__ import annotations

import sys

from ._migrate import Migration, Table, run_migration
from .migrate_compat_views import (
    CREATOR_ROLE,
    DEFINER,
    definer_setup_lines,
    view_guard,
    view_head,
)
from .migrate_publication import (
    MIGRATION_NAME as PUBLICATION_NAME,
    MIGRATION_VERSION as PUBLICATION_VERSION,
)

MIGRATION_NAME = "portfolio_compat"
MIGRATION_VERSION = "1"
DB = "openbb_portfolio"

POSITIONS_VIEW = "compat_portfolio_positions"
BASKET_VIEW = "compat_portfolio_basket"

_POSITIONS_SELECT = """SELECT
    g.owner_id AS owner_id,
    g.account_id AS account_id,
    g.id AS generation_id,
    g.generation_no AS generation_no,
    g.snapshot_id AS snapshot_id,
    s.source_kind AS source_kind,
    s.completeness AS completeness,
    s.valid_as_of AS snapshot_date,
    s.observed_at AS observed_at,
    COALESCE(a.legacy_label, a.masked_label) AS account_name,
    '' AS basket_name,
    p.instrument_id AS instrument_id,
    i.primary_symbol AS symbol,
    i.description AS description,
    p.acquired_date AS acquired,
    p.term AS term,
    p.units AS quantity,
    p.units_state AS quantity_state,
    p.price AS price,
    p.price_state AS price_state,
    p.market_value AS current_value,
    p.market_value_state AS current_value_state,
    p.cost_basis_per_unit AS avg_cost_basis,
    p.cost_basis_per_unit_state AS avg_cost_basis_state,
    p.cost_basis_total AS cost_basis_total,
    p.cost_basis_total_state AS cost_basis_total_state,
    p.market_value - p.cost_basis_total AS total_gain_loss,
    p.currency AS currency,
    p.share_source AS share_source,
    p.row_kind AS row_kind,
    p.counted_in_cash AS counted_in_cash,
    CONCAT(g.snapshot_id, ':', p.instrument_id, ':', p.position_discriminator)
        AS position_key
FROM canonical_generations g
JOIN account_snapshots s ON s.owner_id = g.owner_id AND s.id = g.snapshot_id
JOIN position_snapshots p ON p.owner_id = g.owner_id AND p.snapshot_id = g.snapshot_id
JOIN accounts a ON a.owner_id = g.owner_id AND a.id = g.account_id
JOIN instruments i ON i.owner_id = p.owner_id AND i.id = p.instrument_id
WHERE g.resource = 'positions' AND g.effective_marker = 1"""
_POSITIONS_SQL = f"{view_head(POSITIONS_VIEW)}\n{_POSITIONS_SELECT}"


def _total(value: str, state: str, name: str) -> str:
    # NULL (unknown) unless every contributing value is a real value
    return f"    CASE WHEN SUM({state} <> 'value') = 0 THEN SUM({value}) END AS {name}"


_BASKET_SQL = "\n".join(
    [
        view_head(BASKET_VIEW),
        "SELECT",
        "    owner_id,",
        "    instrument_id,",
        "    currency,",
        "    MAX(symbol) AS symbol,",
        "    MAX(description) AS description,",
        "    MAX(snapshot_date) AS snapshot_date,",
        "    MIN(snapshot_date) AS earliest_snapshot_date,",
        "    MIN(snapshot_date) <> MAX(snapshot_date) AS mixed_as_of,",
        "    COUNT(DISTINCT generation_id) AS generation_count,",
        "    COUNT(*) AS row_count,",
        _total("quantity", "quantity_state", "total_quantity") + ",",
        _total("cost_basis_total", "cost_basis_total_state", "total_cost_basis") + ",",
        _total("current_value", "current_value_state", "total_current_value") + ",",
        "    CASE WHEN SUM(total_gain_loss IS NULL) = 0 THEN SUM(total_gain_loss) END"
        " AS total_gain_loss",
        # the identical positions query (not the view): same generation by
        # construction, and the creator/definer need no grant on a view that
        # does not exist yet when phase 1 runs
        f"FROM (\n{_POSITIONS_SELECT}\n) AS cp",
        "GROUP BY owner_id, instrument_id, currency",
    ]
)

VIEWS = (
    Table(POSITIONS_VIEW, _POSITIONS_SQL, view_guard(POSITIONS_VIEW)),
    Table(BASKET_VIEW, _BASKET_SQL, view_guard(BASKET_VIEW)),
)
VIEW_NAMES = tuple(v.name for v in VIEWS)


# Exactly the base columns the positions view reads (creator and definer).
VIEW_READS: dict[str, tuple[str, ...]] = {
    "canonical_generations": (
        "id",
        "owner_id",
        "account_id",
        "resource",
        "generation_no",
        "snapshot_id",
        "effective_marker",
    ),
    "account_snapshots": (
        "id",
        "owner_id",
        "source_kind",
        "completeness",
        "valid_as_of",
        "observed_at",
    ),
    "position_snapshots": (
        "owner_id",
        "snapshot_id",
        "instrument_id",
        "position_discriminator",
        "row_kind",
        "units",
        "units_state",
        "price",
        "price_state",
        "market_value",
        "market_value_state",
        "cost_basis_total",
        "cost_basis_total_state",
        "cost_basis_per_unit",
        "cost_basis_per_unit_state",
        "currency",
        "counted_in_cash",
        "acquired_date",
        "term",
        "share_source",
    ),
    "accounts": ("id", "owner_id", "legacy_label", "masked_label"),
    "instruments": ("id", "owner_id", "primary_symbol", "description"),
}


def roles_sql() -> str:
    """Phase 1 text (owner, before ``--apply``): definer setup and read grants."""
    lines = [
        "-- openbb_portfolio compat views (FS-028). Text only; owner applies after "
        "G2.",
        "CREATE ROLE IF NOT EXISTS 'pdp_publisher', 'pdp_owner_control', "
        "'pdp_reader', 'pdp_reconciler';",
        *definer_setup_lines(),
        "-- CREATE VIEW needs the creator to hold SELECT on what the view reads.",
        "-- Revoke the creator role after --apply.",
    ]
    for table, cols in VIEW_READS.items():
        lines.append(
            f"GRANT SELECT ({', '.join(cols)}) ON {DB}.{table} TO '{CREATOR_ROLE}';"
        )
    lines += [
        "-- The locked definer needs schema-level SELECT: on MySQL 8.4 a DEFINER",
        "-- view joining tables fails (1143/1356) for readers whose view grant",
        "-- comes through a role when the definer holds only table/column grants.",
        f"GRANT SELECT ON {DB}.* TO {DEFINER};",
    ]
    return "\n".join(lines)


def table_grants_sql() -> str:
    """Phase 2 text: view SELECTs and the publisher's policy-epoch re-check.

    No DELETE, no GRANT OPTION, no ``*.*``; nothing for the sync writer, FMP cache
    or AI service. ``policy_epochs`` SELECT lets ``pdp_publisher`` re-check the
    epoch inside its commit transaction (FS-028 acceptance); the column SELECTs
    on ``connector_bindings`` / ``consent_policies`` back the FS-038 connector
    fence (never ``secret_ref``).
    """
    lines = [
        "-- openbb_portfolio compat/publisher grants (FS-028). Run AFTER --apply.",
        f"GRANT SELECT ON {DB}.policy_epochs TO 'pdp_publisher';",
        # the decision persister re-checks the epoch too (#1606)
        f"GRANT SELECT ON {DB}.policy_epochs TO 'pdp_reconciler';",
        "-- FS-038 connector fence: binding state and consent, read FOR SHARE.",
        f"GRANT SELECT (id, owner_id, provider, state) ON {DB}.connector_bindings "
        "TO 'pdp_publisher';",
        f"GRANT SELECT (id, owner_id, provider, approved_at, revoked_at) ON "
        f"{DB}.consent_policies TO 'pdp_publisher';",
    ]
    for view in VIEW_NAMES:
        for role in ("pdp_reader", "pdp_owner_control"):
            lines.append(f"GRANT SELECT ON {DB}.{view} TO '{role}';")
    return "\n".join(lines)


def grants_sql() -> str:
    """Both phases (roles, then grants)."""
    return roles_sql() + "\n" + table_grants_sql()


MIGRATION = Migration(
    name=MIGRATION_NAME,
    version=MIGRATION_VERSION,
    tables=VIEWS,
    grants=roles_sql,
    table_grants=table_grants_sql,
    requires=((PUBLICATION_NAME, PUBLICATION_VERSION),),
)


def run(argv: list[str] | None = None, **kwargs) -> int:
    """CLI entry point; ``connect`` and ``out`` are injectable for tests."""
    return run_migration(MIGRATION, argv, **kwargs)


if __name__ == "__main__":
    sys.exit(run())
