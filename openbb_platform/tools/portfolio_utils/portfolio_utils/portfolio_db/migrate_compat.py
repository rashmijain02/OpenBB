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
  **from that view** (so both always show the same generation). A total is NULL
  when any contributing value is not ``value`` (no NULL-as-zero sums); currencies
  are never summed together; ``mixed_as_of`` flags totals that span different
  account as-of times (PRD 11.1).

Nothing is rounded or cast: ``total_gain_loss`` is an exact DECIMAL subtraction,
and the legacy percentage columns (``pct_gain_loss``, ``pct_return``,
``portfolio_weight_pct``) are not projected because they need a rounding division;
readers derive them. ``SQL SECURITY INVOKER``: a reader needs its own SELECT on
the base tables (``pdp_reader`` has it), and ``CREATE VIEW`` itself needs the
creator to hold SELECT on the referenced columns, which ``pdp_migrator``
deliberately lacks. **G2 question**: apply this module as the owner account (or
grant a locked definer the column SELECTs). DRY RUN by default; ``--apply``
opt-in; refuses the live FMP schemas and the mirror as targets.

Owner commands (after ``portfolio_publication``)::

    python -m portfolio_utils.portfolio_db.migrate_compat                  # dry run
    python -m portfolio_utils.portfolio_db.migrate_compat --emit-grants=roles
    python -m portfolio_utils.portfolio_db.migrate_compat --apply
    python -m portfolio_utils.portfolio_db.migrate_compat --emit-grants=tables
"""

# CLI: prints are its output (DDL and names only, never credentials).
# S608: the view DDL is fixed text with no external input.
# ruff: noqa: T201, S608

from __future__ import annotations

import sys

from ._migrate import Migration, Table, run_migration
from .migrate_publication import (
    MIGRATION_NAME as PUBLICATION_NAME,
    MIGRATION_VERSION as PUBLICATION_VERSION,
)

MIGRATION_NAME = "portfolio_compat"
MIGRATION_VERSION = "1"
DB = "openbb_portfolio"

POSITIONS_VIEW = "compat_portfolio_positions"
BASKET_VIEW = "compat_portfolio_basket"

_POSITIONS_SQL = f"""CREATE OR REPLACE SQL SECURITY INVOKER VIEW {POSITIONS_VIEW} AS
SELECT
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


def _total(value: str, state: str, name: str) -> str:
    # NULL (unknown) unless every contributing value is a real value
    return f"    CASE WHEN SUM({state} <> 'value') = 0 THEN SUM({value}) END AS {name}"


_BASKET_SQL = "\n".join(
    [
        f"CREATE OR REPLACE SQL SECURITY INVOKER VIEW {BASKET_VIEW} AS",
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
        f"FROM {POSITIONS_VIEW}",
        "GROUP BY owner_id, instrument_id, currency",
    ]
)

VIEWS = (Table(POSITIONS_VIEW, _POSITIONS_SQL), Table(BASKET_VIEW, _BASKET_SQL))
VIEW_NAMES = tuple(v.name for v in VIEWS)


def roles_sql() -> str:
    """Phase 1 text: the roles this module grants to (created by core already)."""
    return (
        "-- openbb_portfolio compat views (FS-028). Text only; owner applies after "
        "G2.\n"
        "CREATE ROLE IF NOT EXISTS 'pdp_publisher', 'pdp_owner_control', "
        "'pdp_reader';"
    )


def table_grants_sql() -> str:
    """Phase 2 text: view SELECTs and the publisher's policy-epoch re-check.

    No DELETE, no GRANT OPTION, no ``*.*``; nothing for the sync writer, FMP cache
    or AI service. ``policy_epochs`` SELECT lets ``pdp_publisher`` re-check the
    epoch inside its commit transaction (FS-028 acceptance).
    """
    lines = [
        "-- openbb_portfolio compat/publisher grants (FS-028). Run AFTER --apply.",
        f"GRANT SELECT ON {DB}.policy_epochs TO 'pdp_publisher';",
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
