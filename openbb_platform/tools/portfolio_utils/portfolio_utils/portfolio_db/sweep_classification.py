"""Owner-approved sweep classification (#1634): record and read.

A classification says that one instrument of one account is (``'yes'``) or is
not (``'no'``) already inside that account's cash balance from
``effective_from`` (a market day) on; ``'unresolved'`` withdraws an earlier one.
Rows are append-only (``migrate_sweep_classification``). The #1572 resolver
(:func:`portfolio_utils.import_wizard.account_value.resolve`, via the advisor
reader) and the PM canonical reader apply them with the same rule
(:func:`~portfolio_utils.import_wizard.account_value.sweep_rule_at`), so
``sweep_unresolved`` clears only for classified holdings.

Writer: :func:`record_classification` as ``pdp_owner_control``
(``PDP_PORTFOLIO_DB_*``), called only by the import wizard's owner route
behind the owner session + CSRF token. Dry run unless ``apply``. It refuses an
unknown or excluded account and an unknown instrument of the owner. It never
reads or writes an amount, a label or a symbol. Logs carry codes only.
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
import uuid
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from datetime import date, datetime, timezone
from typing import Any

from portfolio_utils.import_wizard.account_value import SWEEP_VALUES, SweepRule

from ._migrate import PORTFOLIO_DATABASE, REFUSED_DATABASES, default_connect

LOG = logging.getLogger("portfolio_utils.portfolio_db.sweep_classification")

ENV_PREFIX = "PDP_PORTFOLIO_DB_"
TABLE = "sweep_classifications"
CHANNEL = "owner_session"
_ID = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")

# Fixed text; every value is a %s parameter.
RULES_SQL = (
    "SELECT account_id, instrument_id, counted_in_cash, effective_from, "
    "decided_at FROM sweep_classifications WHERE owner_id = %s"
)
_ACCOUNT_SQL = "SELECT lifecycle FROM accounts WHERE owner_id = %s AND id = %s"
_INSTRUMENT_SQL = "SELECT id FROM instruments WHERE owner_id = %s AND id = %s"
_INSERT_SQL = (
    "INSERT INTO sweep_classifications (id, owner_id, account_id, instrument_id, "
    "counted_in_cash, effective_from, decided_by, channel, decision_sha256, "
    "decided_at) VALUES (%s, %s, %s, %s, %s, %s, 'owner', %s, %s, %s)"
)


class ClassificationRefused(Exception):
    """The classification cannot be recorded (``code`` is stable, no values)."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


@dataclass(frozen=True)
class ClassificationRequest:
    """One owner classification (ids only)."""

    owner_id: str
    account_id: str
    instrument_id: str
    counted_in_cash: str
    effective_from: date


@dataclass(frozen=True)
class ClassificationResult:
    """What was (or, on a dry run, would be) recorded."""

    id: str
    decision_sha256: str
    applied: bool


def validate(req: ClassificationRequest) -> None:
    """Refuse a malformed request before any database work."""
    for name in ("owner_id", "account_id", "instrument_id"):
        value = getattr(req, name)
        if not isinstance(value, str) or not _ID.fullmatch(value):
            raise ClassificationRefused(f"invalid_{name}")
    if req.counted_in_cash not in SWEEP_VALUES:
        raise ClassificationRefused("invalid_counted_in_cash")
    if not isinstance(req.effective_from, date) or isinstance(
        req.effective_from, datetime
    ):
        raise ClassificationRefused("invalid_effective_from")


def decision_sha256(req: ClassificationRequest, rid: str, decided_at: datetime) -> str:
    """SHA-256 over every recorded field (ids, value, dates, channel)."""
    doc = {
        "id": rid,
        "owner_id": req.owner_id,
        "account_id": req.account_id,
        "instrument_id": req.instrument_id,
        "counted_in_cash": req.counted_in_cash,
        "effective_from": req.effective_from.isoformat(),
        "decided_by": "owner",
        "channel": CHANNEL,
        "decided_at": decided_at.isoformat(),
    }
    raw = json.dumps(doc, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _now() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


def record_classification(  # pylint: disable=too-many-arguments
    conn: Any,
    req: ClassificationRequest,
    *,
    apply: bool = False,
    clock: Callable[[], datetime] = _now,
    database: str = PORTFOLIO_DATABASE,
) -> ClassificationResult:
    """Check and (``apply``) append one classification in one transaction."""
    validate(req)
    if database in REFUSED_DATABASES - {PORTFOLIO_DATABASE}:
        raise ClassificationRefused("database_refused")
    cur = conn.cursor()
    try:
        cur.execute("SELECT DATABASE()")
        row = cur.fetchone()
        if not row or row[0] != database:
            raise ClassificationRefused("database_mismatch")
        cur.execute(_ACCOUNT_SQL, (req.owner_id, req.account_id))
        acct = cur.fetchone()
        if acct is None:
            raise ClassificationRefused("account_not_found")
        if str(acct[0]) == "excluded":
            raise ClassificationRefused("account_excluded")
        cur.execute(_INSTRUMENT_SQL, (req.owner_id, req.instrument_id))
        if cur.fetchone() is None:
            raise ClassificationRefused("instrument_not_found")
        rid = str(uuid.uuid4())
        decided_at = clock()
        sha = decision_sha256(req, rid, decided_at)
        if not apply:
            conn.rollback()
            return ClassificationResult(rid, sha, False)
        cur.execute(
            _INSERT_SQL,
            (
                rid,
                req.owner_id,
                req.account_id,
                req.instrument_id,
                req.counted_in_cash,
                req.effective_from,
                CHANNEL,
                sha,
                decided_at,
            ),
        )
        conn.commit()
        LOG.info("sweep classification recorded (%s)", req.counted_in_cash)
        return ClassificationResult(rid, sha, True)
    except BaseException:
        try:
            conn.rollback()
        except Exception:  # pylint: disable=broad-except  # noqa: BLE001
            LOG.debug("sweep classification rollback failed")
        raise
    finally:
        cur.close()


def _date(value: Any) -> date | None:
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    try:
        return date.fromisoformat(str(value)[:10])
    except ValueError:
        return None


def _stamp(value: Any) -> datetime | None:
    if value is None or isinstance(value, datetime):
        return value
    try:
        return datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None


def rules_by_account(rows: Iterable[tuple]) -> dict[str, tuple[SweepRule, ...]]:
    """Parse :data:`RULES_SQL` rows; a row that does not parse is skipped.

    Skipping is fail-closed: a holding without a usable rule stays unresolved.
    """
    out: dict[str, list[SweepRule]] = {}
    for acct, inst, counted, start, decided in rows:
        day = _date(start)
        if day is None or str(counted) not in SWEEP_VALUES:
            LOG.warning("sweep classification row skipped: unreadable")
            continue
        out.setdefault(str(acct), []).append(
            SweepRule(str(inst), str(counted), day, _stamp(decided))
        )
    return {k: tuple(v) for k, v in out.items()}


class MySqlSweepClassificationStore:  # pylint: disable=too-few-public-methods
    """Owner store over ``openbb_portfolio`` as ``pdp_owner_control``."""

    def __init__(
        self,
        connect: Callable[[], Any] | None = None,
        database: str = PORTFOLIO_DATABASE,
    ) -> None:
        """``connect`` is injectable for tests (default ``PDP_PORTFOLIO_DB_*``)."""
        self.database = database
        self._connect = connect or (lambda: default_connect(database, ENV_PREFIX))

    def record(
        self, req: ClassificationRequest, *, apply: bool
    ) -> ClassificationResult:
        """See :func:`record_classification`."""
        conn = self._connect()
        autocommit = getattr(conn, "autocommit", None)
        if callable(autocommit):
            autocommit(False)
        try:
            return record_classification(conn, req, apply=apply, database=self.database)
        finally:
            conn.close()


__all__ = [
    "ClassificationRefused",
    "ClassificationRequest",
    "ClassificationResult",
    "MySqlSweepClassificationStore",
    "RULES_SQL",
    "record_classification",
    "rules_by_account",
    "validate",
]
