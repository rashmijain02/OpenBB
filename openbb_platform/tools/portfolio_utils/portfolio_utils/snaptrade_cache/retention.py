"""Retention guard for the brokerage schemas (PRD 15.4, #1554).

Brokerage evidence and canonical portfolio facts are durable: no TTL job may
delete from them. Freshness expiration is not retention expiration. Prune or
cleanup jobs that resolve a database name at run time call
:func:`refuse_brokerage_schema` before touching anything.

``openbb_fmp_cached`` keeps an identical constant (it must not import this
package); ``tests/snaptrade/test_mirror_retention.py`` checks both stay equal.
"""

from __future__ import annotations

BROKERAGE_SCHEMAS = frozenset({"openbb_snaptrade_cache", "openbb_portfolio"})


def is_brokerage_schema(name: str | None) -> bool:
    """Return True when ``name`` is a durable brokerage schema (any case)."""
    return (name or "").strip().strip("`").lower() in BROKERAGE_SCHEMAS


def refuse_brokerage_schema(name: str | None, job: str) -> None:
    """Raise ``ValueError`` when a prune/cleanup ``job`` targets a brokerage schema."""
    if is_brokerage_schema(name):
        raise ValueError(
            f"{job} refuses database {(name or '').strip().lower()!r}: brokerage "
            "schemas are durable and never pruned (PRD 15.4)"
        )
