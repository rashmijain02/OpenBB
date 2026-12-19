"""Advisor readers over the effective canonical generations (#1573, FS-032).

**Canonical by default (#1692).** ``IMPORT_WIZARD_ADVISOR_CANONICAL`` (same
``PDP_PORTFOLIO_DB_*`` / ``PDP_READ_API_OWNER_ID`` settings as the PM reader
and the canonical read API, read as the restricted ``pdp_reader``):

* unset or ``auto`` (the default): canonical whenever any of those settings is
  present. Present but incomplete is a 503 (names only), never a fallback.
  None present: the legacy register answers, **labelled** ``cache_state``
  ``not_configured`` with the warning ``canonical_not_configured`` and the
  shared status message, so the widget says it is not on canonical data;
* ``1``/``true``/``on``: canonical required (missing settings are a 503);
* ``0``/``false``/``off``/``legacy``: the documented legacy fallback. Every
  advisor route answers exactly as before #1573, byte for byte.

Canonical, the advisor readers ``adv_ov_kpis``, ``adv_ov_networth``,
``adv_ov_coverage`` and ``adv_acct_kpis`` (PRD 12.2 Advisor rows, FR-036,
FR-049, US-04, SC-004):

* read the **accepted generations only**, through the PM reader's generation
  list and coverage (:meth:`CanonicalPositions.read_with`, one consistent
  snapshot): never the SnapTrade adapter, never a broker;
* feed the effective ``balances`` and ``positions`` generations to the #1572
  resolver as ``broker=`` facts, keyed by the account's approved
  ``legacy_label`` (the register label). An account without an approved label
  is **not** valued (counted once, never beside a register line) and is counted
  as ``unmapped`` in coverage. A ``partial`` or ``legacy_unverified``
  generation is never valued as if complete;
* hand the owner's sweep classifications (#1634), read in the same snapshot
  by the PM reader, to the resolver per account, so ``sweep_unresolved``
  clears only for classified holdings;
* give both resources of one snapshot the snapshot's ``source_ref`` as the
  retrieval batch, for every source kind: a CSV import that carries balances
  values through the components path instead of being blocked as
  ``mixed_as_of``;
* carry source, as-of, coverage, ``cache_state`` and ``private_no_model`` on
  every payload (rows, figure, markdown), so exports keep the lineage and the
  advisor agent excludes the values (PRD 15.3). An as-of before the first
  accepted snapshot is ``no_historical_snapshot``, never today's holdings;
* :func:`ai_context` is the only AI-facing projection: status and coverage
  counts, no labels, no amounts (#1692 adds nothing to it);
* carry the shared freshness class (#1691, :mod:`portfolio_db.freshness`) and
  the canonical read API's ``warnings[]`` codes (``rolled_back``,
  ``incomplete_generation``, ``legacy_unverified``, ``stale``,
  ``stale_escalated``, plus ``unmapped_accounts``), and one status message per
  empty state (:func:`status_message`: miss, verified-empty, unsupported, not
  configured, ...).

Precedence comes from the owner's ``source_precedence`` rows (configuration
only; ``pdp_reader`` holds SELECT on it, emitted by ``migrate_publication``).
No rule for an account/resource/day is the PRD 11.3 default (one family needs
no choice; CSV before cutover). An unreadable table or two rules covering one
day is :class:`~.networth.PrecedenceUnresolved`: with more than one source
family present the account is blocked (``source_precedence_unresolved``),
never silently valued from the CSV default.
"""

from __future__ import annotations

import logging
import os
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import date, datetime, timezone
from decimal import Decimal, InvalidOperation
from typing import Any

from portfolio_utils import ai_privacy
from portfolio_utils.pm import canonical as pm_canonical
from portfolio_utils.portfolio_db import freshness
from portfolio_utils.portfolio_db.read_api.settings import (
    ENV_PREFIX,
    SETTING_NAMES,
    TLS_CA_SETTING,
    TLS_SETTING,
)
from portfolio_utils.snaptrade_normalize.types import Amount, FieldState

from . import account_value
from .networth import AccountSources, PrecedenceLookup, PrecedenceUnresolved

LOG = logging.getLogger("portfolio_utils.import_wizard")

ENABLE_ENV = "IMPORT_WIZARD_ADVISOR_CANONICAL"
MODE_AUTO, MODE_ON, MODE_LEGACY = "auto", "on", "legacy"
_ON = frozenset({"1", "true", "yes", "on"})
_LEGACY = frozenset({"0", "false", "no", "off", "legacy"})
#: Settings whose presence turns the default (``auto``) mode canonical.
CONFIG_ENVS = (
    pm_canonical.OWNER_ENV,
    *(ENV_PREFIX + n for n in (*SETTING_NAMES, TLS_SETTING, TLS_CA_SETTING)),
)
#: ``cache_state`` of the labelled legacy fallback (no canonical settings).
NOT_CONFIGURED = "not_configured"
#: One status message per empty or refused state (#1692); served states
#: (hit, stale, partial) have none.
STATUS_MESSAGES = {
    "miss": "No accepted canonical data yet.",
    "verified-empty": "Verified empty: the source reported no rows.",
    "unsupported": "Not supported for this account kind.",
    NOT_CONFIGURED: "Canonical source not configured: showing the legacy register.",
    "no_historical_snapshot": "No accepted snapshot on or before this date.",
    "unavailable": "Canonical store unavailable: no values shown from it.",
    "conflict": "Canonical data changed during the read: refused, try again.",
    "mixed_currency": "More than one currency: totals are not summed.",
}
_WARNING_TEXT = {
    "rolled_back": "owner rollback: an earlier accepted generation is in force",
    "incomplete_generation": "a generation is partial and is not valued",
    "legacy_unverified": "legacy import, unverified",
    "unmapped_accounts": "accounts without an approved mapping are not valued",
    "canonical_not_configured": "canonical source not configured; legacy register",
}
SOURCE = pm_canonical.PRIVATE_SOURCE
NO_HISTORICAL_SNAPSHOT = "no_historical_snapshot"
#: Advisor widgets served from canonical facts when the flag is on.
WIDGET_IDS = ("adv_ov_kpis", "adv_ov_networth", "adv_ov_coverage", "adv_acct_kpis")
_UNVERIFIED = frozenset({"partial", "legacy_unverified"})
#: The AI/sidebar projection (:func:`ai_context`); the advisor agent's
#: ``privacy.status_summary`` allowlists exactly these (a test keeps them equal).
AI_CONTEXT_KEYS = frozenset({"canonical_state", "as_of", "account_counts"})
AI_COUNT_KEYS = frozenset({"covered", "partial", "unmapped", "unverified_generations"})
AI_STATES = frozenset(
    {
        "hit",
        "stale",
        "miss",
        "partial",
        "unavailable",
        "conflict",
        "mixed_currency",
        NO_HISTORICAL_SNAPSHOT,
        "unknown",
    }
)

# S608: fixed text, the owner id is the only %s parameter.
_FACT_GENERATIONS_SQL = (  # noqa: S608
    "SELECT g.id, g.account_id, g.resource, s.source_kind, s.completeness, "
    "s.valid_as_of, s.source_ref, a.legacy_label "
    "FROM canonical_generations g JOIN account_snapshots s "
    "ON s.owner_id = g.owner_id AND s.id = g.snapshot_id "
    "JOIN accounts a ON a.owner_id = g.owner_id AND a.id = g.account_id "
    "WHERE g.owner_id = %s AND g.effective_marker = 1 AND g.resource IN ('positions', 'balances') "
    "AND a.lifecycle <> 'excluded'"
)
_FACT_BALANCES_SQL = (  # noqa: S608
    "SELECT g.id, b.component, b.currency, b.amount, b.amount_state, "
    "b.sign_convention FROM canonical_generations g JOIN balances b "
    "ON b.owner_id = g.owner_id AND b.snapshot_id = g.snapshot_id "
    "WHERE g.owner_id = %s AND g.effective_marker = 1 AND g.resource = 'balances'"
)
_FACT_HOLDINGS_SQL = (  # noqa: S608
    "SELECT g.id, p.instrument_id, p.currency, p.market_value, "
    "p.market_value_state, p.cash_equivalent, p.counted_in_cash "
    "FROM canonical_generations g JOIN position_snapshots p "
    "ON p.owner_id = g.owner_id AND p.snapshot_id = g.snapshot_id "
    "WHERE g.owner_id = %s AND g.effective_marker = 1 AND g.resource = 'positions'"
)
_EXTRA = (_FACT_GENERATIONS_SQL, _FACT_BALANCES_SQL, _FACT_HOLDINGS_SQL)
_PRECEDENCE_SQL = (
    "SELECT account_id, resource, preferred_source_kind, effective_from, "
    "effective_to FROM source_precedence WHERE owner_id = %s"
)


@dataclass(frozen=True)
class _Rule:
    preferred_source: str


class StoredPrecedence:
    """The owner's ``source_precedence`` rows as a precedence lookup (#1573).

    ``rows`` of ``None`` means the table could not be read: every lookup then
    raises :class:`PrecedenceUnresolved` (fail closed, never the CSV default).
    """

    def __init__(self, rows: list[tuple] | None) -> None:
        """Keep the rows (``account_id, resource, kind, from, to``)."""
        self._rows = rows

    @property
    def readable(self) -> bool:
        """Return True when the table was read."""
        return self._rows is not None

    def lookup(self, account_id: str, resource: str, day: date) -> _Rule | None:
        """Return the rule in force on ``day`` (market days), or None."""
        if self._rows is None:
            raise PrecedenceUnresolved("source precedence unreadable")
        hits = []
        for acct, res, kind, start, end in self._rows:
            if str(acct) != account_id or str(res) != resource:
                continue
            begin, stop = _as_of(start), _as_of(end) if end is not None else None
            if begin is None or account_value.market_day(begin) > day:
                continue
            if stop is not None and day >= account_value.market_day(stop):
                continue
            hits.append(str(kind))
        if not hits:
            return None
        family = account_value.SOURCE_FAMILY.get(hits[0])
        if len(hits) > 1 or family is None:
            raise PrecedenceUnresolved("source precedence ambiguous")
        return _Rule(family)


@dataclass
class AdvisorRead:
    """Accepted facts per register label plus the read's lineage."""

    broker: dict[str, AccountSources] = field(default_factory=dict)
    provenance: pm_canonical.Provenance = field(
        default_factory=lambda: pm_canonical.Provenance("miss")
    )
    unmapped: int = 0  # accounts with no approved register label (not valued)
    unverified: int = 0  # partial / legacy_unverified generations (not valued)
    # legacy-import generations (csv_legacy, legacy_unverified) per register
    # label. They stay in ``uncovered["unverified"]`` (fail closed); networth
    # relieves them where the register values the line (``register_backed``)
    register_backed: dict[str, int] = field(default_factory=dict)
    # the valued generations dated on or before the as-of (#1624): the lineage
    # an export approval records; opaque ids, no amounts
    generation_ids: tuple[str, ...] = ()

    @property
    def cache_state(self) -> str:
        """The read's state; before the first accepted snapshot it says so."""
        prov = self.provenance
        if prov.cache_state == "miss" and prov.excluded_after_as_of:
            return NO_HISTORICAL_SNAPSHOT
        return prov.cache_state

    @property
    def freshness(self) -> str | None:
        """The shared class of the read (None for a historical read)."""
        return self.provenance.freshness

    @property
    def warnings(self) -> list[dict[str, str]]:
        """The read API's ``warnings[]`` (``{code, message}``) for this read."""
        cov = self.provenance.coverage
        found: list[str] = []
        if any(c.get("rolled_back") or c.get("balances_rolled_back") for c in cov):
            found.append("rolled_back")
        states = {
            c.get(k) for c in cov for k in ("completeness", "balances_completeness")
        }
        if "partial" in states:
            found.append("incomplete_generation")
        if "legacy_unverified" in states or self.register_backed:
            found.append("legacy_unverified")
        if self.unmapped:
            found.append("unmapped_accounts")
        out = [{"code": c, "message": _WARNING_TEXT[c]} for c in found]
        out += freshness.stale_warnings(
            self.freshness or freshness.UNKNOWN, subject="accepted generation"
        )
        return out

    @property
    def uncovered(self) -> dict[str, int]:
        """Accepted accounts not handed to the resolver, by reason (counts)."""
        backed = sum(self.register_backed.values())
        found = {"unmapped": self.unmapped, "unverified": self.unverified + backed}
        return {k: v for k, v in found.items() if v}

    def lineage(self) -> dict[str, Any]:
        """Source, as-of, coverage and cache state (masked labels, no amounts)."""
        return {
            "source": self.provenance.source,
            "as_of": self.provenance.as_of,
            "cache_state": self.cache_state,
            "coverage": [dict(c) for c in self.provenance.coverage],
            "unmapped_accounts": self.unmapped,
            "unverified_generations": self.unverified,
            "register_backed_generations": sum(self.register_backed.values()),
            "generation_ids": list(self.generation_ids),
            "freshness": self.freshness,
            "warnings": self.warnings,
            "state_message": status_message(self.cache_state),
            ai_privacy.CLASSIFICATION_KEY: ai_privacy.PRIVATE_NO_MODEL,
        }


def _amount(raw: Any, state: Any) -> Amount:
    """Convert canonical ``(value, *_state)`` to an Amount; unknown is never zero."""
    try:
        kind = FieldState(str(state))
    except ValueError:
        return Amount(FieldState.UNSUPPORTED, None)
    if kind is not FieldState.VALUE:
        return Amount(kind, None)
    try:
        value = Decimal(str(raw))
    except (InvalidOperation, ValueError):
        return Amount(FieldState.UNSUPPORTED, None)
    if raw is None or not value.is_finite():
        return Amount(FieldState.UNSUPPORTED, None)
    return Amount(FieldState.VALUE, value)


def _as_of(value: Any) -> date | datetime | None:
    """Parse a snapshot ``valid_as_of``: a UTC instant, or a bare date kept a date."""
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=timezone.utc)
    if isinstance(value, date):
        return value
    text = str(value or "").strip()
    if len(text) == 10:
        try:
            return date.fromisoformat(text)
        except ValueError:
            return None
    try:
        stamp = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    return stamp if stamp.tzinfo else stamp.replace(tzinfo=timezone.utc)


def _cash_equivalent(raw: Any) -> bool | None:
    return None if raw is None else bool(int(raw))


@dataclass
class _Gen:
    account: str
    resource: str
    kind: str
    as_of: date | datetime
    batch: str
    label: str


class AdvisorCanonical:
    """Builds ``broker=`` facts and lineage from the effective generations."""

    def __init__(
        self,
        source: pm_canonical.CanonicalPositions,
        precedence: PrecedenceLookup | None = None,
    ) -> None:
        """``source``: the PM canonical reader over ``openbb_portfolio``."""
        self._source = source
        self._precedence = precedence

    def read(self, as_of: date) -> AdvisorRead:
        """Return accepted facts and lineage (generations after ``as_of`` dropped)."""
        got, extra = self._source.read_with(as_of.isoformat(), _EXTRA)
        out = AdvisorRead(provenance=got.provenance)
        if got.provenance.cache_state in ("unavailable", "conflict") or not extra:
            return out
        gens_rows, balance_rows, holding_rows = extra
        precedence = self._precedence or self._stored_precedence()
        gens: dict[str, _Gen] = {}
        for gid, acct, resource, kind, comp, valid, ref, label in gens_rows:
            if not label:
                continue
            stamp = _as_of(valid)
            if (
                str(comp) == "legacy_unverified"
                and str(kind) == pm_canonical.LEGACY_SOURCE
                and stamp is not None
            ):
                out.register_backed[str(label)] = (
                    out.register_backed.get(str(label), 0) + 1
                )
                continue
            if str(comp) in _UNVERIFIED or stamp is None:
                out.unverified += 1
                continue
            gens[str(gid)] = _Gen(
                str(acct), str(resource), str(kind), stamp, str(ref or ""), str(label)
            )
        out.unmapped = len({str(r[1]) for r in gens_rows if not r[7]})
        balances: dict[str, list[account_value.BalanceFact]] = {}
        for gid, comp, ccy, raw, state, sign in balance_rows:
            balances.setdefault(str(gid), []).append(
                account_value.BalanceFact(
                    str(comp), str(ccy), _amount(raw, state), str(sign)
                )
            )
        holdings: dict[str, list[account_value.HoldingFact]] = {}
        for gid, iid, ccy, raw, state, cash_eq, counted in holding_rows:
            holdings.setdefault(str(gid), []).append(
                account_value.HoldingFact(
                    str(iid),
                    str(ccy),
                    _amount(raw, state),
                    _cash_equivalent(cash_eq),
                    str(counted),
                )
            )
        out.broker = self._facts(gens, balances, holdings, precedence, got.sweep_rules)
        out.generation_ids = tuple(
            sorted(
                gid
                for gid, g in gens.items()
                if account_value.market_day(g.as_of) <= as_of
            )
        )
        LOG.info(
            "advisor canonical: %d account(s), %d unmapped, %d unverified, %s",
            len(out.broker),
            out.unmapped,
            out.unverified,
            out.cache_state,
        )
        return out

    def _stored_precedence(self) -> StoredPrecedence:
        try:
            return StoredPrecedence(list(self._source.query(_PRECEDENCE_SQL)))
        except Exception as exc:  # pylint: disable=broad-except
            LOG.warning(
                "advisor canonical: precedence unreadable (%s)", type(exc).__name__
            )
            return StoredPrecedence(None)

    @staticmethod
    def _facts(
        gens: dict[str, _Gen],
        balances: dict[str, list[account_value.BalanceFact]],
        holdings: dict[str, list[account_value.HoldingFact]],
        precedence: PrecedenceLookup,
        sweep: Mapping[str, tuple[account_value.SweepRule, ...]] | None = None,
    ) -> dict[str, AccountSources]:
        """One :class:`SourceFacts` per account and source kind."""
        grouped: dict[tuple[str, str], dict[str, Any]] = {}
        labels: dict[str, str] = {}
        for gid, g in gens.items():
            labels[g.account] = g.label
            slot = grouped.setdefault((g.account, g.kind), {"source_kind": g.kind})
            if g.resource == "balances":
                slot["balances_as_of"] = g.as_of
                slot["balances"] = tuple(balances.get(gid, ()))
                slot["balances_batch"] = g.batch or None
            else:
                slot["holdings_as_of"] = g.as_of
                slot["holdings"] = tuple(holdings.get(gid, ()))
                slot["holdings_batch"] = g.batch or None
        facts: dict[str, list[account_value.SourceFacts]] = {}
        for (acct, _kind), kw in sorted(grouped.items()):
            facts.setdefault(acct, []).append(account_value.SourceFacts(**kw))
        return {
            labels[acct]: AccountSources(
                acct, tuple(found), precedence, (sweep or {}).get(acct, ())
            )
            for acct, found in facts.items()
        }


def mode(env: Mapping[str, str] | None = None) -> str:
    """Return ``auto`` (unset, the default), ``on`` or ``legacy``.

    An unrecognised value is ``on``: fail closed (503 if not configured),
    never a silent legacy answer.
    """
    env = os.environ if env is None else env
    value = (env.get(ENABLE_ENV) or "").strip().lower()
    if value in ("", MODE_AUTO):
        return MODE_AUTO
    return MODE_LEGACY if value in _LEGACY else MODE_ON


def configured(env: Mapping[str, str] | None = None) -> bool:
    """Return True when any canonical setting is present (names only)."""
    env = os.environ if env is None else env
    return any((env.get(name) or "").strip() for name in CONFIG_ENVS)


def enabled(env: Mapping[str, str] | None = None) -> bool:
    """Return True when the advisor readers serve canonical facts (#1692)."""
    env = os.environ if env is None else env
    found = mode(env)
    return found == MODE_ON or (found == MODE_AUTO and configured(env))


def fallback_state(env: Mapping[str, str] | None = None) -> str | None:
    """``not_configured`` for the labelled default fallback, else None.

    None also for the explicit ``legacy`` mode (answers byte for byte) and
    whenever canonical is in force.
    """
    env = os.environ if env is None else env
    return NOT_CONFIGURED if mode(env) == MODE_AUTO and not configured(env) else None


def status_message(cache_state: str | None) -> str | None:
    """Return the empty-state message for a ``cache_state`` (None when served)."""
    return STATUS_MESSAGES.get(str(cache_state)) if cache_state else None


def from_env(env: Mapping[str, str] | None = None) -> AdvisorCanonical | None:
    """Return the advisor source, or None when it is not in force (#1692).

    Enabled but misconfigured raises
    :class:`~portfolio_utils.pm.canonical.CanonicalConfigError` (names only).
    """
    env = os.environ if env is None else env
    if not enabled(env):
        return None
    source = pm_canonical.from_env({**env, pm_canonical.ENABLE_ENV: "1"})
    assert source is not None  # noqa: S101  # enabled above
    return AdvisorCanonical(source)


# -- payload lineage -------------------------------------------------------------------
def _codes(warnings: list[dict[str, str]]) -> str:
    return ", ".join(w["code"] for w in warnings)


def _row_lineage(read: AdvisorRead) -> dict[str, Any]:
    out = {
        "source": read.provenance.source,
        "as_of": read.provenance.as_of,
        "cache_state": read.cache_state,
        "freshness": read.freshness,
        "warnings": _codes(read.warnings),
        ai_privacy.CLASSIFICATION_KEY: ai_privacy.PRIVATE_NO_MODEL,
    }
    message = status_message(read.cache_state)
    if message:
        out["state_message"] = message
    return out


def label_rows(rows: list[dict[str, Any]], read: AdvisorRead) -> list[dict[str, Any]]:
    """Stamp each row with source/as-of/cache state; the first carries coverage."""
    out = [{**row, **_row_lineage(read)} for row in rows]
    if out:
        out[0]["provenance"] = read.lineage()
    return out


def label_figure(figure: dict[str, Any], read: AdvisorRead) -> dict[str, Any]:
    """Return a chart payload with its lineage (private/no-model)."""
    return {**figure, **_row_lineage(read), "provenance": read.lineage()}


def label_markdown(text: str, read: AdvisorRead) -> str:
    """Return markdown with the classification marker and a lineage footer."""
    lines = [
        ai_privacy.TEXT_MARKER,
        text,
        "",
        f"**Connected source:** {read.provenance.source} · "
        f"**As of:** {read.provenance.as_of or 'unknown'} · "
        f"**State:** {read.cache_state} · "
        f"**Freshness:** {read.freshness or 'n/a'}",
    ]
    message = status_message(read.cache_state)
    if message:
        lines.append(f"- {message}")
    for warning in read.warnings:
        lines.append(f"- Warning ({warning['code']}): {warning['message']}")
    for c in read.provenance.coverage:
        parts = [f"{k}: {v}" for k, v in sorted(c.items()) if k != "account"]
        lines.append(f"- {c.get('account', '')}: " + ", ".join(parts))
    if read.unmapped:
        lines.append(f"- {read.unmapped} account(s) without an approved mapping")
    if read.unverified:
        lines.append(f"- {read.unverified} unverified generation(s) not valued")
    backed = sum(read.register_backed.values())
    if backed:
        lines.append(
            f"- {backed} legacy-import generation(s) not valued here: the CSV "
            "register values those accounts, or they count as unverified"
        )
    return "\n".join(lines)


# -- labelled legacy fallback (#1692) ---------------------------------------------------
def _fallback(env: Mapping[str, str] | None) -> dict[str, Any] | None:
    state = fallback_state(env)
    if state is None:
        return None
    return {
        "cache_state": state,
        "warnings": "canonical_not_configured",
        "state_message": status_message(state),
    }


def fallback_rows(
    rows: list[dict[str, Any]], env: Mapping[str, str] | None = None
) -> list[dict[str, Any]]:
    """Label legacy rows ``not_configured`` (default mode only; else unchanged).

    Not stamped ``private_no_model``: these are the legacy register's rows,
    exactly as before, with the state the widget shows beside them.
    """
    label = _fallback(env)
    return rows if label is None else [{**row, **label} for row in rows]


def fallback_figure(
    figure: dict[str, Any], env: Mapping[str, str] | None = None
) -> dict[str, Any]:
    """Label a legacy chart payload ``not_configured`` (default mode only)."""
    label = _fallback(env)
    return figure if label is None else {**figure, **label}


def fallback_markdown(text: str, env: Mapping[str, str] | None = None) -> str:
    """Append the not-configured state to legacy markdown (default mode only)."""
    label = _fallback(env)
    if label is None:
        return text
    return f"{text}\n\n**Source:** legacy register · {label['state_message']}"


def ai_context(read: AdvisorRead) -> dict[str, Any]:
    """Project the read for AI/sidebar: status and coverage counts, never values.

    No labels, no amounts, no symbols, no account numbers (PRD 15.3 item 5).
    """
    cov = read.provenance.coverage
    partial = sum(
        1
        for c in cov
        if c.get("completeness") in _UNVERIFIED
        or c.get("cash") in ("missing", "unresolved")
    )
    state = read.cache_state
    return {
        "canonical_state": state if state in AI_STATES else "unknown",
        "as_of": read.provenance.as_of,
        "account_counts": {
            "covered": len(cov),
            "partial": partial,
            "unmapped": read.unmapped,
            # legacy-import generations are not valued from canonical either
            "unverified_generations": read.unverified
            + sum(read.register_backed.values()),
        },
    }


__all__ = [
    "CONFIG_ENVS",
    "ENABLE_ENV",
    "MODE_AUTO",
    "MODE_LEGACY",
    "MODE_ON",
    "NOT_CONFIGURED",
    "NO_HISTORICAL_SNAPSHOT",
    "STATUS_MESSAGES",
    "WIDGET_IDS",
    "AdvisorCanonical",
    "AdvisorRead",
    "StoredPrecedence",
    "ai_context",
    "configured",
    "enabled",
    "fallback_figure",
    "fallback_markdown",
    "fallback_rows",
    "fallback_state",
    "from_env",
    "label_figure",
    "label_markdown",
    "label_rows",
    "mode",
    "status_message",
]
