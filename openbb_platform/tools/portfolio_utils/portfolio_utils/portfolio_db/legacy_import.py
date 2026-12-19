"""Legacy CSV facts -> ``openbb_portfolio`` source import (FS-012b, #1553).

Reads four legacy tables (``Portfolio_Positions``, ``account_activity``,
``open_lots``, ``realized_lots``) with SELECT only and maps them into the canonical
tables as ``csv_legacy``-sourced, ``legacy_unverified`` facts
(``specs/gh-1540-m1-offline-contract/data-model.md`` section 4). The legacy tables
stay the single writable copy and are never touched.

DRY RUN is the default: it reads the legacy side only (a read-only session), maps
every row in memory and prints COUNTS (rows read, rows eligible, rejects by reason,
legacy-default zero counts). It never connects to the canonical database and never
prints a row value, label, symbol or id. ``--apply`` is the owner's FS-026 gate; it
additionally needs ``--yes`` or a typed confirmation of the target database name.

Rules honoured:

* Decimals are passed through exactly (``Decimal``, never ``float``). A value that
  does not fit the canonical column (precision or scale) is rejected, never rounded.
* Legacy ``NULL`` ("not given") imports as state ``absent``. A legacy value is state
  ``value``, including zero. The legacy ``NOT NULL DEFAULT 0`` columns cannot tell a
  real zero from an unknown; zeros are imported as ``value`` 0 and counted in the
  report and in the receipt (``zero_default_<column>``) for the G2 review.
* A currency the legacy table does not carry is ``XXX`` (never ``USD``).
* Account labels are masked through ``import_wizard.masking.mask_label`` (at most
  four numerals): the canonical database never holds a longer account number.
  The masked label is display only. Account IDENTITY is an HMAC-SHA-256 digest of
  the raw reference under an owner-held key (``PDP_LEGACY_ACCOUNT_KEY_FILE``, at
  least 32 bytes, never printed): links, lot keys and snapshot hashes use the
  digest, so two raw references with the same masked label stay two accounts
  (the display gets a letter suffix) and a collision never redirects rows.
  Source keys of accounts and lots are owner-qualified
  (``csv_legacy:<owner_id>:<digest|fingerprint>``), so a second owner can import
  the same legacy data despite the global unique keys.
* SC-008: each source table is checksummed at read time and again after its rows
  are written, before the commit; both digests are in the receipt. A difference
  rolls the table back, records a ``rejected`` receipt
  (``source_changed_during_import``), prints a counts-only warning and exits 3;
  it is never auto-accepted.
* Idempotent and re-runnable: a table whose ``(name, max id, checksum)`` is already in
  ``legacy_import_runs`` is skipped; otherwise every row is looked up by its
  ``csv_legacy`` source key (or snapshot candidate hash) and inserted only when
  absent. Only INSERT and SELECT statements reach the canonical side (the
  ``pdp_legacy_importer`` role holds no UPDATE); only SELECT reaches the legacy side.
* Not carried (deferred, documented in the report notes): ``owner_config_*``,
  the account register and ``Account_Owner`` (owner names need owner review),
  ``bank_transactions``/``equity_*`` (compat views instead).

Owner commands (the legacy connection selects no default database, so column-level grants suffice;
settings: ``PDP_PORTFOLIO_DB_*`` for the canonical side and
``PDP_LEGACY_DB_*`` for a SELECT-only legacy principal)::

    python -m portfolio_utils.portfolio_db.legacy_import --legacy-schema <schema> \
        --owner-label <label>                 # dry run, counts only
    python -m portfolio_utils.portfolio_db.legacy_import --legacy-schema <schema> \
        --owner-label <label> --apply         # FS-026 gate
    python -m portfolio_utils.portfolio_db.legacy_import --legacy-schema <schema> \
        --owner-label <label> --apply --publish-generations   # + #1625 step

The importer itself never writes ``canonical_generations``. ``--publish-generations``
runs the separate :mod:`.publish.legacy_generations` step after the import
commits, on its own ``pdp_legacy_publisher`` connection, so the newest legacy
positions snapshot of each legacy account becomes the effective (still
``legacy_unverified``) generation and a re-import supersedes it atomically.
Legacy rows carry currency ``XXX``, so a household that mixes a legacy account
with a USD account reads as ``mixed_currency`` (fail closed; see
:mod:`.publish.legacy_generations`).
"""

# CLI: prints are its output (counts and fixed names only, never values).
# ruff: noqa: T201

from __future__ import annotations

import argparse
import hashlib
import hmac
import json
import os
import re
import sys
import uuid
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import date, datetime, timezone
from decimal import Decimal
from typing import Any

from ..import_wizard.masking import mask_label
from ._migrate import (
    MIRROR_DATABASE,
    PORTFOLIO_DATABASE,
    MissingSettings,
    TargetMismatch,
    TargetRefused,
    _db_error_types,
    _describe,
    default_connect,
    resolve_target,
)

IMPORT_VERSION = "1"
SOURCE_KIND = "csv_legacy"
NO_CURRENCY = "XXX"  # ISO 4217 "no currency": the legacy table did not report one
DEFAULT_INSTITUTION = "fidelity"  # Portfolio_Positions has no institution column
HOUSEHOLD_SLUG_DEFAULT = "default"
LEGACY_ENV_PREFIX = "PDP_LEGACY_DB_"
LEGACY_TABLES = (
    "Portfolio_Positions",
    "account_activity",
    "open_lots",
    "realized_lots",
)
LEGACY_COLUMNS: dict[str, tuple[str, ...]] = {
    "Portfolio_Positions": (
        "id",
        "snapshot_date",
        "account_name",
        "basket_name",
        "symbol",
        "description",
        "acquired",
        "term",
        "current_value",
        "quantity",
        "avg_cost_basis",
        "cost_basis_total",
        "share_source",
        "created_at",
    ),
    "account_activity": (
        "id",
        "institution",
        "account_name",
        "trade_date",
        "settle_date",
        "action",
        "action_text",
        "symbol",
        "description",
        "quantity",
        "price",
        "commission",
        "fees",
        "accrued_interest",
        "amount",
        "currency",
        "fingerprint",
        "created_at",
    ),
    "open_lots": (
        "id",
        "institution",
        "snapshot_date",
        "account_name",
        "symbol",
        "date_acquired",
        "quantity",
        "cost_basis",
        "cost_per_share",
        "current_value",
        "unrealized_gain",
        "term",
        "fingerprint",
        "created_at",
    ),
    "realized_lots": (
        "id",
        "institution",
        "account_name",
        "symbol",
        "cusip",
        "quantity",
        "date_acquired",
        "date_sold",
        "proceeds",
        "cost_basis",
        "gain",
        "term",
        "wash_disallowed",
        "fingerprint",
        "created_at",
    ),
}

# Versioned action rule (legacy normalised action -> canonical activity_class).
# Anything else is staged as ``unclassified`` (allowed for staged rows).
ACTION_CLASS_V1: dict[str, str] = {
    "buy": "trade_buy",
    "sell": "trade_sell",
    "dividend": "income_dividend",
    "interest": "income_interest",
    "cap_gain_dist": "income_cap_gain_dist",
    "reinvestment": "reinvestment",
    "tax_withheld": "tax_withheld",
    "contribution": "contribution",
    "distribution": "distribution",
    "fee": "fee",
    "transfer": "transfer",
}
UNCLASSIFIED = "unclassified"

# (integer digits, scale) of the canonical types in data-model 1.1.
MONEY = (16, 8)
UNITS = (18, 12)
PRICE = (14, 10)

_IDENT = re.compile(r"^[A-Za-z0-9_]{1,64}$")
_CCY = re.compile(r"^[A-Z]{3}$")
_CUSIP = re.compile(r"^[A-Za-z0-9]{9}$")
_SELECT_ONLY = re.compile(r"^\s*(SELECT\b|SET SESSION TRANSACTION READ ONLY\b)", re.I)


class Reject(Exception):
    """A legacy row that cannot be mapped; carries a fixed, value-free reason."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


# --------------------------------------------------------------------------- helpers


def sha(*parts: object) -> str:
    """Lower-case hex SHA-256 of the unit-separator-joined string parts."""
    text = "\x1f".join("" if p is None else str(p) for p in parts)
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def fit(value: Decimal | None, spec: tuple[int, int]) -> Decimal | None:
    """Return ``value`` unchanged, or raise ``Reject`` when it needs rounding/overflow."""
    if value is None:
        return None
    if not isinstance(value, Decimal) or not value.is_finite():
        raise Reject("decimal_invalid")
    _, digits, exponent = value.as_tuple()
    if not isinstance(exponent, int):  # pragma: no cover  (finite checked above)
        raise Reject("decimal_invalid")
    frac = max(0, -exponent)
    whole = max(0, len(digits) + exponent)
    if frac > spec[1] and any(digits[len(digits) - (frac - spec[1]) :]):
        raise Reject("decimal_capacity")
    if whole > spec[0] and any(digits):
        raise Reject("decimal_capacity")
    return value


def _vs(name: str, value: Decimal | None, spec: tuple[int, int]) -> dict[str, Any]:
    """Value column plus its VSTATE twin (``absent`` when the legacy cell is NULL)."""
    value = fit(value, spec)
    return {name: value, f"{name}_state": "absent" if value is None else "value"}


def _label(raw: Any) -> str:
    text = (raw or "").strip() if isinstance(raw, str) else ""
    if not text:
        raise Reject("no_account_label")
    return text


def _symbol(raw: Any, required: bool) -> str | None:
    text = (raw or "").strip() if isinstance(raw, str) else ""
    if not text:
        if required:
            raise Reject("no_symbol")
        return None
    return text


def _as_dt(value: Any) -> datetime | None:
    if isinstance(value, datetime):
        return value
    if isinstance(value, date):
        return datetime(value.year, value.month, value.day)
    return None


def _term(value: Any) -> str:
    return value if value in ("ST", "LT") else ""


def _ccy(value: Any) -> str:
    text = (value or "").strip().upper() if isinstance(value, str) else ""
    if not text:
        return NO_CURRENCY
    if not _CCY.match(text):
        raise Reject("bad_currency")
    return text


# ------------------------------------------------------------------------- legacy side


class LegacyReader:
    """SELECT-only access to the named legacy tables (schema name is a parameter)."""

    def __init__(self, conn: Any, schema: str) -> None:
        if not _IDENT.match(schema):
            raise ValueError("invalid legacy schema name")
        self._conn = conn
        self.schema = schema
        self._run("SET SESSION TRANSACTION READ ONLY")

    def _run(self, sql: str) -> Any:
        if not _SELECT_ONLY.match(sql):  # defence in depth, asserted in tests
            raise RuntimeError("legacy side is SELECT-only")
        cur = self._conn.cursor()
        cur.execute(sql)
        return cur

    def rows(self, table: str) -> list[dict[str, Any]]:
        """All rows of ``table`` ordered by id, as dicts of the fixed column list."""
        if table not in LEGACY_COLUMNS:
            raise ValueError("table is not an importable legacy table")
        cols = LEGACY_COLUMNS[table]
        collist = ", ".join(f"`{c}`" for c in cols)
        cur = self._run(
            f"SELECT {collist} FROM `{self.schema}`.`{table}` ORDER BY `id`"  # noqa: S608
        )
        result = [dict(zip(cols, r)) for r in cur.fetchall()]
        self._conn.commit()  # end the snapshot so a later re-read sees new commits
        return result


def table_fingerprint(rows: list[dict[str, Any]]) -> tuple[int, int, str]:
    """``(row_count, max_id, checksum)`` over every column of every row, in id order."""
    digest = hashlib.sha256()
    for row in rows:
        digest.update(repr(tuple(row.items())).encode("utf-8"))
        digest.update(b"\n")
    max_id = max((int(r["id"]) for r in rows), default=0)
    return len(rows), max_id, digest.hexdigest()


# ------------------------------------------------------------------------- row mapping


@dataclass
class Prepared:
    """Mapped records of one legacy table plus rejects and flags (counts only)."""

    table: str
    read: int = 0
    rejects: Counter[str] = field(default_factory=Counter)
    zero_default: Counter[str] = field(default_factory=Counter)
    # snapshot tables: list of groups; activity/realized: list of records
    groups: list[dict[str, Any]] = field(default_factory=list)
    records: list[dict[str, Any]] = field(default_factory=list)

    @property
    def eligible(self) -> int:
        """Rows that mapped (before label-collision filtering)."""
        return sum(len(g["rows"]) for g in self.groups) + len(self.records)


def _group(
    prepared: Prepared,
    resource: str,
    raw_label: str,
    valid_as_of: datetime,
    observed_at: datetime | None,
    rows: list[dict[str, Any]],
    keys: list[str],
) -> None:
    # account-free base hash; plan() binds it to the account identity digest
    candidate = sha(resource, valid_as_of.isoformat(), *sorted(keys))
    prepared.groups.append(
        {
            "raw_label": raw_label,
            "resource": resource,
            "valid_as_of": valid_as_of,
            "observed_at": observed_at or valid_as_of,
            "candidate_sha256": candidate,
            "rows": rows,
        }
    )


def prepare_positions(rows: list[dict[str, Any]]) -> Prepared:
    """Map ``Portfolio_Positions`` rows into per-(account, snapshot) groups."""
    out = Prepared("Portfolio_Positions", read=len(rows))
    buckets: dict[tuple[str, datetime], list[dict[str, Any]]] = {}
    seen: Counter[tuple[Any, ...]] = Counter()
    for row in rows:
        try:
            if (row.get("basket_name") or "") != "":
                raise Reject("basket_row")  # derived; rebuildable, not carried
            label = _label(row["account_name"])
            symbol = _symbol(row["symbol"], True)
            snap = _as_dt(row["snapshot_date"])
            if snap is None:
                raise Reject("no_snapshot_date")
            rec = {
                "symbol": symbol,
                "description": (row.get("description") or "") or None,
                **_vs("units", row["quantity"], UNITS),
                **_vs("market_value", row["current_value"], MONEY),
                **_vs("cost_basis_total", row["cost_basis_total"], MONEY),
                **_vs("cost_basis_per_unit", row["avg_cost_basis"], PRICE),
                "price": None,
                "price_state": "absent",
                "acquired_date": row["acquired"],
                "term": (row.get("term") or "") or None,
                "share_source": (row.get("share_source") or "") or None,
                "created_at": _as_dt(row.get("created_at")),
            }
        except Reject as exc:
            out.rejects[exc.reason] += 1
            continue
        for col, name in (
            ("units", "quantity"),
            ("market_value", "current_value"),
            ("cost_basis_total", "cost_basis_total"),
            ("cost_basis_per_unit", "avg_cost_basis"),
        ):
            if rec[col] == 0:
                out.zero_default[name] += 1
        buckets.setdefault((label, snap), []).append(rec)
    for (label, snap), recs in sorted(buckets.items(), key=lambda kv: kv[0]):
        recs.sort(key=_pos_sort_key)
        for rec in recs:  # discriminator: acquired date + occurrence, never an id
            ident = (label, snap, rec["symbol"], rec["acquired_date"])
            rec["position_discriminator"] = (
                f"{rec['acquired_date'].isoformat() if rec['acquired_date'] else 'na'}"
                f"#{seen[ident]}"
            )
            seen[ident] += 1
            rec["row_kind"] = "legacy_lot_row" if rec["acquired_date"] else "position"
        created = [r["created_at"] for r in recs if r["created_at"]]
        _group(
            out,
            "positions",
            label,
            snap,
            min(created) if created else None,
            recs,
            [_pos_sort_key(r) for r in recs],  # type: ignore[misc]
        )
    return out


def _pos_sort_key(rec: dict[str, Any]) -> str:
    return repr(
        (
            rec["symbol"],
            str(rec["acquired_date"]),
            rec["term"],
            rec["share_source"],
            rec["description"],
            str(rec["units"]),
            str(rec["market_value"]),
            str(rec["cost_basis_total"]),
            str(rec["cost_basis_per_unit"]),
        )
    )


def prepare_open_lots(rows: list[dict[str, Any]]) -> Prepared:
    """Map ``open_lots`` rows into per-(account, snapshot_date) groups."""
    out = Prepared("open_lots", read=len(rows))
    buckets: dict[tuple[str, datetime], list[dict[str, Any]]] = {}
    for row in rows:
        try:
            label = _label(row["account_name"])
            symbol = _symbol(row["symbol"], True)
            snap = _as_dt(row["snapshot_date"])
            if snap is None:
                raise Reject("no_snapshot_date")
            rec = {
                "symbol": symbol,
                "institution": (row.get("institution") or "").strip().lower(),
                "lot_key": row["fingerprint"],
                "acquired_date": row["date_acquired"],
                "quantity": fit(row["quantity"], UNITS),
                **_vs("cost_basis_total", row["cost_basis"], MONEY),
                **_vs("cost_per_unit", row["cost_per_share"], PRICE),
                **_vs("current_value", row["current_value"], MONEY),
                **_vs("unrealized_gain", row["unrealized_gain"], MONEY),
                "term": _term(row.get("term")),
                "currency": NO_CURRENCY,
                "created_at": _as_dt(row.get("created_at")),
            }
        except Reject as exc:
            out.rejects[exc.reason] += 1
            continue
        buckets.setdefault((label, snap), []).append(rec)
    for (label, snap), recs in sorted(buckets.items(), key=lambda kv: kv[0]):
        recs.sort(key=lambda r: r["lot_key"])
        created = [r["created_at"] for r in recs if r["created_at"]]
        _group(
            out,
            "open_lots",
            label,
            snap,
            min(created) if created else None,
            recs,
            [r["lot_key"] for r in recs],
        )
    return out


def prepare_activities(rows: list[dict[str, Any]]) -> Prepared:
    """Map ``account_activity`` rows into activity + revision-1 + link records."""
    out = Prepared("account_activity", read=len(rows))
    for row in rows:
        try:
            label = _label(row["account_name"])
            trade = _as_dt(row["trade_date"])
            if trade is None:
                raise Reject("no_trade_date")
            action = (row.get("action") or "").strip()
            original = (row.get("action_text") or "").strip() or action
            if not original:
                raise Reject("no_action")
            rec = {
                "raw_label": label,
                "institution": (row.get("institution") or "").strip().lower(),
                "symbol": _symbol(row["symbol"], False),
                "activity_class": ACTION_CLASS_V1.get(action, UNCLASSIFIED),
                "trade_date": row["trade_date"],
                "settle_date": row["settle_date"],
                "original_type": original[:64],
                **_vs("units", row["quantity"], UNITS),
                **_vs("price", row["price"], PRICE),
                **_vs("amount", row["amount"], MONEY),
                **_vs("fee", row["fees"], MONEY),
                **_vs("commission", row["commission"], MONEY),
                **_vs("accrued_interest", row["accrued_interest"], MONEY),
                "currency": _ccy(row["currency"]),
                "description": (row.get("description") or "") or None,
                "fingerprint": row["fingerprint"],
                "legacy_row_id": int(row["id"]),
                "observed_at": _as_dt(row.get("created_at")) or trade,
                "valid_as_of": trade,
            }
            if len(original) > 64:
                raise Reject("text_capacity")  # never truncated
        except Reject as exc:
            out.rejects[exc.reason] += 1
            continue
        out.records.append(rec)
    return out


def prepare_realized_lots(rows: list[dict[str, Any]]) -> Prepared:
    """Map ``realized_lots`` rows into canonical realized-lot records."""
    out = Prepared("realized_lots", read=len(rows))
    for row in rows:
        try:
            label = _label(row["account_name"])
            symbol = _symbol(row["symbol"], True)
            sold = _as_dt(row["date_sold"])
            if sold is None:
                raise Reject("no_sale_date")
            cusip = (row.get("cusip") or "").strip()
            rec = {
                "raw_label": label,
                "institution": (row.get("institution") or "").strip().lower(),
                "symbol": symbol,
                "cusip": cusip.upper() if _CUSIP.match(cusip) else None,
                "quantity": fit(row["quantity"], UNITS),
                "date_acquired": row["date_acquired"],
                "date_sold": row["date_sold"],
                "proceeds": fit(row["proceeds"], MONEY),
                **_vs("cost_basis", row["cost_basis"], MONEY),
                **_vs("gain", row["gain"], MONEY),
                **_vs("wash_disallowed", row["wash_disallowed"], MONEY),
                "term": _term(row.get("term")),
                "currency": NO_CURRENCY,
                "valid_as_of": sold,
                "observed_at": _as_dt(row.get("created_at")) or sold,
                "fingerprint": row["fingerprint"],
            }
        except Reject as exc:
            out.rejects[exc.reason] += 1
            continue
        out.records.append(rec)
    return out


PREPARERS: dict[str, Callable[[list[dict[str, Any]]], Prepared]] = {
    "Portfolio_Positions": prepare_positions,
    "account_activity": prepare_activities,
    "open_lots": prepare_open_lots,
    "realized_lots": prepare_realized_lots,
}


ACCOUNT_KEY_ENV = "PDP_LEGACY_ACCOUNT_KEY_FILE"
MIN_KEY_BYTES = 32


class AccountRefs:
    """Stable account identity: HMAC-SHA-256 of the raw legacy account reference.

    The key is caller-supplied (owner secret store), never defaulted and never
    printed. The raw reference is never stored or logged; only this digest (and
    the masked display label) leave the process. A display-label collision can
    therefore never redirect rows to another account.

    The owner id is part of the HMAC input (domain separated), so the same raw reference
    under two owners gives unrelated digests. Digests from earlier code (no owner) are
    not compatible; nothing was ever applied live, so no re-run migration is provided.
    """

    def __init__(self, key: bytes, owner_id: str = "") -> None:
        """Validate the key material (at least 32 bytes); digests are per owner."""
        if not isinstance(key, bytes) or len(key) < MIN_KEY_BYTES:
            raise ValueError("account key must be at least 32 bytes")
        self._key = key
        self._owner = owner_id.encode("utf-8")
        self._memo: dict[str, str] = {}

    def digest(self, raw: str) -> str:
        """Lower-case hex digest of ``raw`` (domain separated)."""
        found = self._memo.get(raw)
        if found is None:
            found = hmac.new(
                self._key,
                b"legacy_account\x1f" + self._owner + b"\x1f" + raw.encode("utf-8"),
                "sha256",
            ).hexdigest()
            self._memo[raw] = found
        return found


# ------------------------------------------------------------------------- report


@dataclass
class Report:
    """Counts only. Every key is a fixed name; every value an integer."""

    apply: bool
    tables: dict[str, dict[str, int]] = field(default_factory=dict)
    written: dict[str, dict[str, int]] = field(default_factory=dict)
    source_changed: bool = False

    def lines(self) -> list[str]:
        """Render the report as ``name: key=value ...`` lines (no row data)."""
        out = [f"mode: {'apply' if self.apply else 'dry run (counts only)'}"]
        for table, counts in self.tables.items():
            out.append(f"{table}: " + " ".join(f"{k}={v}" for k, v in counts.items()))
        if self.source_changed:
            out.append(
                "warning: source_changed_during_import (a legacy table changed while "
                "it was imported; that table was NOT accepted, re-run when it is quiet)"
            )
        for table, counts in self.written.items():
            out.append(
                f"written {table}: " + " ".join(f"{k}={v}" for k, v in counts.items())
            )
        return out


def _table_counts(item: Prepared, fingerprint: tuple[int, int, str]) -> dict[str, int]:
    counts = {
        "read": item.read,
        "eligible": item.eligible,
        "max_id": fingerprint[1],
        "snapshots": len(item.groups),
    }
    for reason, n in sorted(item.rejects.items()):
        counts[f"rejected_{reason}"] = n
    for col, n in sorted(item.zero_default.items()):
        counts[f"zero_default_{col}"] = n
    return counts


# ------------------------------------------------------------------------- apply side


class Writer:
    """INSERT/SELECT-only writer of the canonical tables (one owner, one transaction)."""

    def __init__(self, conn: Any, owner_id: str, household_slug: str) -> None:
        self.conn = conn
        self.cur = conn.cursor()
        self.owner_id = owner_id
        self.household_slug = household_slug
        self.household_id = ""
        self.accounts: dict[str, str] = {}
        self.instruments: dict[str, str] = {}
        self.cusips: dict[str, str] = {}
        self._open_links: set[str] | None = None
        self.now = datetime.now(timezone.utc).replace(tzinfo=None)

    # -- generic -------------------------------------------------------------
    def one(self, sql: str, args: tuple[Any, ...]) -> Any:
        """Run a SELECT and return the first column of the first row, or None."""
        self.cur.execute(sql, args)
        row = self.cur.fetchone()
        return row[0] if row else None

    def insert(self, table: str, values: dict[str, Any]) -> None:
        """INSERT one row (column names are fixed in this module, values are bound)."""
        cols = ", ".join(values)
        marks = ", ".join(["%s"] * len(values))
        self.cur.execute(
            f"INSERT INTO {table} ({cols}) VALUES ({marks})",  # noqa: S608
            tuple(values.values()),
        )

    # -- dimensions ----------------------------------------------------------
    def ensure_household(self) -> None:
        """Find or create the household every imported account is assigned to."""
        found = self.one(
            "SELECT id FROM households WHERE owner_id = %s AND slug = %s",
            (self.owner_id, self.household_slug),
        )
        if found is None:
            found = str(uuid.uuid4())
            self.insert(
                "households",
                {"id": found, "owner_id": self.owner_id, "slug": self.household_slug},
            )
        self.household_id = found

    def reset_after_rollback(self) -> None:
        """Forget every id cached from a rolled-back transaction, then re-ensure."""
        self.household_id = ""
        self.accounts.clear()
        self.instruments.clear()
        self._open_links = None
        self.ensure_household()

    def _unique_display(self, base: str, acct: str) -> str:
        """Display label that no other account of the owner uses (never redirects)."""
        cand = base
        for width in range(2, 18, 2):
            taken = self.one(
                "SELECT 1 FROM accounts WHERE owner_id = %s AND "
                "(masked_label = %s OR legacy_label = %s)",
                (self.owner_id, cand, cand),
            )
            if taken is None:
                return cand
            letters = "".join(
                chr(97 + int(acct[i : i + 2], 16) % 26) for i in range(0, width, 2)
            )
            cand = f"{base} ({letters})"
        raise RuntimeError("cannot derive a unique account display label")

    def account(self, acct: str, display: str, institution: str) -> str:
        """Find or create the account behind identity digest ``acct`` (+ its link)."""
        if acct in self.accounts:
            return self.accounts[acct]
        key = f"{SOURCE_KIND}:{self.owner_id}:{acct}"
        found = self.one(
            "SELECT account_id FROM account_source_links WHERE source_key = %s "
            "AND active_marker = 1 AND owner_id = %s",
            (key, self.owner_id),
        )
        if found is None:
            label = self._unique_display(display[:90], acct)
            found = str(uuid.uuid4())
            self.insert(
                "accounts",
                {
                    "id": found,
                    "owner_id": self.owner_id,
                    "household_id": self.household_id,
                    "account_kind": "investment",
                    "institution": (institution or DEFAULT_INSTITUTION)[:40],
                    "masked_label": label,
                    "base_currency": NO_CURRENCY,
                    "lifecycle": "active",
                    "legacy_label": label,
                },
            )
            self.insert(
                "account_source_links",
                {
                    "id": str(uuid.uuid4()),
                    "owner_id": self.owner_id,
                    "account_id": found,
                    "source_kind": SOURCE_KIND,
                    "legacy_label": label,
                    "source_key": key,
                    "link_state": "included",
                    "effective_from": self.now,
                    "active_marker": 1,
                },
            )
        self.accounts[acct] = found
        return found

    def instrument(self, symbol: str) -> str:
        """Find or create the instrument behind legacy symbol ``symbol``."""
        if symbol in self.instruments:
            return self.instruments[symbol]
        key = f"{SOURCE_KIND}:{symbol}"
        found = self.one(
            "SELECT instrument_id FROM instrument_source_aliases WHERE owner_id = %s "
            "AND source_key = %s AND active_marker = 1",
            (self.owner_id, key),
        )
        if found is None:
            found = str(uuid.uuid4())
            self.insert(
                "instruments",
                {
                    "id": found,
                    "owner_id": self.owner_id,
                    "kind": "unclassified",
                    "primary_symbol": symbol,
                    "currency": NO_CURRENCY,
                    "cusip": self.cusips.get(symbol),
                    "analytics_support": "unsupported",
                },
            )
            self.insert(
                "instrument_source_aliases",
                {
                    "id": str(uuid.uuid4()),
                    "owner_id": self.owner_id,
                    "instrument_id": found,
                    "source_kind": SOURCE_KIND,
                    "source_key": key,
                    "active_marker": 1,
                },
            )
        self.instruments[symbol] = found
        return found

    # -- facts ---------------------------------------------------------------
    def snapshot_groups(self, groups: list[dict[str, Any]], table: str) -> int:
        """Insert snapshot headers and their rows; returns rows newly inserted."""
        new_rows = 0
        for grp in groups:
            account_id = self.accounts[grp["acct"]]
            found = self.one(
                "SELECT id FROM account_snapshots WHERE owner_id = %s AND account_id = %s "
                "AND resource = %s AND source_kind = %s AND candidate_sha256 = %s",
                (
                    self.owner_id,
                    account_id,
                    grp["resource"],
                    SOURCE_KIND,
                    grp["candidate_sha256"],
                ),
            )
            if found is not None:
                continue  # committed evidence: never re-written
            snapshot_id = str(uuid.uuid4())
            self.insert(
                "account_snapshots",
                {
                    "id": snapshot_id,
                    "owner_id": self.owner_id,
                    "account_id": account_id,
                    "resource": grp["resource"],
                    "source_kind": SOURCE_KIND,
                    "valid_as_of": grp["valid_as_of"],
                    "observed_at": grp["observed_at"],
                    "completeness": "legacy_unverified",
                    "row_count": len(grp["rows"]),
                    "candidate_sha256": grp["candidate_sha256"],
                    "source_ref": (
                        f"legacy:{table}:{grp['valid_as_of'].date().isoformat()}:"
                        f"{grp['acct'][:16]}"
                    ),
                    "adapter_version": f"legacy_import/{IMPORT_VERSION}",
                },
            )
            for rec in grp["rows"]:
                if grp["resource"] == "positions":
                    self._position(snapshot_id, rec)
                else:
                    self._open_lot(snapshot_id, rec)
                new_rows += 1
        return new_rows

    def _position(self, snapshot_id: str, rec: dict[str, Any]) -> None:
        self.insert(
            "position_snapshots",
            {
                "owner_id": self.owner_id,
                "snapshot_id": snapshot_id,
                "instrument_id": self.instrument(rec["symbol"]),
                "position_discriminator": rec["position_discriminator"],
                "row_kind": rec["row_kind"],
                "units": rec["units"],
                "units_state": rec["units_state"],
                "price": None,
                "price_state": "absent",
                "market_value": rec["market_value"],
                "market_value_state": rec["market_value_state"],
                "cost_basis_total": rec["cost_basis_total"],
                "cost_basis_total_state": rec["cost_basis_total_state"],
                "cost_basis_per_unit": rec["cost_basis_per_unit"],
                "cost_basis_per_unit_state": rec["cost_basis_per_unit_state"],
                "currency": NO_CURRENCY,
                "cash_equivalent": None,
                "counted_in_cash": "unresolved",
                "acquired_date": rec["acquired_date"],
                "term": rec["term"],
                "share_source": rec["share_source"],
            },
        )

    def _open_lot(self, snapshot_id: str, rec: dict[str, Any]) -> None:
        key = f"{SOURCE_KIND}:{self.owner_id}:{rec['lot_key']}"
        values = {
            "owner_id": self.owner_id,
            "snapshot_id": snapshot_id,
            "instrument_id": self.instrument(rec["symbol"]),
            "lot_key": rec["lot_key"],
            "acquired_date": rec["acquired_date"],
            "quantity": rec["quantity"],
            "term": rec["term"],
            "currency": NO_CURRENCY,
        }
        for col in ("cost_basis_total", "cost_per_unit", "current_value"):
            values[col] = rec[col]
            values[f"{col}_state"] = rec[f"{col}_state"]
        values["unrealized_gain"] = rec["unrealized_gain"]
        values["unrealized_gain_state"] = rec["unrealized_gain_state"]
        self.insert("open_lot_snapshots", values)
        if self._open_links is None:
            self.cur.execute(
                "SELECT source_key FROM lot_source_links WHERE owner_id = %s "
                "AND lot_table = 'open'",
                (self.owner_id,),
            )
            self._open_links = {r[0] for r in self.cur.fetchall()}
        if key in self._open_links:
            return  # the lot is also in an earlier snapshot of a grown group
        self._open_links.add(key)
        self.insert(
            "lot_source_links",
            {
                "owner_id": self.owner_id,
                "lot_table": "open",
                "lot_ref": rec["lot_key"],
                "source_kind": SOURCE_KIND,
                "source_key": key,
            },
        )

    def activities(self, records: list[dict[str, Any]]) -> int:
        """Insert activity + revision 1 + source link per unseen fingerprint."""
        self.cur.execute(
            "SELECT source_key FROM activity_source_links WHERE owner_id = %s "
            "AND source_kind = %s",
            (self.owner_id, SOURCE_KIND),
        )
        existing = {r[0] for r in self.cur.fetchall()}
        new_rows = 0
        for rec in records:
            key = f"{SOURCE_KIND}:{rec['fingerprint']}"
            if key in existing:
                continue
            activity_id, revision_id = str(uuid.uuid4()), str(uuid.uuid4())
            self.insert(
                "activities",
                {
                    "id": activity_id,
                    "owner_id": self.owner_id,
                    "account_id": self.accounts[rec["acct"]],
                    "activity_class": rec["activity_class"],
                    "trade_date": rec["trade_date"],
                    "time_precision": "date",
                    "settle_date": rec["settle_date"],
                    "instrument_id": (
                        self.instrument(rec["symbol"]) if rec["symbol"] else None
                    ),
                    "status": "staged",  # reconciliation decides what is effective
                },
            )
            rev: dict[str, Any] = {
                "id": revision_id,
                "owner_id": self.owner_id,
                "activity_id": activity_id,
                "revision_no": 1,
                "valid_as_of": rec["valid_as_of"],
                "observed_at": rec["observed_at"],
                "original_type": rec["original_type"],
                "currency": rec["currency"],
                "description": rec["description"],
                "content_sha256": rec["fingerprint"],
                "fx_rate": None,
                "fx_rate_state": "absent",
            }
            for col in (
                "units",
                "price",
                "amount",
                "fee",
                "commission",
                "accrued_interest",
            ):
                rev[col] = rec[col]
                rev[f"{col}_state"] = rec[f"{col}_state"]
            self.insert("activity_revisions", rev)
            self.insert(
                "activity_source_links",
                {
                    "owner_id": self.owner_id,
                    "activity_id": activity_id,
                    "revision_id": revision_id,
                    "source_kind": SOURCE_KIND,
                    "source_key": key,
                    "legacy_row_id": rec["legacy_row_id"],
                    "link_state": "primary",
                },
            )
            existing.add(key)
            new_rows += 1
        return new_rows

    def realized_lots(self, records: list[dict[str, Any]]) -> int:
        """Insert realized lots (+ source link) not yet imported."""
        self.cur.execute(
            "SELECT source_key FROM lot_source_links WHERE owner_id = %s "
            "AND lot_table = 'realized'",
            (self.owner_id,),
        )
        existing = {r[0] for r in self.cur.fetchall()}
        new_rows = 0
        for rec in records:
            key = f"{SOURCE_KIND}:{self.owner_id}:{rec['fingerprint']}"
            if key in existing:
                continue
            lot_id = str(uuid.uuid4())
            values: dict[str, Any] = {
                "id": lot_id,
                "owner_id": self.owner_id,
                "account_id": self.accounts[rec["acct"]],
                "instrument_id": self.instrument(rec["symbol"]),
                "quantity": rec["quantity"],
                "date_acquired": rec["date_acquired"],
                "date_sold": rec["date_sold"],
                "proceeds": rec["proceeds"],
                "term": rec["term"],
                "currency": NO_CURRENCY,
                "valid_as_of": rec["valid_as_of"],
                "observed_at": rec["observed_at"],
                "status": "staged",
            }
            for col in ("cost_basis", "gain", "wash_disallowed"):
                values[col] = rec[col]
                values[f"{col}_state"] = rec[f"{col}_state"]
            self.insert("realized_lots", values)
            self.insert(
                "lot_source_links",
                {
                    "owner_id": self.owner_id,
                    "lot_table": "realized",
                    "lot_ref": lot_id,
                    "source_kind": SOURCE_KIND,
                    "source_key": key,
                },
            )
            existing.add(key)
            new_rows += 1
        return new_rows

    # -- receipts ------------------------------------------------------------
    def _run_checksum(self, checksum: str) -> str:
        """Owner-qualified ledger digest: the run key is global, owners must not clash."""
        return sha(self.owner_id, checksum)

    def already_imported(self, table: str, max_id: int, checksum: str) -> bool:
        """Return True when this exact legacy table state was imported before."""
        return (
            self.one(
                "SELECT 1 FROM legacy_import_runs WHERE owner_id = %s AND "
                "legacy_table = %s AND max_legacy_id = %s AND checksum = %s",
                (self.owner_id, table, max_id, self._run_checksum(checksum)),
            )
            is not None
        )

    def record_source_changed(
        self,
        table: str,
        before: tuple[int, int, str],
        after: tuple[int, int, str],
    ) -> None:
        """Record a rejected receipt (counts and digests only); never a run row."""
        self.insert(
            "ingest_receipts",
            {
                "id": str(uuid.uuid4()),
                "owner_id": self.owner_id,
                "candidate_sha256": sha(before[2], after[2], "source_changed"),
                "source_kind": SOURCE_KIND,
                "target": f"legacy_import:{table}",
                "policy_epoch": 0,
                "record_counts": json.dumps(
                    {
                        "source_changed_during_import": 1,
                        "rows_before": before[0],
                        "rows_after": after[0],
                        "source_checksum_before": before[2],
                        "source_checksum_after": after[2],
                    },
                    sort_keys=True,
                ),
                "status": "rejected",
                "committed_at": self.now,
            },
        )

    def record_run(
        self,
        schema: str,
        table: str,
        fingerprint: tuple[int, int, str],
        counts: dict[str, int],
    ) -> None:
        """Insert receipt, run row, lineage and the private classification."""
        receipt_id = str(uuid.uuid4())
        self.insert(
            "ingest_receipts",
            {
                "id": receipt_id,
                "owner_id": self.owner_id,
                "candidate_sha256": fingerprint[2],
                "source_kind": SOURCE_KIND,
                "target": f"legacy_import:{table}",
                "policy_epoch": 0,
                "record_counts": json.dumps(counts, sort_keys=True),
                "status": "committed",
                "committed_at": self.now,
            },
        )
        self.insert(
            "legacy_import_runs",
            {
                "id": str(uuid.uuid4()),
                "owner_id": self.owner_id,
                "legacy_schema": schema,
                "legacy_table": table,
                "max_legacy_id": fingerprint[1],
                "row_count": fingerprint[0],
                "checksum": self._run_checksum(fingerprint[2]),
                "receipt_id": receipt_id,
                "imported_at": self.now,
            },
        )
        self.insert(
            "source_lineage",
            {
                "owner_id": self.owner_id,
                "canonical_table": "ingest_receipts",
                "canonical_ref": receipt_id,
                "source_kind": SOURCE_KIND,
                "source_ref": f"legacy:{table}",
                "normalizer_version": f"legacy_import/{IMPORT_VERSION}",
                "receipt_id": receipt_id,
            },
        )
        self.insert(
            "privacy_classifications",
            {
                "owner_id": self.owner_id,
                "subject_table": "ingest_receipts",
                "subject_ref": receipt_id,
                "class": "private_no_model",
                "assigned_at": self.now,
            },
        )


# ------------------------------------------------------------------------- orchestration


def plan(
    reader: LegacyReader, refs: AccountRefs
) -> tuple[list[Prepared], dict[str, tuple[int, int, str]], dict[str, str]]:
    """Read and map every legacy table (SELECT only), binding rows to identities.

    Returns ``(prepared, table fingerprints, identity digest -> display label)``.
    """
    prepared: list[Prepared] = []
    prints: dict[str, tuple[int, int, str]] = {}
    for table in LEGACY_TABLES:
        rows = reader.rows(table)
        prints[table] = table_fingerprint(rows)
        prepared.append(PREPARERS[table](rows))
    displays: dict[str, str] = {}
    for item in prepared:
        for grp in item.groups:
            acct = grp["acct"] = refs.digest(grp["raw_label"])
            displays.setdefault(acct, mask_label(grp["raw_label"]))
            grp["candidate_sha256"] = sha(grp["candidate_sha256"], acct)
        for rec in item.records:
            acct = rec["acct"] = refs.digest(rec["raw_label"])
            displays.setdefault(acct, mask_label(rec["raw_label"]))
    return prepared, prints, displays


def _institutions(prepared: list[Prepared]) -> dict[str, str]:
    """First non-empty institution per account identity (positions have none)."""
    found: dict[str, str] = {}
    for item in prepared:
        for grp in item.groups:
            for rec in grp["rows"]:
                if rec.get("institution"):
                    found.setdefault(grp["acct"], rec["institution"])
        for rec in item.records:
            if rec.get("institution"):
                found.setdefault(rec["acct"], rec["institution"])
    return found


def _unique_cusips(prepared: list[Prepared]) -> dict[str, str]:
    """Symbol -> CUSIP when every realized lot of the symbol agrees (else none)."""
    seen: dict[str, set[str]] = {}
    for item in prepared:
        for rec in item.records:
            if rec.get("cusip"):
                seen.setdefault(rec["symbol"], set()).add(rec["cusip"])
    return {sym: next(iter(c)) for sym, c in seen.items() if len(c) == 1}


def run_import(
    reader: LegacyReader,
    writer_conn: Any | None,
    *,
    owner_label: str,
    account_key: bytes,
    household_slug: str = HOUSEHOLD_SLUG_DEFAULT,
) -> Report:
    """Dry run when ``writer_conn`` is None, otherwise apply on that connection."""
    owner_id = _find_owner(writer_conn, owner_label) if writer_conn is not None else ""
    prepared, prints, displays = plan(reader, AccountRefs(account_key, owner_id))
    report = Report(apply=writer_conn is not None)
    for item in prepared:
        counts = _table_counts(item, prints[item.table])
        counts["accounts_used"] = len(
            {g["acct"] for g in item.groups} | {r["acct"] for r in item.records}
        )
        report.tables[item.table] = counts
    if writer_conn is None:
        return report
    writer = Writer(writer_conn, owner_id, household_slug)
    institutions = _institutions(prepared)
    writer.cusips = _unique_cusips(prepared)
    try:
        writer.ensure_household()
        for item in prepared:
            fingerprint = prints[item.table]
            if writer.already_imported(item.table, fingerprint[1], fingerprint[2]):
                report.written[item.table] = {"skipped_unchanged": 1}
                continue
            for acct in sorted(
                {g["acct"] for g in item.groups} | {r["acct"] for r in item.records}
            ):
                writer.account(acct, displays[acct], institutions.get(acct, ""))
            if item.table in ("Portfolio_Positions", "open_lots"):
                new = writer.snapshot_groups(item.groups, item.table)
            elif item.table == "account_activity":
                new = writer.activities(item.records)
            else:
                new = writer.realized_lots(item.records)
            # SC-008: checksum the source again before anything is committed. The
            # receipt is immutable, so both digests must be known before it is written.
            after = table_fingerprint(reader.rows(item.table))
            if after != fingerprint:
                writer_conn.rollback()
                writer.record_source_changed(item.table, fingerprint, after)
                writer_conn.commit()
                writer.reset_after_rollback()  # cached ids died with the rollback
                report.source_changed = True
                report.written[item.table] = {"source_changed_during_import": 1}
                continue
            counts = {
                **report.tables[item.table],
                "inserted": new,
                "source_checksum_before": fingerprint[2],
                "source_checksum_after": after[2],
            }
            writer.record_run(reader.schema, item.table, fingerprint, counts)
            writer_conn.commit()
            report.written[item.table] = {
                "inserted": new,
                "already_present": item.eligible - new,
            }
    except BaseException:
        writer_conn.rollback()
        raise
    return report


def _find_owner(conn: Any, label: str) -> str:
    cur = conn.cursor()
    cur.execute("SELECT id FROM owners WHERE label = %s", (label,))
    row = cur.fetchone()
    if row is None:
        raise MissingOwner("owner label not found in openbb_portfolio.owners")
    return row[0]


class MissingOwner(RuntimeError):
    """The named owner does not exist (the importer never creates owners)."""


def grants_sql(legacy_schema: str) -> str:
    """GRANT text for ``pdp_legacy_importer`` (text only; the owner applies it).

    The canonical-table grants (SELECT, INSERT on what the importer seeds, no
    UPDATE or DELETE) come from ``migrate_core``, ``migrate_facts`` and
    ``migrate_publication``. This adds what only the importer run needs: SELECT on
    ``owners`` (it never creates owners) and column-level SELECT on exactly the
    columns it reads of the four legacy tables.
    """
    if not _IDENT.match(legacy_schema):
        raise ValueError("invalid legacy schema name")
    lines = [
        "-- legacy importer (FS-012b): read-only on the legacy schema.",
        "CREATE ROLE IF NOT EXISTS 'pdp_legacy_importer';",
        f"GRANT SELECT ON {PORTFOLIO_DATABASE}.owners TO 'pdp_legacy_importer';",
    ]
    for table in LEGACY_TABLES:
        cols = ", ".join(f"`{c}`" for c in LEGACY_COLUMNS[table])
        lines.append(
            f"GRANT SELECT ({cols}) ON `{legacy_schema}`.`{table}` "
            "TO 'pdp_legacy_importer';"
        )
    return "\n".join(lines)


def _load_account_key(apply: bool) -> bytes | None:
    """Key from the file named by ``PDP_LEGACY_ACCOUNT_KEY_FILE`` (never printed).

    A dry run without a key uses an ephemeral one (counts do not depend on it);
    ``--apply`` needs the stable owner-held key, so it is refused without one.
    """
    path = os.environ.get(ACCOUNT_KEY_ENV)
    if not path:
        return None if apply else os.urandom(MIN_KEY_BYTES)
    try:
        with open(path, "rb") as handle:
            key = handle.read().strip()
    except OSError:
        return None
    return key if len(key) >= MIN_KEY_BYTES else None


def main(  # noqa: PLR0911  # pylint: disable=too-many-return-statements
    argv: list[str] | None = None,
    *,
    legacy_connect: Callable[[str], Any] | None = None,
    target_connect: Callable[[str], Any] = default_connect,
    out: Callable[[str], Any] = print,
    confirm: Callable[[str], str] = input,
    account_key: bytes | None = None,
    publisher_connect: Callable[..., Any] = default_connect,
) -> int:
    """CLI. Exit codes: 0 ok, 2 refused/aborted, 3 source changed, 1 failure."""
    parser = argparse.ArgumentParser(description="legacy import (dry run by default)")
    parser.add_argument("--legacy-schema", required=True)
    parser.add_argument("--owner-label")
    parser.add_argument(
        "--emit-grants", action="store_true", help="print the importer GRANT text only"
    )
    parser.add_argument("--database", default=PORTFOLIO_DATABASE)
    parser.add_argument("--household-slug", default=HOUSEHOLD_SLUG_DEFAULT)
    parser.add_argument("--apply", action="store_true")
    parser.add_argument("--yes", action="store_true")
    parser.add_argument(
        "--publish-generations",
        action="store_true",
        help="after --apply, publish csv_legacy positions generations (#1625) "
        "as pdp_legacy_publisher (PDP_LEGACY_PUBLISHER_DB_*)",
    )
    args = parser.parse_args(argv)
    if args.publish_generations and not args.apply:
        parser.error("--publish-generations needs --apply")  # exit code 2
    try:
        target = resolve_target(args.database)
    except TargetRefused as exc:
        out(str(exc))
        return 2
    if not _IDENT.match(args.legacy_schema) or args.legacy_schema in (
        target,
        MIRROR_DATABASE,
    ):
        out("refused: invalid or forbidden legacy schema name")
        return 2
    if args.emit_grants:
        out(grants_sql(args.legacy_schema))
        return 0
    if not args.owner_label:
        out("refused: --owner-label is required")
        return 2
    typed = ""
    if args.apply and not args.yes:
        typed = confirm(f"type the database name to apply to {target}: ").strip()
    if args.apply and not args.yes and typed != target:
        out("aborted: database name did not match")
        return 2
    key = account_key
    if key is None:
        key = _load_account_key(args.apply)
    if key is None:
        out(f"refused: {ACCOUNT_KEY_ENV} (a file with at least 32 bytes) is required")
        return 2
    connect_legacy = legacy_connect or (
        lambda _db: default_connect(None, LEGACY_ENV_PREFIX)  # type: ignore[arg-type]
    )
    legacy_conn = writer_conn = None
    try:
        legacy_conn = connect_legacy(args.legacy_schema)
        reader = LegacyReader(legacy_conn, args.legacy_schema)
        if args.apply:
            writer_conn = target_connect(target)
            cur = writer_conn.cursor()
            cur.execute("SELECT DATABASE()")
            row = cur.fetchone()
            if not row or row[0] != target:
                raise TargetMismatch("connected database does not match the target")
        report = run_import(
            reader,
            writer_conn,
            owner_label=args.owner_label,
            account_key=key,
            household_slug=args.household_slug,
        )
    except (MissingSettings, TargetMismatch, MissingOwner) as exc:
        out(f"aborted: {exc}")
        return 2
    except _db_error_types() as exc:
        out(_describe(exc))
        return 1
    finally:
        for conn in (legacy_conn, writer_conn):
            if conn is not None:
                conn.close()
    for line in report.lines():
        out(line)
    if report.source_changed:
        return 3
    return (
        _publish_generations(args.owner_label, target, publisher_connect, out)
        if args.publish_generations
        else 0
    )


def _publish_generations(
    owner_label: str,
    target: str,
    connect: Callable[..., Any],
    out: Callable[[str], Any],
) -> int:
    """#1625: the separate, narrow publisher step after a committed import."""
    # pylint: disable-next=import-outside-toplevel
    from .publish import legacy_generations as lg  # noqa: PLC0415

    try:
        report = lg.run_for_owner(
            owner_label, apply=True, database=target, connect=connect
        )
    except (MissingSettings, TargetMismatch, lg.MissingOwner) as exc:
        out(f"aborted: {exc}")
        return 2
    except lg.PublishRefused as exc:
        # the import above is committed; the publish step wrote nothing
        out(f"legacy generations: refused: {exc.code} (published: 0)")
        return 2
    except lg.LegacyPublishError as exc:
        out(f"failed: {exc}")
        return 1
    except _db_error_types() as exc:
        out(_describe(exc))
        return 1
    for line in report.lines():
        out(line)
    return 0


if __name__ == "__main__":
    sys.exit(main())
