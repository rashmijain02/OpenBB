"""Portfolio Manager reader over the effective canonical generations (#1574).

Reads ``openbb_portfolio`` DB-only (never the SnapTrade adapter, never a
broker) in ONE read-only consistent-snapshot transaction:

1. the **effective generation list** (``canonical_generations`` with
   ``effective_marker = 1``, resources ``positions`` and ``balances``) joined
   to its snapshot header: the accounts are known from generations, never
   inferred from position rows, so a zero-row generation is still an account;
2. the position rows of those generations (``compat_portfolio_positions``,
   #1569);
3. the ``cash`` component of the effective ``balances`` generations.

Rules (PRD 12.2 PM rows, FR-036, AT-11):

* **One generation per resource per account, never mixed.** A second
  effective generation, a position or balance row count that disagrees with
  its snapshot header, or a generation that changed between reads is refused
  (``cache_state`` ``conflict``), never summed.
* **Coverage is per account and loud.** ``complete_empty`` is a real zero (the
  account is present, no rows). ``partial`` / ``legacy_unverified`` (even with
  zero rows) makes the read ``partial``. No effective generation at all is
  ``miss``; an unreadable store is ``unavailable``; a generation dated after
  ``as_of`` is excluded and makes the read ``partial``.
* **Cash exactly once.** The effective ``balances`` ``cash`` component is
  folded in as one ``CASH`` row per account. A position row with
  ``counted_in_cash = 'yes'`` is already inside that balance and is left out
  of the sum. A cash-equivalent position still ``unresolved`` cannot be
  reconciled, so that account's cash coverage is ``unresolved`` (``partial``).
  This is the #1572 resolver rule (``import_wizard.account_value``): an
  ``unresolved`` position blocks unless ``cash_equivalent`` is explicitly false,
  and an unknown flag (NULL, as the legacy import writes it) blocks too, for
  every source. An investment account with no ``balances`` generation has
  cash coverage ``missing`` (``partial``), except a legacy-import account (below).
* **Legacy cash is a labelled source (#1613).** The legacy import publishes no
  ``balances`` generation: the legacy tables carry no cash balance, only sweep
  rows inside the CSV positions, and the importer role is INSERT-only so it
  cannot retire a previous generation. A ``csv_legacy`` account with no
  ``balances`` generation therefore reports cash coverage ``legacy_positions``:
  its cash is whatever sweep rows the CSV positions hold, counted once as
  holdings (never a separate ``CASH`` row, never added twice). The read is
  ``partial`` regardless of the completeness label (legacy cash is unverified).
* **Owner sweep classification (#1634).** In the same snapshot the reader
  reads the owner's ``sweep_classifications`` and the effective generations'
  ``unresolved`` rows (instrument and ``cash_equivalent``). A row whose
  instrument has a classification in force on the generation's market day
  takes its ``'yes'``/``'no'`` (the #1572 rule,
  ``account_value.sweep_rule_at``): a ``'yes'`` is left out beside a cash
  balance (counted once), and the account's cash coverage is ``unresolved``
  only while an unclassified cash-equivalent row remains. Coverage carries
  ``sweep_classified`` (a row count). When either read fails (table or grant
  not there yet) nothing is classified: fail closed, never a guess.
* **Currencies are never summed together.** More than one currency across the
  read gives ``mixed_currency``: no value is summed (all values unknown) and
  the read is blocking.
* **Unknown is not zero.** A value whose state is not ``value`` is ``None``.
* **Rollback label (#1640).** A generation in force while a newer one of the
  same chain exists was put back by an owner-approved rollback; its coverage
  entry says ``rolled_back`` (positions) / ``balances_rolled_back``.
* **Privacy.** Provenance is ``private_no_model`` and carries masked labels,
  generation numbers and completeness only, no amounts.
"""

from __future__ import annotations

import logging
import os
import re
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from typing import Any

from portfolio_utils import ai_privacy
from portfolio_utils.import_wizard.account_value import (
    SweepRule,
    market_day,
    sweep_rule_at,
)
from portfolio_utils.portfolio_db import freshness, sweep_classification

from .rollup import Position, mask_label

LOG = logging.getLogger("portfolio_utils.pm")

VIEW = "compat_portfolio_positions"
DEFAULT_STALE_AFTER = freshness.WARN_AFTER  # PRD 16: the shared rule (#1691)
PRIVATE_SOURCE = "openbb_portfolio"
ENABLE_ENV = "IMPORT_WIZARD_PM_CANONICAL"
OWNER_ENV = "PDP_READ_API_OWNER_ID"  # shared with the read API
CASH_SYMBOL = "CASH"
LEGACY_SOURCE = "csv_legacy"
LEGACY_CASH = "legacy_positions"  # cash coverage label of a legacy-import account
_BLOCKING = frozenset({"miss", "partial", "unavailable", "conflict", "mixed_currency"})
_PARTIAL = ("partial", "legacy_unverified")
_UUID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")

# S608: fixed text, every value is a %s parameter.
_GENERATIONS_SQL = (  # noqa: S608
    "SELECT g.account_id, g.resource, g.id, g.generation_no, s.source_kind, "
    "s.completeness, s.row_count, s.valid_as_of, s.observed_at, "
    "COALESCE(a.legacy_label, a.masked_label), "
    "(SELECT COUNT(*) FROM position_snapshots p WHERE p.owner_id = g.owner_id "
    "AND p.snapshot_id = g.snapshot_id "
    "AND (p.cash_equivalent IS NULL OR p.cash_equivalent = 1) "
    "AND p.counted_in_cash = 'unresolved'), "
    # #1640: a newer generation of the chain exists, so this one is in force
    # because of an owner-approved rollback (publishers never move back)
    "(SELECT COUNT(*) FROM canonical_generations n WHERE n.owner_id = g.owner_id "
    "AND n.account_id = g.account_id AND n.resource = g.resource "
    "AND n.generation_no > g.generation_no) "
    "FROM canonical_generations g JOIN account_snapshots s "
    "ON s.owner_id = g.owner_id AND s.id = g.snapshot_id "
    "JOIN accounts a ON a.owner_id = g.owner_id AND a.id = g.account_id "
    "WHERE g.owner_id = %s AND g.effective_marker = 1 "
    "AND g.resource IN ('positions', 'balances') AND a.lifecycle <> 'excluded'"
)
_POSITIONS_SQL = (
    "SELECT generation_id, symbol, current_value, current_value_state, "  # noqa: S608
    f"currency, counted_in_cash FROM {VIEW} WHERE owner_id = %s"
)
_BALANCES_SQL = (  # noqa: S608
    "SELECT g.id, b.currency, b.amount, b.amount_state, b.sign_convention "
    "FROM canonical_generations g JOIN balances b "
    "ON b.owner_id = g.owner_id AND b.snapshot_id = g.snapshot_id "
    "WHERE g.owner_id = %s AND g.effective_marker = 1 "
    "AND g.resource = 'balances' AND b.component = 'cash'"
)
_BALANCE_ROWS_SQL = (  # noqa: S608
    "SELECT g.id, COUNT(*) FROM canonical_generations g JOIN balances b "
    "ON b.owner_id = g.owner_id AND b.snapshot_id = g.snapshot_id "
    "WHERE g.owner_id = %s AND g.effective_marker = 1 "
    "AND g.resource = 'balances' GROUP BY g.id"
)
# #1634: optional (a missing table or grant is "no classification"): the
# unresolved rows of the effective positions generations, by instrument.
_SWEEP_ROWS_SQL = (  # noqa: S608
    "SELECT g.id, i.primary_symbol, p.instrument_id, p.cash_equivalent "
    "FROM canonical_generations g JOIN position_snapshots p "
    "ON p.owner_id = g.owner_id AND p.snapshot_id = g.snapshot_id "
    "JOIN instruments i ON i.owner_id = p.owner_id AND i.id = p.instrument_id "
    "WHERE g.owner_id = %s AND g.effective_marker = 1 "
    "AND g.resource = 'positions' AND p.counted_in_cash = 'unresolved'"
)
_OPTIONAL = (sweep_classification.RULES_SQL, _SWEEP_ROWS_SQL)


@dataclass(frozen=True)
class Provenance:
    """Source, as-of, coverage and cache state of one canonical read."""

    cache_state: str  # hit, stale, miss, partial, conflict, mixed_currency, ...
    source: str = PRIVATE_SOURCE
    as_of: str | None = None  # oldest generation date
    coverage: tuple[dict[str, Any], ...] = ()
    excluded_after_as_of: int = 0
    # #1692: the shared class (fresh/warn/escalate/unknown) of the oldest
    # retrieval read; None for a historical (as-of before today) read. A
    # generation with no observed time classifies ``unknown`` (#1729), so one
    # fresh account beside a never-synced one is ``unknown``, not ``fresh``.
    freshness: str | None = None

    @property
    def blocking(self) -> bool:
        """True when drift/rebalance must not present confident output."""
        return self.cache_state in _BLOCKING

    def as_dict(self) -> dict[str, Any]:
        """JSON-ready (masked labels, no amounts), private/no-model."""
        return {
            "source": self.source,
            "cache_state": self.cache_state,
            "as_of": self.as_of,
            "coverage": [dict(c) for c in self.coverage],
            "excluded_after_as_of": self.excluded_after_as_of,
            ai_privacy.CLASSIFICATION_KEY: ai_privacy.PRIVATE_NO_MODEL,
        }


@dataclass
class CanonicalRead:
    """Positions of the effective generations plus their provenance."""

    positions: list[Position] = field(default_factory=list)
    provenance: Provenance = field(default_factory=lambda: Provenance("miss"))
    # #1634: the owner's sweep classifications per account id, read in the
    # same snapshot (empty when unreadable: fail closed)
    sweep_rules: dict[str, tuple[SweepRule, ...]] = field(default_factory=dict)

    @property
    def positions_as_of(self) -> str | None:
        """Oldest generation date (the rollup's ``positions_as_of``)."""
        return self.provenance.as_of


_SEVERITY = {
    freshness.FRESH: 0,
    freshness.UNKNOWN: 1,
    freshness.WARN: 2,
    freshness.ESCALATE: 3,
}


def _worst(classes: list[str] | None) -> str | None:
    """Return the most severe shared class; ``unknown`` for an empty list."""
    if classes is None:
        return None
    return max(classes, key=_SEVERITY.__getitem__, default=freshness.UNKNOWN)


@dataclass
class _Gen:  # one effective generation of one resource of one account
    gen_id: str
    no: Any
    source: str
    completeness: str
    row_count: int
    day: str
    observed: datetime | None
    cash_unresolved: int
    rolled_back: bool = False


@dataclass
class _Account:
    label: str
    positions: _Gen | None = None
    balances: _Gen | None = None
    account_id: str = ""


class Conflict(Exception):
    """Two generations (or a changed generation) in one read."""


def _day(value: Any) -> str:
    """Return the market day (America/New_York) of a date or timestamp as text.

    A timestamp's day is taken in the owner's market timezone, as the #1572
    resolver does, so a 21:00 ET Nov 30 retrieval is a Nov 30 fact here too
    (#1573). A naive timestamp is UTC; a bare date is already a market day.
    """
    if isinstance(value, datetime):
        return market_day(value).isoformat()
    text = str(value).strip()
    if len(text) > 10:
        try:
            stamp = datetime.fromisoformat(text.replace("Z", "+00:00"))
        except ValueError:
            return text[:10]
        return market_day(stamp).isoformat()
    return text[:10]


def _instant(value: Any) -> datetime | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.replace(tzinfo=None)
    try:
        return datetime.fromisoformat(str(value).replace("Z", "")).replace(tzinfo=None)
    except ValueError:
        return None


def _value(raw: Any, state: Any) -> float | None:
    if state != "value" or raw is None:
        return None
    try:
        return float(str(raw))
    except ValueError:
        return None


class CanonicalPositions:
    """Reads the effective positions and cash generations of one owner."""

    def __init__(
        self,
        target: Any,
        owner_id: str,
        *,
        clock: Callable[[], datetime] | None = None,
        stale_after: timedelta = DEFAULT_STALE_AFTER,
    ) -> None:
        """``target``: ``connect()``/``cursor(conn)`` over ``openbb_portfolio``."""
        self._target = target
        self._owner = owner_id
        self._clock = clock or (lambda: datetime.now(timezone.utc).replace(tzinfo=None))
        self._stale_after = stale_after

    # -- store -----------------------------------------------------------------
    def _fetch(self, extra: tuple[str, ...] = ()) -> tuple[list, ...]:
        base = (_GENERATIONS_SQL, _POSITIONS_SQL, _BALANCES_SQL, _BALANCE_ROWS_SQL)
        return self._run((*base, *extra), _OPTIONAL)

    def query(self, sql: str) -> list:
        """Rows of one owner-scoped statement in its own read-only snapshot.

        Raises on any store error (the caller decides how to fail closed).
        """
        return self._run((sql,))[0]

    def _run(
        self, statements: tuple[str, ...], optional: tuple[str, ...] = ()
    ) -> tuple[Any, ...]:
        """Rows of each statement; an ``optional`` one that fails gives None."""
        conn = self._target.connect()
        try:
            cur = self._target.cursor(conn)
            if getattr(self._target, "dialect", "") == "mysql":
                cur.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ")
                cur.execute("START TRANSACTION WITH CONSISTENT SNAPSHOT, READ ONLY")
            out: list[Any] = []
            for sql in statements:
                cur.execute(sql, (self._owner,))
                out.append(list(cur.fetchall()))
            for sql in optional:
                try:
                    cur.execute(sql, (self._owner,))
                    out.append(list(cur.fetchall()))
                except Exception as exc:  # pylint: disable=broad-except
                    # expected until migrate_sweep_classification is applied
                    LOG.info("canonical optional read failed: %s", type(exc).__name__)
                    out.append(None)
            return tuple(out)
        finally:
            for action in ("rollback", "close"):
                try:
                    getattr(conn, action)()
                except Exception:  # pylint: disable=broad-except  # noqa: BLE001
                    LOG.debug("canonical reader cleanup failed")

    def read(self, as_of: str) -> CanonicalRead:
        """Effective generations dated <= ``as_of`` (see the module docstring)."""
        return self.read_with(as_of)[0]

    def read_with(
        self, as_of: str, extra: tuple[str, ...] = ()
    ) -> tuple[CanonicalRead, list[list]]:
        """:meth:`read` plus the rows of ``extra`` owner-scoped SQL, ONE snapshot.

        Each ``extra`` statement takes the owner id as its only ``%s`` and runs
        in the same read-only consistent-snapshot transaction as the generation
        list, so its rows describe exactly the generations the provenance covers
        (#1573: the advisor readers reuse this list and its coverage). The extra
        rows are ``[]`` unless the read is usable (not unavailable or conflict).
        """
        try:
            fetched = self._fetch(extra)
        except Exception as exc:  # pylint: disable=broad-except
            LOG.warning("canonical positions unavailable: %s", type(exc).__name__)
            return CanonicalRead(provenance=Provenance("unavailable")), []
        gens, rows, cash, bal_counts = fetched[:4]
        more = list(fetched[4 : 4 + len(extra)])
        rule_rows, sweep_rows = fetched[4 + len(extra) :]
        sweep = _SweepInput.load(rule_rows, sweep_rows)
        try:
            accounts = self._accounts(gens)
        except Conflict:
            LOG.warning("canonical read refused: mixed generations")
            return CanonicalRead(provenance=Provenance("conflict")), []
        if not accounts:
            return CanonicalRead(provenance=Provenance("miss")), more
        try:
            got = self._build(accounts, rows, cash, dict(bal_counts), as_of, sweep)
        except Conflict:
            LOG.warning("canonical read refused: generation changed")
            return CanonicalRead(provenance=Provenance("conflict")), []
        got.sweep_rules = sweep.rules
        return got, more

    @staticmethod
    def _accounts(gens: list[tuple]) -> dict[str, _Account]:
        accounts: dict[str, _Account] = {}
        for row in gens:
            acct, resource, gid, no, src, comp, count, valid, seen, label, cu = row[:11]
            newer = row[11] if len(row) > 11 else 0
            entry = accounts.setdefault(
                str(acct), _Account(str(label or ""), account_id=str(acct))
            )
            if getattr(entry, resource) is not None:
                raise Conflict  # two effective generations: never summed
            setattr(
                entry,
                resource,
                _Gen(
                    str(gid),
                    no,
                    str(src),
                    str(comp),
                    int(count or 0),
                    _day(valid),
                    _instant(seen),
                    int(cu or 0),
                    bool(int(newer or 0)),
                ),
            )
        return accounts

    def _build(  # pylint: disable=too-many-locals,too-many-arguments,too-many-positional-arguments
        self,
        accounts: dict[str, _Account],
        rows: list[tuple],
        cash: list[tuple],
        bal_counts: dict[Any, Any],
        as_of: str,
        sweep: _SweepInput | None = None,
    ) -> CanonicalRead:
        by_gen: dict[str, list[tuple]] = {}
        for row in rows:
            by_gen.setdefault(str(row[0]), []).append(row)
        cash_by_gen: dict[str, list[tuple]] = {}
        for row in cash:
            cash_by_gen.setdefault(str(row[0]), []).append(row)
        bound = _day(as_of)
        reference = self._clock()
        current = bound >= market_day(reference).isoformat()
        state = _Acc(sweep=sweep or _SweepInput())
        for acct in sorted(accounts.values(), key=lambda a: a.label):
            self._account(acct, by_gen, cash_by_gen, bal_counts, bound, state)
        if not state.covered:
            return CanonicalRead(
                provenance=Provenance("miss", excluded_after_as_of=state.excluded)
            )
        fresh = _worst(
            [
                freshness.classify(
                    seen,
                    reference,
                    warn_after=self._stale_after,
                    escalate_after=max(self._stale_after, freshness.ESCALATE_AFTER),
                )
                for seen in state.observed
            ]
            if current
            else None
        )
        stale = freshness.is_stale(fresh)
        if len(state.currencies) > 1:
            cache = "mixed_currency"
            positions = [
                Position(p.account, p.symbol, None, p.lots, p.as_of, p.source)
                for p in state.positions
            ]
        else:
            cache = (
                "partial"
                if state.partial or state.excluded
                else ("stale" if stale else "hit")
            )
            positions = state.positions
        state.coverage.sort(key=lambda c: c["account"])
        return CanonicalRead(
            positions,
            Provenance(
                cache,
                ",".join(sorted(state.sources)) or PRIVATE_SOURCE,
                min(state.days) if state.days else None,
                tuple(state.coverage),
                state.excluded,
                fresh,
            ),
        )

    # pylint: disable-next=too-many-arguments,too-many-positional-arguments
    def _account(self, acct, by_gen, cash_by_gen, bal_counts, bound, st) -> None:
        label = mask_label(acct.label) or ""
        entry: dict[str, Any] = {"account": label}
        pos, bal = acct.positions, acct.balances
        usable = []
        for gen in (pos, bal):
            if gen is None:
                continue
            if gen.day > bound:
                st.excluded += 1
                continue
            usable.append(gen)
            st.days.append(gen.day)
            st.sources.add(gen.source)
            st.observed.append(gen.observed)
            if gen.completeness in _PARTIAL:
                st.partial = True
        if pos is not None and pos in usable:
            entry |= {"generation_no": pos.no, "completeness": pos.completeness}
            if pos.rolled_back:
                entry["rolled_back"] = True  # #1640 owner rollback label
            mine = by_gen.get(pos.gen_id, [])
            if len(mine) != pos.row_count:
                raise Conflict  # header and rows disagree: a generation moved
        if bal is not None and bal in usable:
            entry |= {
                "balances_generation_no": bal.no,
                "balances_completeness": bal.completeness,
            }
            if bal.rolled_back:
                entry["balances_rolled_back"] = True
            if int(bal_counts.get(bal.gen_id, 0)) != bal.row_count:
                raise Conflict
        if not usable:
            return
        st.covered = True
        have_cash = bal is not None and bal in usable
        cash_rows = cash_by_gen.get(bal.gen_id, []) if have_cash else []
        sweep_in_cash = bool(cash_rows)  # rows counted_in_cash='yes' are inside it
        if pos is not None and pos in usable:
            mine = by_gen.get(pos.gen_id, [])
            classified, cleared = st.sweep.resolve(pos.gen_id, acct.account_id, pos.day)
            if cleared:
                entry["sweep_classified"] = cleared  # #1634 owner classification

            def counted(row: tuple) -> str:
                if row[5] == "unresolved":
                    return classified.get(str(row[1]), "unresolved")
                return str(row[5])

            skipped = [r for r in mine if counted(r) == "yes" and sweep_in_cash]
            kept = [r for r in mine if r not in skipped]
            st.currencies.update(str(r[4] or "XXX") for r in kept)
            st.positions += self._rows(label, pos.day, kept)
            if pos.cash_unresolved - cleared > 0 and sweep_in_cash:
                # #1572 resolver rule: a position that may be inside the cash
                # balance and is not explicitly non-cash makes the cash coverage
                # unresolved (loud, never double counted).
                entry["cash"] = "unresolved"
                st.partial = True
            elif not have_cash and pos.source == LEGACY_SOURCE:
                # #1613: legacy cash is the CSV sweep rows themselves, kept as
                # holdings above (counted once); the account stays unverified.
                entry["cash"] = LEGACY_CASH
                st.partial = True  # never rely on the completeness label alone
            elif not have_cash:
                entry["cash"] = "missing"  # AT-11: cash absent, not zero
                st.partial = True
        if have_cash:
            entry.setdefault("cash", "present" if cash_rows else "none")
            for _gid, ccy, amount, amount_state, sign in cash_rows:
                value = _value(amount, amount_state)
                if sign != "asset_positive":
                    value = None  # a cash balance is an asset; anything else unknown
                st.currencies.add(str(ccy or "XXX"))
                st.positions.append(
                    Position(
                        label, CASH_SYMBOL, value, 1, bal.day, PRIVATE_SOURCE, "ok"
                    )
                )
        st.coverage.append(entry)

    @staticmethod
    def _rows(label: str, day: str, rows: list[tuple]) -> list[Position]:
        agg: dict[str, list[Any]] = {}
        for row in rows:
            val = _value(row[2], row[3])
            slot = agg.setdefault(str(row[1]), [0.0, 0, False])
            slot[0] += val or 0.0
            slot[1] += 1
            slot[2] = slot[2] or val is None
        return [
            Position(
                label,
                sym,
                None if unknown else round(total, 2),
                n,
                day,
                PRIVATE_SOURCE,
            )
            for sym, (total, n, unknown) in sorted(agg.items())
        ]


@dataclass
class _SweepInput:  # #1634: owner classifications and the rows they may resolve
    rules: dict[str, tuple[SweepRule, ...]] = field(default_factory=dict)
    rows: dict[str, list[tuple]] = field(default_factory=dict)

    @classmethod
    def load(cls, rule_rows: list | None, sweep_rows: list | None) -> _SweepInput:
        """Parse both optional reads; either missing means no classification."""
        if not rule_rows or sweep_rows is None:
            return cls()
        rows: dict[str, list[tuple]] = {}
        for row in sweep_rows:
            rows.setdefault(str(row[0]), []).append(row)
        return cls(sweep_classification.rules_by_account(rule_rows), rows)

    def resolve(
        self, gen_id: str, account_id: str, day: str
    ) -> tuple[dict[str, str], int]:
        """Classified value per symbol, and the cash-equivalent rows it clears.

        A symbol is classified only when every unresolved row of it in the
        generation resolves to the same value (never a partial guess).
        """
        rules = self.rules.get(account_id, ())
        rows = self.rows.get(gen_id, [])
        if not rules or not rows:
            return {}, 0
        try:
            at = date.fromisoformat(day)
        except ValueError:
            return {}, 0
        values: dict[str, set[str | None]] = {}
        for _gid, sym, iid, _cash_eq in rows:
            values.setdefault(str(sym), set()).add(sweep_rule_at(rules, str(iid), at))
        classified = {
            sym: next(iter(v))
            for sym, v in values.items()
            if len(v) == 1 and None not in v
        }
        cleared = sum(
            1
            for _gid, sym, _iid, cash_eq in rows
            if str(sym) in classified and (cash_eq is None or int(cash_eq) == 1)
        )
        return classified, cleared  # type: ignore[return-value]


@dataclass
class _Acc:  # accumulator of one read
    positions: list[Position] = field(default_factory=list)
    coverage: list[dict[str, Any]] = field(default_factory=list)
    sources: set[str] = field(default_factory=set)
    days: list[str] = field(default_factory=list)
    observed: list[datetime | None] = field(default_factory=list)
    currencies: set[str] = field(default_factory=set)
    excluded: int = 0
    partial: bool = False
    covered: bool = False
    sweep: _SweepInput = field(default_factory=_SweepInput)


class CanonicalConfigError(ValueError):
    """The opt-in canonical PM source is enabled but not configured."""


def from_env(env: Mapping[str, str] | None = None) -> CanonicalPositions | None:
    """Build the opt-in source (``IMPORT_WIZARD_PM_CANONICAL``), or None when off.

    Connection settings are ``PDP_PORTFOLIO_DB_*`` only (no ``DB_*`` fallback)
    and the owner is ``PDP_READ_API_OWNER_ID``. Enabled but misconfigured
    raises :class:`CanonicalConfigError` (names only, never values).
    """
    env = os.environ if env is None else env
    if (env.get(ENABLE_ENV) or "").strip().lower() not in ("1", "true", "yes", "on"):
        return None
    from portfolio_utils.import_wizard.publish import (  # noqa: PLC0415
        SqlTarget,
    )
    from portfolio_utils.portfolio_db.read_api.settings import (  # noqa: PLC0415
        ReaderConfigError,
        ReaderSettings,
    )

    owner = (env.get(OWNER_ENV) or "").strip()
    if not _UUID.fullmatch(owner):
        raise CanonicalConfigError(f"{OWNER_ENV} is missing or not an id")
    try:
        settings = ReaderSettings.from_env(env)
    except ReaderConfigError as exc:
        raise CanonicalConfigError(str(exc)) from None
    return CanonicalPositions(SqlTarget("canonical", settings.connect, "mysql"), owner)


__all__ = [
    "CanonicalConfigError",
    "CanonicalPositions",
    "CanonicalRead",
    "Provenance",
    "from_env",
]
