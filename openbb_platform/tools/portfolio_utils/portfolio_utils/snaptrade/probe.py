"""Owner-run, read-only SnapTrade capability probe (FS-004, #1544).

The owner runs this once at gate G1, after G0 consent, on the machine that
holds the Personal API key::

    python -m portfolio_utils.snaptrade.probe                      # dry run
    python -m portfolio_utils.snaptrade.probe --live
    # plus: --g0-consent <policy-version> --secret-file <path>

Without ``--live`` it is a dry run: it prints the planned operations and the
credential *presence* (it does not read the secret) and makes no call. A live
run needs the approved G0 policy version and the typed confirmation phrase,
both checked before the reader is built. The owner's consent row for that
version (owner ``IMPORT_WIZARD_OWNER_ID``) is looked up in the durable
consent store (``IMPORT_WIZARD_CONTROL_STORE=mysql``, the same
``consent_policies`` rows the import-wizard consent routes write) and must be
an unrevoked G0 approval, unexpired, for the current policy version
(:mod:`.g0_consent`, #1711). An in-memory or unreachable store refuses.

Safety properties:

* The key comes only from a secret file (``--secret-file`` or
  ``SNAPTRADE_SECRET_FILE``, JSON ``{"client_id", "consumer_key"}``) or the
  ``SNAPTRADE_CLIENT_ID`` / ``SNAPTRADE_CONSUMER_KEY`` environment variables.
  No argument accepts it and nothing prints it.
* Reads go only through :func:`~portfolio_utils.snaptrade.retry.build_reader`,
  so the $0 cost guard (narrowed to the probe operations) and the rate
  limiter run before every request is signed. ``--live --include-orders`` is
  refused: orders cannot be approved in the G0 consent (D6, #1711).
  The portal-session operation is never enabled.
* The output is a capability matrix safe to paste into a GitHub issue:
  accounts are letters (``A``, ``B``...). No broker free text is printed:
  account type, category and status map to fixed allowlisted tokens (exact
  match after normalising; anything else is ``other``) and the institution
  name is not shown. No id, number, name, symbol, amount or date is printed. Digits appear
  only as counts, ages in hours and history depth in whole months.
* Nothing is written: no database, no file (the consent store is only read).
  Errors print a category or an exception class name, never a message. The
  consent record id is never asked for or printed.
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import re
import sys
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, NoReturn, TextIO

from ..portfolio_db.operator_auth import configured_owner_id
from .credentials import PersonalApiKey
from .envelope import Freshness, IncompleteReason, ReadEnvelope, connection_disabled
from .errors import SnapTradeAdapterError
from .g0_consent import (
    G0ConsentRefused,
    consent_store_from_env,
    verify_g0_consent,
)
from .operations import ALLOWLIST
from .pagination import MAX_PAGES_CAP, fetch_snapshot, fetch_transactions
from .retry import ResilientReader, build_reader
from .transport import Transport

__all__ = [
    "CONFIRM_PHRASE",
    "PROBE_OPERATIONS",
    "Cell",
    "PersonalApiKey",
    "build_parser",
    "build_probe_reader",
    "main",
]

ENV_CLIENT_ID = "SNAPTRADE_CLIENT_ID"
ENV_CONSUMER_KEY = "SNAPTRADE_CONSUMER_KEY"  # noqa: S105  (a variable name)
ENV_SECRET_FILE = "SNAPTRADE_SECRET_FILE"  # noqa: S105  (a variable name)

CONFIRM_PHRASE = "PROBE READ-ONLY"

#: Reads the probe always makes. All GET, all in the FS-007 allowlist.
PROBE_OPERATIONS: tuple[str, ...] = (
    "list_accounts",
    "list_connections",
    "get_positions",
    "get_balances",
    "get_transactions",
)
#: Capability-gated (D6); sent only with ``--include-orders``.
ORDERS_OPERATION = "get_orders_all"

RESOURCES = ("positions", "balances", "activities", "orders", "options")
#: Consent resources (``approved_resources``) the probe reads. Orders can never
#: be approved (D6), so ``--live --include-orders`` is refused outright.
CONSENT_RESOURCES: tuple[str, ...] = (
    "accounts",
    "balances",
    "positions",
    "transactions",
)
ORDERS_RESOURCE = "orders"

EXIT_OK = 0
EXIT_PROBE_FAILED = 1
EXIT_REFUSED = 2
EXIT_NO_CREDENTIALS = 3

_CONSENT_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:#/-]{2,63}")
_CATEGORY_RE = re.compile(r"[a-z][a-z_]{0,39}")
_MAX_SECRET_BYTES = 64 * 1024
_PAGE_SIZE = 100
_DEFAULT_MAX_PAGES = 20


class CredentialError(Exception):
    """The credential is missing or unreadable. Messages are fixed text."""


# -- small, safe renderers ------------------------------------------------


#: Normalised broker account-type / category token -> rendered label. Exact
#: matches only; rendered labels are code-generated and carry no digits.
_ACCOUNT_TYPES: Mapping[str, str] = {
    "individual": "individual",
    "joint": "joint",
    "ira": "ira",
    "traditional_ira": "traditional_ira",
    "roth_ira": "roth_ira",
    "rollover_ira": "rollover_ira",
    "sep_ira": "sep_ira",
    "simple_ira": "simple_ira",
    "401k": "workplace_plan",
    "403b": "workplace_plan",
    "457b": "workplace_plan",
    "hsa": "hsa",  # codespell:ignore hsa
    "trust": "trust",
    "custodial": "custodial",
    "margin": "margin",
    "cash": "cash",
    "investment": "investment",
    "retirement": "retirement",
    "brokerage": "brokerage",
}
_STATUSES = frozenset({"open", "closed"})


def _token(value: Any) -> str | None:
    if not isinstance(value, str) or not value.strip():
        return None
    return re.sub(r"[\s-]+", "_", value.strip().lower())


def account_type(value: Any) -> str:
    """Map a broker account type/category to an allowlisted label or ``other``."""
    token = _token(value)
    if token is None:
        return "unknown"
    return _ACCOUNT_TYPES.get(token, "other")


def account_status(value: Any) -> str:
    """Map a broker account status to ``open``, ``closed`` or ``other``."""
    token = _token(value)
    if token is None:
        return "unknown"
    return token if token in _STATUSES else "other"


def _category(value: Any) -> str:
    if isinstance(value, str) and _CATEGORY_RE.fullmatch(value):
        return value
    return "other"


def account_label(index: int) -> str:
    """Return the letter label for the ``index``-th account (A..Z, AA..)."""
    label = ""
    n = index + 1
    while n:
        n, rem = divmod(n - 1, 26)
        label = chr(ord("A") + rem) + label
    return label


def _parse_instant(value: Any) -> float | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        if len(value) == 10:
            parsed = dt.datetime.fromisoformat(value).replace(tzinfo=dt.timezone.utc)
        else:
            parsed = dt.datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return None
    return parsed.timestamp()


def _age_hours(value: Any, now: float) -> int | None:
    instant = _parse_instant(value)
    if instant is None or instant > now:
        return None
    return int((now - instant) // 3600)


def _age_months(value: Any, now: float) -> int | None:
    """Whole calendar months since ``value``; coarse so no date is derivable."""
    instant = _parse_instant(value)
    if instant is None or instant > now:
        return None
    start = dt.datetime.fromtimestamp(instant, dt.timezone.utc)
    end = dt.datetime.fromtimestamp(now, dt.timezone.utc)
    months = (end.year - start.year) * 12 + end.month - start.month
    return months - (1 if end.day < start.day else 0)


def _get(node: Any, *keys: str) -> Any:
    for key in keys:
        if not isinstance(node, dict):
            return None
        node = node.get(key)
    return node


# -- the matrix -----------------------------------------------------------


@dataclass(frozen=True)
class Cell:  # pylint: disable=too-many-instance-attributes
    """One (account, resource) result. Holds counts and categories only."""

    state: str  # supported | partial | empty | unsupported | error | skipped
    count: int | None = None
    category: str | None = None
    freshness: str | None = None
    age_hours: int | None = None
    history_months: int | None = None
    fields: tuple[tuple[str, int], ...] = ()

    @property
    def support(self) -> str:
        """Return the FR-008 support state."""
        if self.state in ("supported", "partial"):
            return "verified-supported"
        if self.state == "unsupported":
            return "unsupported"
        return "unverified"  # empty is not proof of support (AT-05)


def _failure_cell(envelope: ReadEnvelope) -> Cell:
    category = _category(envelope.error_category)
    if IncompleteReason.FETCH_FAILED in envelope.reasons:
        state = "unsupported" if category == "forbidden" else "error"
    else:
        state = "error"
        category = _category(envelope.reasons[0].value if envelope.reasons else None)
    return Cell(state, category=category, freshness=envelope.freshness.value)


def _denied_cell(exc: SnapTradeAdapterError) -> Cell:
    return Cell("error", category=_category(getattr(exc, "category", None)))


def _positions_cells(
    reader: ResilientReader, account: Mapping[str, Any], disabled: bool | None
) -> tuple[Cell, Cell]:
    try:
        envelope = fetch_snapshot(
            reader, "get_positions", account["id"], connection_is_disabled=disabled
        )
    except SnapTradeAdapterError as exc:
        cell = _denied_cell(exc)
        return cell, cell
    if not envelope.is_complete:
        cell = _failure_cell(envelope)
        return cell, cell
    results = [r for r in envelope.data["results"] if isinstance(r, dict)]
    now = reader.now()
    as_of = envelope.data_as_of or _get(
        account, "sync_status", "holdings", "last_successful_sync"
    )
    with_lots = [r for r in results if "tax_lots" in r]
    fields = (
        ("cost_basis", sum(1 for r in results if r.get("cost_basis") is not None)),
        ("units", sum(1 for r in results if r.get("units") is not None)),
        ("tax_lots", len(with_lots)),
        (
            "lot_rows",
            sum(
                len(r["tax_lots"]) for r in with_lots if isinstance(r["tax_lots"], list)
            ),
        ),
    )
    base = Cell(
        "empty", freshness=envelope.freshness.value, age_hours=_age_hours(as_of, now)
    )
    positions = replace(
        base,
        state="supported" if results else "empty",
        count=len(results),
        fields=fields,
    )
    options = sum(1 for r in results if _get(r, "instrument", "kind") == "option")
    return positions, replace(
        base, state="supported" if options else "empty", count=options
    )


def _balances_cell(
    reader: ResilientReader, account: Mapping[str, Any], disabled: bool | None
) -> Cell:
    try:
        envelope = fetch_snapshot(
            reader, "get_balances", account["id"], connection_is_disabled=disabled
        )
    except SnapTradeAdapterError as exc:
        return _denied_cell(exc)
    if not envelope.is_complete:
        return _failure_cell(envelope)
    data = envelope.data
    cash = data.get("cash") if isinstance(data.get("cash"), list) else []
    power = data.get("buying_power")
    fields = (
        ("net_value", int(data.get("net_value") is not None)),
        ("cash_currencies", len(cash)),
        ("buying_power", len(power) if isinstance(power, list) else 0),
        ("margin", int(data.get("margin") is not None)),
    )
    return Cell(
        "supported",
        len(cash),
        freshness=envelope.freshness.value,
        age_hours=_age_hours(envelope.data_as_of, reader.now()),
        fields=fields,
    )


def _activities_cell(
    reader: ResilientReader,
    account: Mapping[str, Any],
    disabled: bool | None,
    max_pages: int,
) -> Cell:
    try:
        envelope = fetch_transactions(
            reader,
            account["id"],
            connection_is_disabled=disabled,
            page_size=_PAGE_SIZE,
            max_pages=max_pages,
        )
    except SnapTradeAdapterError as exc:
        return _denied_cell(exc)
    sync = _get(account, "sync_status", "transactions")
    now = reader.now()
    records = len(envelope.data) if isinstance(envelope.data, list) else 0
    base = Cell(
        "empty",
        records,
        freshness=envelope.freshness.value,
        age_hours=_age_hours(_get(sync, "last_successful_sync"), now),
        history_months=_age_months(_get(sync, "first_transaction_date"), now),
        fields=(
            ("pages", envelope.pages),
            ("expected", envelope.expected_total or 0),
        ),
    )
    if not envelope.is_complete:
        failed = _failure_cell(envelope)
        if records:  # rows already seen prove support; paging just stopped
            return replace(base, state="partial", category=failed.category)
        return replace(base, state=failed.state, category=failed.category)
    if records:
        return replace(base, state="supported")
    if _get(sync, "initial_sync_completed") is False:
        return replace(base, category="initial_sync_incomplete")
    return base


def _orders_cell(reader: ResilientReader, account: Mapping[str, Any]) -> Cell:
    try:
        attempt = reader.read(ORDERS_OPERATION, {"accountId": account["id"]})
    except SnapTradeAdapterError as exc:
        category = _category(
            getattr(exc, "last_category", None) or getattr(exc, "category", None)
        )
        state = "unsupported" if category == "forbidden" else "error"
        return Cell(state, category=category)
    data = attempt.result.data
    rows = data.get("results") if isinstance(data, dict) else data
    if not isinstance(rows, list):
        return Cell("error", category="malformed_page")
    return Cell("supported" if rows else "empty", len(rows))


@dataclass
class ProbeResult:
    """Everything the report prints. No raw value is kept."""

    accounts_cell: Cell
    connections: int | None
    accounts: list[dict[str, str]]
    cells: dict[tuple[str, str], Cell]


def run_probe(
    reader: ResilientReader, *, include_orders: bool, max_pages: int
) -> ProbeResult:
    """Run the read-only probe and reduce every response to a :class:`Cell`."""
    try:
        attempt = reader.read("list_accounts")
    except SnapTradeAdapterError as exc:
        category = getattr(exc, "last_category", None) or exc.category
        return ProbeResult(Cell("error", category=_category(category)), None, [], {})
    accounts = attempt.result.data
    if not isinstance(accounts, list) or not all(
        isinstance(a, dict) and isinstance(a.get("id"), str) for a in accounts
    ):
        return ProbeResult(Cell("error", category="malformed_payload"), None, [], {})
    try:
        connections: Any = reader.read("list_connections").result.data
    except SnapTradeAdapterError:
        connections = None
    conn_labels: dict[Any, str] = {}
    rows: list[dict[str, str]] = []
    cells: dict[tuple[str, str], Cell] = {}
    for index, account in enumerate(accounts):
        label = account_label(index)
        auth = account.get("brokerage_authorization")
        if auth not in conn_labels:
            conn_labels[auth] = account_label(len(conn_labels))
        disabled = (
            connection_disabled(connections, auth) if isinstance(auth, str) else None
        )
        rows.append(
            {
                "account": label,
                "kind": account_type(account.get("raw_type")),
                "category": account_type(account.get("account_category")),
                "status": account_status(account.get("status")),
                "connection": conn_labels[auth],
                "paper": "yes" if account.get("is_paper") is True else "no",
            }
        )
        positions, options = _positions_cells(reader, account, disabled)
        cells[(label, "positions")] = positions
        cells[(label, "balances")] = _balances_cell(reader, account, disabled)
        cells[(label, "activities")] = _activities_cell(
            reader, account, disabled, max_pages
        )
        cells[(label, "orders")] = (
            _orders_cell(reader, account)
            if include_orders
            else Cell("skipped", category="not_requested")
        )
        cells[(label, "options")] = options
    return ProbeResult(
        Cell("supported" if accounts else "empty", len(accounts)),
        len(connections) if isinstance(connections, list) else None,
        rows,
        cells,
    )


def _num(value: int | None) -> str:
    return "-" if value is None else str(int(value))


def render(result: ProbeResult, *, include_orders: bool) -> str:
    """Render the paste-safe Markdown report."""
    ops = [*PROBE_OPERATIONS, *([ORDERS_OPERATION] if include_orders else [])]
    accounts = result.accounts_cell
    lines = [
        "## SnapTrade capability probe (read-only)",
        "",
        "- mode: live, read-only, personal key",
        "- consent record: verified (approved, unexpired, current policy)",
        "- operations: " + ", ".join(ops),
        f"- accounts: {_num(accounts.count)}",
    ]
    if result.connections is not None:
        lines.append(f"- connections: {result.connections}")
    if accounts.state == "error":
        lines.append(f"- accounts read: error ({accounts.category})")
        return "\n".join(lines) + "\n"
    lines += [
        "",
        "### Accounts",
        "",
        "| account | kind | category | status | connection | paper |",
        "| --- | --- | --- | --- | --- | --- |",
    ]
    for row in result.accounts:
        lines.append("| " + " | ".join(row.values()) + " |")
    lines += [
        "",
        "### Matrix",
        "",
        "| account | " + " | ".join(RESOURCES) + " |",
        "| --- |" + " --- |" * len(RESOURCES),
    ]
    for row in result.accounts:
        label = row["account"]
        states = [result.cells[(label, r)].state for r in RESOURCES]
        lines.append(f"| {label} | " + " | ".join(states) + " |")
    lines += [
        "",
        "### Detail",
        "",
        "| account | resource | state | support | count | category | freshness "
        "| age_hours | history_months | fields |",
        "| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |",
    ]
    for row in result.accounts:
        label = row["account"]
        for resource in RESOURCES:
            cell = result.cells[(label, resource)]
            fields = " ".join(f"{k}={int(v)}" for k, v in cell.fields) or "-"
            lines.append(
                "| "
                + " | ".join(
                    (
                        label,
                        resource,
                        cell.state,
                        cell.support,
                        _num(cell.count),
                        cell.category or "-",
                        cell.freshness or "-",
                        _num(cell.age_hours),
                        _num(cell.history_months),
                        fields,
                    )
                )
                + " |"
            )
    lines += [
        "",
        "States: supported, partial (rows seen, paging stopped early), empty "
        "(no rows; not proof of support), unsupported (forbidden), error, "
        "skipped. Freshness values: " + ", ".join(f.value for f in Freshness) + ".",
    ]
    return "\n".join(lines) + "\n"


# -- credentials ----------------------------------------------------------


def _secret_path(args: argparse.Namespace, environ: Mapping[str, str]) -> str | None:
    return args.secret_file or environ.get(ENV_SECRET_FILE) or None


def credential_source(
    args: argparse.Namespace, environ: Mapping[str, str]
) -> str | None:
    """Return where the credential would come from, without reading it."""
    path = _secret_path(args, environ)
    if path:
        return "secret file" if Path(path).is_file() else None
    if environ.get(ENV_CLIENT_ID) and environ.get(ENV_CONSUMER_KEY):
        return "environment"
    return None


def load_credentials(
    args: argparse.Namespace, environ: Mapping[str, str]
) -> PersonalApiKey:
    """Load the Personal API key. Errors are fixed text, never content."""
    path = _secret_path(args, environ)
    if path:
        try:
            with open(path, "rb") as handle:
                raw = handle.read(_MAX_SECRET_BYTES + 1)
        except OSError:
            raise CredentialError("secret file is not readable") from None
        if len(raw) > _MAX_SECRET_BYTES:
            raise CredentialError("secret file is too large")
        try:
            data = json.loads(raw.decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            raise CredentialError("secret file is not valid JSON") from None
        if not isinstance(data, dict):
            raise CredentialError("secret file must hold a JSON object")
        client_id, key = data.get("client_id"), data.get("consumer_key")
    else:
        client_id, key = environ.get(ENV_CLIENT_ID), environ.get(ENV_CONSUMER_KEY)
    if not (isinstance(client_id, str) and isinstance(key, str)):
        raise CredentialError("credential is not configured")
    try:
        return PersonalApiKey(client_id=client_id, consumer_key=key)
    except ValueError:
        raise CredentialError("credential is not configured") from None


# -- CLI ------------------------------------------------------------------


def _max_pages(text: str) -> int:
    try:
        value = int(text)
    except ValueError:
        raise argparse.ArgumentTypeError("must be an integer") from None
    if not 1 <= value <= MAX_PAGES_CAP:
        raise argparse.ArgumentTypeError("out of range")
    return value


class _QuietParser(argparse.ArgumentParser):
    """Argument parser whose errors never echo the offending values.

    A key pasted as an argument by mistake must not land in the terminal.
    """

    def error(self, message: str) -> NoReturn:  # noqa: ARG002
        """Exit with a generic message (the argparse text quotes values)."""
        self.print_usage(sys.stderr)
        sys.stderr.write(f"{self.prog}: error: invalid arguments (values not shown)\n")
        raise SystemExit(EXIT_REFUSED)


def build_parser() -> argparse.ArgumentParser:
    """Return the argument parser. No option can carry the key."""
    parser = _QuietParser(
        prog="python -m portfolio_utils.snaptrade.probe",
        description="Read-only SnapTrade capability probe (dry run by default).",
        allow_abbrev=False,
    )
    parser.add_argument(
        "--live", action="store_true", help="make the live read-only calls"
    )
    parser.add_argument(
        "--g0-consent",
        metavar="POLICY_VERSION",
        help=(
            "approved G0 policy version; required with --live (the consent "
            "row of owner $IMPORT_WIZARD_OWNER_ID is looked up)"
        ),
    )
    parser.add_argument(
        "--secret-file",
        metavar="PATH",
        help=f"JSON file with client_id and consumer_key (or ${ENV_SECRET_FILE})",
    )
    parser.add_argument(
        "--include-orders",
        action="store_true",
        help="also plan orders (dry run only; refused with --live: orders "
        "cannot be approved)",
    )
    parser.add_argument(
        "--max-pages",
        type=_max_pages,
        default=_DEFAULT_MAX_PAGES,
        help="transaction pages per account (page size is fixed)",
    )
    return parser


def build_probe_reader(  # pylint: disable=too-many-arguments
    credentials: PersonalApiKey,
    *,
    include_orders: bool,
    transport: Transport | None = None,
    clock: Callable[[], float] | None = None,
    sleep: Callable[[float], None] | None = None,
) -> ResilientReader:
    """Build the standard reader with the cost guard narrowed to probe ops."""
    ops = set(PROBE_OPERATIONS)
    if include_orders:
        ops.add(ORDERS_OPERATION)
    return build_reader(
        credentials,
        transport=transport,
        clock=clock,
        sleep=sleep,
        also_block=sorted(set(ALLOWLIST) - ops),
        capabilities=("orders",) if include_orders else (),
    )


_FROM_ENV: Any = object()  # sentinel: build the consent store from the env


def _g0_refusal(
    store: Any,
    args: argparse.Namespace,
    environ: Mapping[str, str],
    clock: Callable[[], float] | None,
) -> str | None:
    """Return a fixed refusal token, or ``None`` when the G0 record verifies."""
    if args.include_orders:
        # orders are never approvable (D6): refuse before the store is asked
        return "orders_not_approvable"
    try:
        if store is _FROM_ENV:
            store = consent_store_from_env(environ)
        now = (
            dt.datetime.fromtimestamp(clock(), dt.timezone.utc)
            if clock is not None
            else dt.datetime.now(dt.timezone.utc)
        )
        verify_g0_consent(
            store,
            configured_owner_id(environ),
            args.g0_consent,
            now=now,
            required_resources=CONSENT_RESOURCES,
        )
    except G0ConsentRefused as exc:
        return exc.reason
    except Exception:  # pylint: disable=broad-exception-caught
        return "store_unavailable"
    return None


def _plan(args: argparse.Namespace) -> list[str]:
    ops = [*PROBE_OPERATIONS, *([ORDERS_OPERATION] if args.include_orders else [])]
    return [f"  {op}: {ALLOWLIST[op].method} {ALLOWLIST[op].path}" for op in ops]


def main(  # pylint: disable=too-many-arguments,too-many-return-statements
    argv: Sequence[str] | None = None,
    *,
    stdin: TextIO | None = None,
    stdout: TextIO | None = None,
    stderr: TextIO | None = None,
    environ: Mapping[str, str] | None = None,
    transport: Transport | None = None,
    clock: Callable[[], float] | None = None,
    sleep: Callable[[float], None] | None = None,
    consent_store: Any = _FROM_ENV,
) -> int:
    """Run the probe CLI. Returns the process exit code.

    ``consent_store`` (tests) replaces the store built from the environment;
    it needs a ``consent_record_for(owner_id, provider, version)`` method.
    """
    stdin = stdin or sys.stdin
    stdout = stdout or sys.stdout
    stderr = stderr or sys.stderr
    environ = os.environ if environ is None else environ
    args = build_parser().parse_args(argv)
    consent_ok = bool(args.g0_consent) and bool(_CONSENT_RE.fullmatch(args.g0_consent))
    if not args.live:
        source = credential_source(args, environ)
        stdout.write(
            "SnapTrade capability probe: dry run, no network call made.\n"
            "Planned read-only operations (through the cost guard):\n"
            + "\n".join(_plan(args))
            + f"\nCredential: {'configured (' + source + ')' if source else 'not configured'}\n"
            f"G0 consent record: {'provided' if consent_ok else 'missing'}"
            " (required with --live)\n"
        )
        return EXIT_OK
    if not consent_ok:
        stderr.write(
            "Refused: --live needs a valid G0 consent record id (--g0-consent). "
            "No SnapTrade call made.\n"
        )
        return EXIT_REFUSED
    refusal = _g0_refusal(consent_store, args, environ, clock)
    if refusal is not None:
        stderr.write(
            f"Refused: the G0 consent record did not verify ({refusal}). "
            "It must be the configured owner's unrevoked G0 approval in the "
            "durable consent store, "
            "unexpired, for the current policy version, approving every resource "
            "read (orders cannot be approved). No SnapTrade call made.\n"
        )
        return EXIT_REFUSED
    try:
        credentials = load_credentials(args, environ)
    except CredentialError as exc:
        stderr.write(
            f"Credential not configured or unusable: {exc}. "
            "No SnapTrade call made.\n"
        )
        return EXIT_NO_CREDENTIALS
    stderr.write(
        "About to make these live read-only SnapTrade calls:\n"
        + "\n".join(_plan(args))
        + f"\nType {CONFIRM_PHRASE} to continue: "
    )
    stderr.flush()
    if stdin.readline().rstrip("\r\n") != CONFIRM_PHRASE:
        stderr.write("\nAborted: confirmation did not match. No SnapTrade call made.\n")
        return EXIT_REFUSED
    try:
        reader = build_probe_reader(
            credentials,
            include_orders=args.include_orders,
            transport=transport,
            clock=clock,
            sleep=sleep,
        )
        result = run_probe(
            reader, include_orders=args.include_orders, max_pages=args.max_pages
        )
    except Exception as exc:  # pylint: disable=broad-exception-caught
        stderr.write(f"Probe failed: internal error ({type(exc).__name__}).\n")
        stdout.write(f"- probe: failed ({type(exc).__name__})\n")
        return EXIT_PROBE_FAILED
    stdout.write(render(result, include_orders=args.include_orders))
    return EXIT_PROBE_FAILED if result.accounts_cell.state == "error" else EXIT_OK


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
