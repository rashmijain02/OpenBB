"""Source-mirror repository for ``openbb_snaptrade_cache`` (FS-013, #1554).

Writes SnapTrade fetch batches into the append-only mirror created by
``migrate_source_mirror`` (FS-010) and rebuilds typed rows from the stored
payloads (AT-29). Design: ``specs/gh-1540-m1-offline-contract/data-model.md``
section 2; PRD 13.7 and 15.4.

Invariants
----------
* **Atomic batches.** One fetch batch (its full page set, the encrypted
  payloads, their observations, the typed child rows and the completeness
  record in ``source_fetch_coverage``) is written on ONE connection in ONE
  transaction. The batch is sealed (``committed_at``) as the last statement
  before the single COMMIT. Any failure rolls everything back.
* **Partial sets are never complete.** A batch is ``complete`` only when the
  adapter says so, the page count equals the provider's expected count and
  every page normalizes. Otherwise it is stored as ``incomplete`` or
  ``quarantined`` evidence without typed rows. A sync run is marked complete
  only when all of its batches are complete.
* **Encrypted, content-addressed payloads.** Each page is stored as AES-256-GCM
  ciphertext (``cryptography``), addressed by HMAC-SHA-256 under a separate
  local key, so small financial payloads cannot be confirmed by guessing.
  Keys come only from the caller's :class:`KeyProvider`: this module reads no
  key from code, files or the environment. Identical pages deduplicate; every
  observation is kept.
* **No credentials at rest.** Auth headers, signatures, portal tokens, session
  ids and signed URLs are stripped from payloads and refused in request
  parameters. Unknown provider fields are otherwise retained verbatim
  (numbers keep their exact digits).
* **Durable.** No TTL and no deletion: this module issues INSERT, SELECT and
  the column UPDATEs the ``pdp_sync_writer`` role holds (privileges.md). A
  storage threshold pauses sync with an explicit error instead.
* Parameterised SQL only; identifiers are module constants. Logs and errors
  carry ids of the run/batch, counts and error classes, never values.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import logging
import re
import secrets
import uuid
import zlib
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from typing import Any, Protocol
from urllib.parse import unquote_plus

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from ..snaptrade_normalize import (
    NORMALIZER_VERSION,
    NormalizationError,
    normalize_balances,
    normalize_positions,
)
from ..snaptrade_normalize.types import Amount, FieldState
from . import migrate_source_mirror as mm

logger = logging.getLogger(__name__)

TARGET_DATABASE = mm.TARGET_DATABASE
STRIPPED_MARKER = "[stripped]"
PAYLOAD_FORMAT = b"\x01"  # 1 = zlib + AES-256-GCM, 12-byte nonce prefix
_AAD_PREFIX = b"openbb_snaptrade_cache/source_payloads/v1|"
_RID_MAX = 128
# An erased payload stays as a tombstone under its UNIQUE content address. An
# identical page fetched later is stored as a fresh row under the next
# generation's address (domain-separated HMAC); this bounds the search.
MAX_PAYLOAD_GENERATIONS = 32
_GENERATION_PREFIX = b"\x00openbb_snaptrade_cache/payload-generation|"

# Resource -> allowlisted adapter operation ids (FS-007 ``operations.ALLOWLIST``).
RESOURCE_OPERATIONS: Mapping[str, frozenset[str]] = {
    "positions_all": frozenset({"get_positions"}),
    "balances_v2": frozenset({"get_balances"}),
    # Page evidence without typed rows (FS-024 shadow sync, record_observation).
    "accounts": frozenset({"list_accounts"}),
    "connections": frozenset({"list_connections"}),
    "transactions": frozenset({"get_transactions", "get_activities"}),
}

# FS-024: run states a live worker holds, states a worker may close a run into,
# and the coverage states an observation may record.
ACTIVE_RUN_STATES = ("fetching", "validating")
CLOSE_STATES = frozenset({"incomplete", "failed", "cancelled", "paused"})
OBSERVATION_STATES = frozenset(
    {"complete", "verified_empty", "incomplete", "unsupported", "unverified", "error"}
)
_WATERMARK_STATES = frozenset({"complete", "verified_empty"})
DEFAULT_STALE_RUN_SECONDS = 900

# ---- errors ------------------------------------------------------------------


class MirrorError(Exception):
    """Base error. ``error_class`` is a short, value-free category."""

    error_class = "mirror_error"

    def __init__(self, message: str, error_class: str | None = None) -> None:
        super().__init__(message)
        if error_class:
            self.error_class = error_class


class MirrorTargetError(MirrorError):
    """The connection does not resolve to ``openbb_snaptrade_cache``."""

    error_class = "target_refused"


class MirrorWriteError(MirrorError):
    """A database statement failed; the transaction was rolled back."""

    error_class = "database_error"


class SanitizationError(MirrorError, ValueError):
    """A page or its request parameters may not be stored."""

    error_class = "sanitization"


class StorageThresholdExceeded(MirrorError):
    """Mirror storage reached the configured safety threshold: sync paused."""

    error_class = "storage_threshold"


class IncompleteSyncRun(MirrorError):
    """A sync run cannot be marked complete: a batch is missing or partial."""

    error_class = "incomplete"


class SyncRunInFlight(MirrorError):
    """Another live run already holds this binding (single flight, FS-024)."""

    error_class = "in_flight"


class CommitVetoed(MirrorError):
    """The caller's pre-commit check said stop: the write was rolled back."""

    error_class = "commit_vetoed"

    def __init__(self, reason: str) -> None:
        """Keep the caller's reason code (e.g. ``paused``, ``stale_epoch``)."""
        super().__init__(
            "write vetoed immediately before commit; rolled back", "commit_vetoed"
        )
        self.reason = reason


class PayloadIntegrityError(MirrorError):
    """A stored payload cannot be decrypted or does not match its address."""

    error_class = "payload_integrity"


# ---- keys and cipher ---------------------------------------------------------


class KeyProvider(Protocol):
    """Caller-supplied key material (owner secret store). Never defaulted."""

    def active_key_id(self) -> str:
        """Key id used for new payloads (``[A-Za-z0-9._-]{1,32}``)."""

    def encryption_key(self, key_id: str) -> bytes:
        """32-byte AES-256 key for ``key_id`` (old ids stay readable)."""

    def addressing_key(self) -> bytes:
        """At least 32 bytes; HMAC key for content addresses (stable)."""


_KEY_ID = re.compile(r"[A-Za-z0-9._-]{1,32}")


class PayloadCipher:
    """AES-256-GCM sealing and HMAC-SHA-256 addressing of payload bytes."""

    def __init__(self, keys: KeyProvider) -> None:
        """Validate the provider's keys up front."""
        if keys is None:
            raise TypeError("a KeyProvider is required")
        self._keys = keys
        key_id = keys.active_key_id()
        if not isinstance(key_id, str) or not _KEY_ID.fullmatch(key_id):
            raise ValueError("invalid active key id")
        self._check_enc(keys.encryption_key(key_id))
        addr = keys.addressing_key()
        if not isinstance(addr, bytes) or len(addr) < 32:
            raise ValueError("addressing key must be at least 32 bytes")

    @staticmethod
    def _check_enc(key: bytes) -> bytes:
        if not isinstance(key, bytes) or len(key) != 32:
            raise ValueError("encryption key must be 32 bytes (AES-256)")
        return key

    @property
    def key_id(self) -> str:
        """Key id for new payloads."""
        return self._keys.active_key_id()

    def address(self, plaintext: bytes, generation: int = 0) -> str:
        """Content address: lower-case hex HMAC-SHA-256.

        Generation 0 addresses the bytes themselves. A later generation (used
        only after the earlier address was erased) is domain-separated by a
        prefix that canonical JSON can never start with.
        """
        if generation:
            if not 0 < generation <= MAX_PAYLOAD_GENERATIONS:
                raise ValueError("payload generation out of range")
            plaintext = (
                _GENERATION_PREFIX + str(generation).encode("ascii") + b"|" + plaintext
            )
        return hmac.new(self._keys.addressing_key(), plaintext, "sha256").hexdigest()

    def matches_address(self, plaintext: bytes, content_hmac: str) -> bool:
        """Check ``content_hmac`` is an address of ``plaintext`` (any generation)."""
        return any(
            hmac.compare_digest(self.address(plaintext, gen), content_hmac)
            for gen in range(MAX_PAYLOAD_GENERATIONS + 1)
        )

    def mac(self, text: str) -> str:
        """HMAC over a short ASCII string (payload-set addressing)."""
        return self.address(text.encode("ascii"))

    @staticmethod
    def _aad(key_id: str, content_hmac: str) -> bytes:
        return _AAD_PREFIX + f"{key_id}|{content_hmac}".encode("ascii")

    def seal(self, plaintext: bytes, content_hmac: str) -> tuple[str, bytes]:
        """Return ``(key_id, blob)``; the blob binds key id and address."""
        key_id = self.key_id
        aead = AESGCM(self._check_enc(self._keys.encryption_key(key_id)))
        nonce = secrets.token_bytes(12)  # 96-bit random GCM nonce
        body = aead.encrypt(
            nonce, zlib.compress(plaintext, 6), self._aad(key_id, content_hmac)
        )
        return key_id, PAYLOAD_FORMAT + nonce + body

    def open(self, blob: bytes, key_id: str, content_hmac: str) -> bytes:
        """Decrypt and verify against the stored address, or raise."""
        try:
            blob = bytes(blob)
            if blob[:1] != PAYLOAD_FORMAT or len(blob) < 1 + 12 + 16:
                raise PayloadIntegrityError("unknown payload format")
            key = self._check_enc(self._keys.encryption_key(key_id))
            packed = AESGCM(key).decrypt(
                blob[1:13], blob[13:], self._aad(key_id, content_hmac)
            )
            plaintext = zlib.decompress(packed)
        except PayloadIntegrityError:
            raise
        except (InvalidTag, KeyError, ValueError, zlib.error) as exc:
            raise PayloadIntegrityError(
                f"payload cannot be decrypted ({type(exc).__name__})"
            ) from None
        if not self.matches_address(plaintext, content_hmac):
            raise PayloadIntegrityError("payload does not match its content address")
        return plaintext


# ---- sanitising and canonical JSON -------------------------------------------

_DENY_KEYS = frozenset(
    {
        "authorization",
        "proxyauthorization",
        "cookie",
        "setcookie",
        "signature",
        "timestamp",
        "clientid",
        "consumerkey",
        "usersecret",
        "userid",
        "apikey",
        "secret",
        "password",
        "sessionid",
        "redirecturi",
        "redirecturl",
        "loginlink",
        "loginredirecturi",
        "portalurl",
        "token",
    }
)
_DENY_SUFFIXES = ("token", "secret", "signature", "password", "apikey")
# URL / query-string parameters: everything denied as a dict key, plus names
# that only mean "credential" inside a signed or session URL.
_URL_DENY_KEYS = frozenset(
    {
        "sig",
        "se",
        "sp",
        "sv",
        "policy",
        "expires",
        "code",
        "session",
        "jsessionid",
        "phpsessid",
        "keypairid",
        "key",
        "auth",
    }
)
_URL_DENY_SUFFIXES = ("credential", "credentials")
# A parameter name: text between a separator (or the start) and ``=``.
_PARAM_NAME = re.compile(r"(?:^|[?&#;])([^=?&#;]*)=")
_DECODE_PASSES = 4  # percent-decoding depth scanned for nested URLs
_AUTH_VALUE = re.compile(r"^\s*(bearer|basic|digest|hmac)\s+\S+", re.IGNORECASE)


def _norm_key(key: str) -> str:
    return re.sub(r"[^a-z0-9]", "", key.lower())


def _denied_key(key: str) -> bool:
    norm = _norm_key(key)
    return norm in _DENY_KEYS or norm.endswith(_DENY_SUFFIXES)


def _param_name(raw: str) -> str | None:
    """Percent-decode a parameter name (repeatedly, for double encoding).

    ``None`` when the name still decodes after ``_DECODE_PASSES`` passes: the
    caller treats that as denied (fail closed).
    """
    name = raw
    for _ in range(_DECODE_PASSES):
        decoded = unquote_plus(name)
        if decoded == name:
            return _norm_key(name)
        name = decoded
    return _norm_key(name) if unquote_plus(name) == name else None


def _denied_param(raw: str) -> bool:
    norm = _param_name(raw)
    if norm is None:
        return True
    return (
        norm in _DENY_KEYS
        or norm.endswith(_DENY_SUFFIXES)
        or norm in _URL_DENY_KEYS
        or norm.endswith(_URL_DENY_SUFFIXES)
    )


def _denied_value(value: str) -> bool:
    """Auth header value, or a URL/query/fragment carrying a credential param.

    Every ``name=`` after ``?``, ``&``, ``#`` or ``;`` (or at the start) is
    checked with the same normalisation as dict keys, so ``userSecret``,
    ``client_id``, ``access_token`` and ``jsessionid`` are caught whatever the
    case, separators, leading whitespace or percent-encoding of the name.
    The text is scanned again after each percent-decoding pass (up to
    ``_DECODE_PASSES``), so a credential inside an encoded nested URL is
    caught too. Each pass is one linear regex scan. Text that still decodes
    after the last pass is treated as denied (fail closed).
    """
    text = value
    for _ in range(_DECODE_PASSES + 1):
        stripped = text.strip()
        if _AUTH_VALUE.match(stripped):
            return True
        if any(_denied_param(name) for name in _PARAM_NAME.findall(stripped)):
            return True
        decoded = unquote_plus(text)
        if decoded == text:
            return False
        text = decoded
    return True  # still decoding after the last pass: fail closed


def _strip(obj: Any, counter: list[int]) -> Any:
    """Copy of ``obj`` without credential keys or signed URLs; refuse floats."""
    if isinstance(obj, Mapping):
        out = {}
        for key, value in obj.items():
            if not isinstance(key, str):
                raise SanitizationError("payload object keys must be strings")
            if _denied_key(key):
                counter[0] += 1
                continue
            out[key] = _strip(value, counter)
        return out
    if isinstance(obj, (list, tuple)):
        return [_strip(v, counter) for v in obj]
    if isinstance(obj, str):
        if _denied_value(obj):
            counter[0] += 1
            return STRIPPED_MARKER
        return obj
    if isinstance(obj, float):
        raise SanitizationError("payload numbers must be exact (Decimal), not float")
    if obj is None or isinstance(obj, (bool, int, Decimal)):
        if isinstance(obj, Decimal) and not obj.is_finite():
            raise SanitizationError("payload numbers must be finite")
        return obj
    raise SanitizationError(f"unsupported payload value type {type(obj).__name__}")


def _reject_constant(name: str) -> Any:
    raise SanitizationError(f"non-finite JSON constant {name}")


def parse_json(raw: bytes | str) -> Any:
    """Parse JSON text keeping exact decimals (never float)."""
    try:
        return json.loads(raw, parse_float=Decimal, parse_constant=_reject_constant)
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise SanitizationError(f"page is not JSON ({type(exc).__name__})") from None


def canonical_json(obj: Any) -> bytes:
    """Deterministic UTF-8 JSON: sorted keys, no spaces, decimals verbatim."""
    parts: list[str] = []

    def emit(value: Any) -> None:
        if isinstance(value, Mapping):
            parts.append("{")
            for i, key in enumerate(sorted(value)):
                if i:
                    parts.append(",")
                parts.append(json.dumps(key, ensure_ascii=False))
                parts.append(":")
                emit(value[key])
            parts.append("}")
        elif isinstance(value, list):
            parts.append("[")
            for i, item in enumerate(value):
                if i:
                    parts.append(",")
                emit(item)
            parts.append("]")
        elif isinstance(value, Decimal):
            parts.append(str(value))
        elif value is None or isinstance(value, (bool, int, str)):
            parts.append(json.dumps(value, ensure_ascii=False))
        else:  # pragma: no cover - _strip already refused it
            raise SanitizationError("unsupported value in canonical JSON")

    emit(obj)
    return "".join(parts).encode("utf-8")


def _check_request_params(params: Mapping[str, Any]) -> dict[str, Any]:
    clean: dict[str, Any] = {}
    for key, value in params.items():
        if not isinstance(key, str) or _denied_key(key):
            raise SanitizationError("request parameter name is not storable")
        if not (value is None or isinstance(value, (str, int, bool))):
            raise SanitizationError("request parameter values must be scalars")
        if isinstance(value, str) and _denied_value(value):
            raise SanitizationError("request parameter value is not storable")
        clean[key] = value
    return clean


# ---- inputs and results ------------------------------------------------------


@dataclass(frozen=True)
class Page:
    """One provider response page. ``body`` is JSON text or parsed JSON."""

    body: bytes | str | Mapping[str, Any] | list[Any] = field(repr=False)
    operation: str
    request_params: Mapping[str, Any] = field(default_factory=dict, repr=False)
    media_type: str = "application/json"


@dataclass(frozen=True)
class FetchCompleteness:
    """What the adapter knows about the page set it fetched."""

    complete: bool
    expected_pages: int
    initial_sync_state: str = "unknown"  # pending | in_progress | done | unknown


@dataclass(frozen=True)
class StoragePolicy:
    """Pause new syncs once the mirror uses ``pause_ratio`` of its capacity."""

    capacity_bytes: int
    pause_ratio: Decimal = Decimal("0.90")

    def __post_init__(self) -> None:
        """Validate the policy."""
        if self.capacity_bytes <= 0:
            raise ValueError("capacity_bytes must be positive")
        if not Decimal(0) < Decimal(self.pause_ratio) <= Decimal(1):
            raise ValueError("pause_ratio must be in (0, 1]")

    def exceeded(self, used_bytes: int) -> bool:
        """Return True when ``used_bytes`` reached the threshold."""
        return Decimal(used_bytes) >= Decimal(self.capacity_bytes) * Decimal(
            self.pause_ratio
        )


@dataclass(frozen=True)
class BatchResult:
    """Outcome of one batch write (ids and counts only)."""

    batch_id: str
    completion_state: str
    page_count: int
    row_count: int
    payloads_new: int
    payloads_reused: int
    stripped_fields: int
    error_class: str | None = None

    @property
    def success(self) -> bool:
        """True only for a complete (or verified empty) batch."""
        return self.completion_state in ("complete", "complete_empty")


@dataclass(frozen=True)
class ObservationResult:
    """Outcome of one page observation (ids and counts only)."""

    coverage_state: str
    page_count: int
    payloads_new: int
    payloads_reused: int
    stripped_fields: int


@dataclass(frozen=True)
class StoredPage:
    """A decrypted page (restricted: payload-reader use only)."""

    locator: str
    operation: str
    plaintext: bytes = field(repr=False)


@dataclass(frozen=True)
class RebuildResult:
    """Typed rows re-derived from stored payloads only (AT-29)."""

    batch_id: str
    resource: str
    rows: tuple[dict[str, Any], ...] = field(repr=False)
    content_sha256: str
    matches_stored: bool


@dataclass
class _Prepared:
    locator_index: int
    operation: str
    media_type: str
    request_params: dict[str, Any]
    parsed: Any
    plaintext: bytes
    content_hmac: str


# ---- typed row builders (normalizers -> mirror rows) -------------------------


def _amount_cols(name: str, amount: Amount) -> dict[str, Any]:
    return {name: amount.value, f"{name}_state": amount.state.value}


def _positions_rows(account_id: str, bodies: list[Any]) -> list[dict[str, Any]]:
    first = bodies[0]
    if len(bodies) > 1:  # several pages: one generation, results concatenated
        results: list[Any] = []
        for body in bodies:
            page_results = body.get("results") if isinstance(body, Mapping) else None
            if not isinstance(page_results, list):
                raise NormalizationError("positions.results", "expected_array")
            results.extend(page_results)
        first = {**first, "results": results}
    snap = normalize_positions(account_id, first)
    rows: list[dict[str, Any]] = []
    seen: dict[str, int] = {}
    for pos in snap.positions:
        ins = pos.instrument
        if ins.kind == "cash":
            rid = f"cash:{ins.provider_instrument_id}"
        else:
            rid = (
                ins.provider_instrument_id
                or ins.identity_key
                or f"unresolved:{ins.kind}"
            )
        if len(rid) > _RID_MAX:
            raise NormalizationError("instrument.id", "schema_capacity_exceeded")
        seen[rid] = seen.get(rid, 0) + 1
        absent = sorted(
            name
            for name, amt in (
                ("units", pos.quantity),
                ("price", pos.price),
                ("cost_basis", pos.cost_basis),
            )
            if amt.state is FieldState.ABSENT
        )
        rows.append(
            {
                "remote_instrument_id": rid,
                "position_discriminator": "" if seen[rid] == 1 else f"#{seen[rid]}",
                **_amount_cols("units", pos.quantity),
                **_amount_cols("price", pos.price),
                **_amount_cols("cost_basis_reported", pos.cost_basis),
                # per-unit vs total is confirmed at G1 (data-model P4)
                "cost_basis_semantics": "unknown",
                "currency": pos.currency,
                "cash_equivalent": (
                    None if pos.cash_equivalent is None else int(pos.cash_equivalent)
                ),
                "absent_fields": json.dumps(absent),
            }
        )
    return rows


def _balances_rows(account_id: str, bodies: list[Any]) -> list[dict[str, Any]]:
    if len(bodies) != 1:
        raise NormalizationError("balances", "expected_single_page")
    bal = normalize_balances(bodies[0])
    if bal.account_id != account_id:
        raise NormalizationError("balances.account_id", "account_mismatch")
    rows = [
        {
            "component": "net_value",
            "currency": bal.net_value_currency,
            **_amount_cols("amount", bal.net_value),
        }
    ]
    for component, section in (
        ("cash", bal.cash),
        ("buying_power", bal.buying_power),
        ("margin.loan_balances", bal.margin_loans),
    ):
        if section.state is not FieldState.VALUE:
            rows.append(
                {
                    "component": component,
                    "currency": "XXX",
                    "amount": None,
                    "amount_state": section.state.value,
                }
            )
            continue
        seen: dict[str, int] = {}
        for item in section.items:
            seen[item.currency] = seen.get(item.currency, 0) + 1
            name = (
                component
                if seen[item.currency] == 1
                else (f"{component}#{seen[item.currency]}")
            )
            rows.append(
                {
                    "component": name,
                    "currency": item.currency,
                    **_amount_cols("amount", item.amount),
                }
            )
    return rows


_BUILDERS: Mapping[
    str, tuple[str, Callable[[str, list[Any]], list[dict[str, Any]]]]
] = {
    "positions_all": ("source_position_snapshots", _positions_rows),
    "balances_v2": ("source_balance_snapshots", _balances_rows),
}


def _canon_value(value: Any) -> Any:
    if isinstance(value, Decimal):
        return format(value, "f")
    return value


def typed_content_sha256(resource: str, rows: Sequence[Mapping[str, Any]]) -> str:
    """Hash over the typed child rows of a batch (rebuild check, AT-29)."""
    body = json.dumps(
        {
            "normalizer": NORMALIZER_VERSION,
            "resource": resource,
            "rows": [{k: _canon_value(v) for k, v in r.items()} for r in rows],
        },
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=True,
    )
    return hashlib.sha256(body.encode("ascii")).hexdigest()


# ---- repository --------------------------------------------------------------


def _now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S.%f")


def _new_id() -> str:
    return str(uuid.uuid4())


def _db_text(value: datetime) -> str:
    return value.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M:%S.%f")


def to_utc(value: Any) -> datetime | None:
    """Return a DB timestamp (``datetime`` or text) as an aware UTC datetime."""
    if value is None:
        return None
    if isinstance(value, datetime):
        dt = value
    elif isinstance(value, str):
        try:
            dt = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
        except ValueError:
            return None
    else:
        return None
    return dt.replace(tzinfo=timezone.utc) if dt.tzinfo is None else dt


#: MySQL errors that mean "another transaction holds the lock": deadlock
#: (1213) and lock-wait timeout (1205).
LOCK_CONFLICT_ERRNOS = frozenset({1205, 1213})


def _lock_conflict(exc: BaseException) -> bool:
    """Return True for a driver error carrying a lock-conflict errno."""
    args = getattr(exc, "args", ())
    return bool(args) and isinstance(args[0], int) and args[0] in LOCK_CONFLICT_ERRNOS


def _veto(before_commit: Callable[[], str | None] | None) -> None:
    """Run the caller's last check inside the write transaction, pre-COMMIT."""
    if before_commit is None:
        return
    reason = before_commit()
    if reason is not None:
        raise CommitVetoed(reason)


def _claim_lock_name(binding_id: str) -> str:
    """Server-wide advisory lock name for one binding's claim (<= 64 chars)."""
    digest = hashlib.sha256(binding_id.encode("utf-8")).hexdigest()[:40]
    return f"pdp_sync_claim:{digest}"


def counters_json(counters: Mapping[str, int]) -> str:
    """Serialize run counters: short keys and non-negative integer counts only."""
    out: dict[str, int] = {}
    for key, value in counters.items():
        if not (isinstance(key, str) and re.fullmatch(r"[a-z_]{1,40}", key)):
            raise ValueError("counter names must be short lowercase identifiers")
        if isinstance(value, bool) or not isinstance(value, int) or value < 0:
            raise ValueError("counters carry non-negative integer counts only")
        out[key] = value
    return json.dumps(out, sort_keys=True, separators=(",", ":"))


_STORAGE_SQL = (
    "SELECT COALESCE(SUM(data_length + index_length), 0) "
    "FROM information_schema.TABLES WHERE table_schema = DATABASE()"
)


class MirrorRepository:
    """Writer/rebuilder for the SnapTrade source mirror.

    ``connect`` returns a new DB-API connection (autocommit off) to the mirror
    schema; every public method uses one connection for one transaction and
    closes it. Run it as ``pdp_sync_writer``.
    """

    def __init__(
        self,
        connect: Callable[[], Any],
        keys: KeyProvider,
        storage: StoragePolicy,
        *,
        database: str = TARGET_DATABASE,
    ) -> None:
        """Bind a connection factory, the caller's keys and a storage policy.

        ``database`` is the schema every transaction must resolve to: the mirror,
        or exactly ``TARGET_DATABASE + "_demo"`` (#1686 demo seed).
        """
        if not isinstance(storage, StoragePolicy):
            raise TypeError("a StoragePolicy is required")
        if database not in (TARGET_DATABASE, TARGET_DATABASE + "_demo"):
            raise MirrorTargetError("only the mirror or its _demo copy is allowed")
        self._database = database
        self._connect = connect
        self._cipher = PayloadCipher(keys)
        self._storage = storage

    @classmethod
    def from_env(cls, keys: KeyProvider, storage: StoragePolicy) -> MirrorRepository:
        """Use the ``PDP_MIRROR_DB_*`` settings (no fallback to other DB vars)."""
        try:
            target = mm.resolve_target(None)
            mm.check_settings(target)
        except ValueError as exc:
            raise MirrorTargetError(str(exc)) from None
        return cls(lambda: mm.connect(target), keys, storage)

    # -- transaction plumbing --------------------------------------------------

    @contextmanager
    def _transaction(self) -> Iterator[Any]:
        conn = self._connect()
        try:
            cur = conn.cursor()
            cur.execute("SELECT DATABASE()")
            row = cur.fetchone()
            if not row or row[0] != self._database:
                raise MirrorTargetError(
                    f"connection does not resolve to {self._database!r}; "
                    "nothing written"
                )
            if hasattr(conn, "begin"):
                conn.begin()
            yield cur
            conn.commit()
        except MirrorError:
            _quiet_rollback(conn)
            raise
        except Exception as exc:
            _quiet_rollback(conn)
            raise MirrorWriteError(
                f"mirror write failed ({type(exc).__name__}); rolled back"
            ) from None
        finally:
            try:
                conn.close()
            except Exception:  # noqa: BLE001  # pylint: disable=broad-except
                logger.debug("mirror connection close failed")

    def _storage_exceeded(self, cur: Any) -> bool:
        cur.execute("SET SESSION information_schema_stats_expiry = 0")
        cur.execute(_STORAGE_SQL)
        row = cur.fetchone()
        return self._storage.exceeded(int(row[0] if row else 0))

    def _pause_run(self, run_id: str, error_class: str) -> None:
        with self._transaction() as cur:
            cur.execute(
                "UPDATE source_sync_runs SET state = %s, error_class = %s, "
                "heartbeat_at = %s WHERE id = %s",
                ("paused", error_class, _now(), run_id),
            )
        logger.warning("mirror sync run %s paused: %s", run_id, error_class)

    # -- sync runs ---------------------------------------------------------------

    def _insert_run(  # pylint: disable=too-many-arguments
        self,
        cur: Any,
        *,
        binding_id: str,
        consent_policy_id: str,
        policy_epoch: int,
        requested_by: str,
        scope: Mapping[str, Any],
    ) -> tuple[str, bool]:
        if requested_by not in ("owner", "schedule"):
            raise ValueError("requested_by must be owner or schedule")
        run_id = _new_id()
        now = _now()
        scope_json = canonical_json(_strip(scope, [0])).decode("utf-8")
        paused = self._storage_exceeded(cur)
        cur.execute(
            "INSERT INTO source_sync_runs (id, binding_id, consent_policy_id, "
            "policy_epoch, requested_by, scope, state, attempts, counters, "
            "error_class, queued_at, started_at, heartbeat_at) "
            "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)",
            (
                run_id,
                binding_id,
                consent_policy_id,
                int(policy_epoch),
                requested_by,
                scope_json,
                "paused" if paused else "fetching",
                1,
                "{}",
                "storage_threshold" if paused else None,
                now,
                now,
                now,
            ),
        )
        return run_id, paused

    @staticmethod
    def _raise_if_paused(run_id: str, paused: bool) -> None:
        if paused:
            logger.warning("mirror sync run %s paused: storage_threshold", run_id)
            raise StorageThresholdExceeded(
                "mirror storage reached its safety threshold; sync paused "
                "(archive or expand capacity, then resume)"
            )

    def start_sync_run(
        self,
        *,
        binding_id: str,
        consent_policy_id: str,
        policy_epoch: int,
        requested_by: str,
        scope: Mapping[str, Any],
    ) -> str:
        """Insert a ``fetching`` run; at the storage threshold insert it paused."""
        with self._transaction() as cur:
            run_id, paused = self._insert_run(
                cur,
                binding_id=binding_id,
                consent_policy_id=consent_policy_id,
                policy_epoch=policy_epoch,
                requested_by=requested_by,
                scope=scope,
            )
        self._raise_if_paused(run_id, paused)
        return run_id

    def claim_sync_run(  # pylint: disable=too-many-arguments
        self,
        *,
        binding_id: str,
        consent_policy_id: str,
        policy_epoch: int,
        requested_by: str,
        scope: Mapping[str, Any],
        stale_after_seconds: int = DEFAULT_STALE_RUN_SECONDS,
    ) -> str:
        """Start a run only if no live run holds the binding (single flight).

        The binding's active runs are read with a locking read in the same
        transaction as the insert. A run whose heartbeat is older than
        ``stale_after_seconds`` was abandoned by a crashed worker: it is
        closed as ``failed``/``abandoned`` (its batches were atomic, so
        nothing partial was committed) and the new run takes over.
        """
        if isinstance(stale_after_seconds, bool) or not isinstance(
            stale_after_seconds, int
        ):
            raise ValueError("stale_after_seconds must be an integer")
        if stale_after_seconds < 60:
            raise ValueError("stale_after_seconds must be at least 60")
        cutoff = datetime.now(timezone.utc) - timedelta(seconds=stale_after_seconds)
        with self._transaction() as cur:
            try:
                # Isolation-independent single flight: a server-wide advisory
                # lock per binding, held until this connection commits and
                # closes. The locking read below then sees every committed run.
                cur.execute("SELECT GET_LOCK(%s, 0)", (_claim_lock_name(binding_id),))
                got = cur.fetchone()
                if not got or got[0] != 1:
                    raise SyncRunInFlight(
                        "another worker is claiming this binding", "in_flight"
                    )
                cur.execute(
                    "SELECT id, heartbeat_at FROM source_sync_runs "
                    "WHERE binding_id = %s AND state IN (%s, %s) FOR UPDATE",
                    (binding_id, *ACTIVE_RUN_STATES),
                )
                active = cur.fetchall()
                for _run, beat in active:
                    seen = to_utc(beat)
                    if seen is None or seen > cutoff:
                        raise SyncRunInFlight(
                            "another sync run is active for this binding", "in_flight"
                        )
                now = _now()
                for run, _beat in active:
                    cur.execute(
                        "UPDATE source_sync_runs SET state = %s, error_class = %s, "
                        "finished_at = %s, heartbeat_at = %s "
                        "WHERE id = %s AND state IN (%s, %s)",
                        ("failed", "abandoned", now, now, run, *ACTIVE_RUN_STATES),
                    )
                run_id, paused = self._insert_run(
                    cur,
                    binding_id=binding_id,
                    consent_policy_id=consent_policy_id,
                    policy_epoch=policy_epoch,
                    requested_by=requested_by,
                    scope=scope,
                )
            except MirrorError:
                raise
            except Exception as exc:  # pylint: disable=broad-except
                if not _lock_conflict(exc):
                    raise
                # Lost the claim race (deadlock / lock wait): another worker
                # holds the binding. Rolled back; never retried here.
                logger.info("mirror claim lost a lock race")
                raise SyncRunInFlight(
                    "another sync run is claiming this binding", "in_flight"
                ) from None
        if active:
            logger.warning("mirror took over %d abandoned sync run(s)", len(active))
        self._raise_if_paused(run_id, paused)
        return run_id

    def heartbeat(self, run_id: str) -> None:
        """Touch a live run; raise if it is no longer fetching or MySQL is down.

        Called before every fetch: a worker never fetches data it could not
        persist (PRD 13.7).
        """
        with self._transaction() as cur:
            cur.execute(
                "UPDATE source_sync_runs SET heartbeat_at = %s "
                "WHERE id = %s AND state IN (%s, %s)",
                (_now(), run_id, *ACTIVE_RUN_STATES),
            )
            if cur.rowcount != 1:
                raise MirrorError("sync run is not fetching", "run_state")

    def close_sync_run(
        self,
        run_id: str,
        *,
        state: str,
        error_class: str | None,
        counters: Mapping[str, int],
    ) -> None:
        """Close a live run as incomplete/failed/cancelled/paused with counts."""
        if state not in CLOSE_STATES:
            raise ValueError(
                "a run can only be closed as " + ", ".join(sorted(CLOSE_STATES))
            )
        if error_class is not None and not re.fullmatch(r"[a-z_]{1,40}", error_class):
            raise ValueError("error_class must be a short code")
        counters_text = counters_json(counters)
        with self._transaction() as cur:
            cur.execute(
                "UPDATE source_sync_runs SET state = %s, error_class = %s, "
                "counters = %s, finished_at = %s, heartbeat_at = %s "
                "WHERE id = %s AND state IN (%s, %s)",
                (
                    state,
                    error_class,
                    counters_text,
                    _now(),
                    _now(),
                    run_id,
                    *ACTIVE_RUN_STATES,
                ),
            )
        logger.info(
            "mirror sync run %s closed: %s %s", run_id, state, error_class or "-"
        )

    def latest_complete_batch(
        self, binding_id: str, remote_account_id: str, resource: str
    ) -> tuple[str, datetime | None] | None:
        """Return ``(batch_id, source_as_of)`` of the newest complete batch."""
        with self._transaction() as cur:
            cur.execute(
                "SELECT id, source_as_of FROM source_snapshot_batches "
                "WHERE binding_id = %s AND remote_account_id = %s AND resource = %s "
                "AND committed_at IS NOT NULL "
                "AND completion_state IN ('complete', 'complete_empty') "
                "ORDER BY retrieved_at DESC, committed_at DESC LIMIT 1",
                (binding_id, remote_account_id, resource),
            )
            row = cur.fetchone()
        if row is None:
            return None
        return str(row[0]), to_utc(row[1])

    def complete_sync_run(
        self, run_id: str, counters: Mapping[str, int] | None = None
    ) -> str:
        """Mark the run complete iff every batch and coverage record is complete.

        A run with no coverage record, an open/partial batch or any coverage
        state other than ``complete``/``verified_empty`` (incomplete, error,
        unverified, ...) is marked ``incomplete`` and this raises.
        """
        counters_text = counters_json(counters or {})
        incomplete = False
        with self._transaction() as cur:
            cur.execute(
                "SELECT completion_state, committed_at FROM source_snapshot_batches "
                "WHERE sync_run_id = %s",
                (run_id,),
            )
            batches = cur.fetchall()
            cur.execute(
                "SELECT state FROM source_fetch_coverage WHERE sync_run_id = %s",
                (run_id,),
            )
            coverage = [r[0] for r in cur.fetchall()]
            ok = (
                bool(coverage)
                and all(state in _WATERMARK_STATES for state in coverage)
                and all(
                    committed is not None and state in ("complete", "complete_empty")
                    for state, committed in batches
                )
            )
            incomplete = not ok
            cur.execute(
                "UPDATE source_sync_runs SET state = %s, error_class = %s, "
                "counters = %s, finished_at = %s, heartbeat_at = %s "
                "WHERE id = %s AND state IN (%s, %s)",
                (
                    "complete" if ok else "incomplete",
                    None if ok else "incomplete",
                    counters_text,
                    _now(),
                    _now(),
                    run_id,
                    *ACTIVE_RUN_STATES,
                ),
            )
            if cur.rowcount != 1:
                # Taken over (abandoned), closed or unknown: never rewrite it.
                raise MirrorError("sync run is not fetching", "run_state")
        if incomplete:
            raise IncompleteSyncRun(
                "sync run has no batches or a batch is not complete"
            )
        return "complete"

    def record_observation(  # pylint: disable=too-many-arguments,too-many-locals
        self,
        sync_run_id: str,
        *,
        binding_id: str,
        remote_account_id: str,
        resource: str,
        pages: Sequence[Page],
        state: str,
        schema_version: str,
        initial_sync_state: str = "unknown",
        window_start: str | None = None,
        window_end: str | None = None,
        complete_through: str | None = None,
        batch_id: str | None = None,
        error_class: str | None = None,
        before_commit: Callable[[], str | None] | None = None,
    ) -> ObservationResult:
        """Store fetched pages as evidence plus one coverage record, atomically.

        Used for resources without a typed batch writer (discovery,
        transaction windows), for fetch errors (no pages) and for no-change
        receipts (``batch_id`` names the prior complete batch the data still
        matches; no new generation is written). The observations never join
        a batch's page set. ``complete_through`` (the history watermark) is
        refused unless the state is ``complete``/``verified_empty``.
        """
        if resource not in RESOURCE_OPERATIONS:
            raise ValueError("unknown mirror resource")
        if state not in OBSERVATION_STATES:
            raise ValueError("unsupported coverage state")
        if complete_through is not None and state not in _WATERMARK_STATES:
            raise ValueError(
                "an incomplete observation cannot advance complete-through"
            )
        if batch_id is not None and state != "complete":
            raise ValueError("a no-change receipt must be complete")
        if error_class is not None and not re.fullmatch(r"[a-z_]{1,40}", error_class):
            raise ValueError("error_class must be a short code")
        if len(remote_account_id) > _RID_MAX:
            raise ValueError("remote account id exceeds schema capacity")
        try:
            prepared, stripped = self._prepare(resource, pages)
        except SanitizationError as exc:
            raise ValueError(str(exc)) from None
        marker = _new_id()
        now = _now()
        new = reused = 0
        try:
            with self._transaction() as cur:
                if self._storage_exceeded(cur):
                    raise StorageThresholdExceeded(
                        "mirror storage reached its safety threshold; sync paused"
                    )
                cur.execute(
                    "SELECT state FROM source_sync_runs WHERE id = %s", (sync_run_id,)
                )
                run = cur.fetchone()
                if run is None or run[0] not in ACTIVE_RUN_STATES:
                    raise MirrorError("sync run is not fetching", "run_state")
                if batch_id is not None:
                    cur.execute(
                        "SELECT 1 FROM source_snapshot_batches WHERE id = %s "
                        "AND binding_id = %s AND remote_account_id = %s "
                        "AND resource = %s AND committed_at IS NOT NULL "
                        "AND completion_state IN ('complete', 'complete_empty')",
                        (batch_id, binding_id, remote_account_id, resource),
                    )
                    if cur.fetchone() is None:
                        raise MirrorError(
                            "no-change receipt needs a complete batch of the "
                            "same scope",
                            "no_change_target",
                        )
                for page in prepared:
                    payload_id, created, _address = self._store_payload(
                        cur, page, schema_version
                    )
                    new += created
                    reused += not created
                    cur.execute(
                        "INSERT INTO source_payload_observations (payload_id, "
                        "sync_run_id, batch_id, page_locator, observed_at) "
                        "VALUES (%s, %s, %s, %s, %s)",
                        (
                            payload_id,
                            sync_run_id,
                            None,
                            f"obs:{marker}:{page.locator_index}",
                            now,
                        ),
                    )
                cur.execute(
                    "INSERT INTO source_fetch_coverage (binding_id, "
                    "remote_account_id, resource, window_start, window_end, "
                    "batch_id, state, complete_through, page_count, "
                    "initial_sync_state, sync_run_id, error_class, recorded_at) "
                    "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)",
                    (
                        binding_id,
                        remote_account_id,
                        resource,
                        window_start or mm.SENTINEL_DATE,
                        window_end or mm.SENTINEL_DATE,
                        batch_id,
                        state,
                        complete_through,
                        len(prepared),
                        initial_sync_state,
                        sync_run_id,
                        error_class,
                        now,
                    ),
                )
                _veto(before_commit)
        except StorageThresholdExceeded:
            self._pause_run(sync_run_id, "storage_threshold")
            raise
        logger.info(
            "mirror observation %s %s: pages=%d new_payloads=%d stripped=%d",
            resource,
            state,
            len(prepared),
            new,
            stripped,
        )
        return ObservationResult(state, len(prepared), new, reused, stripped)

    # -- batches -----------------------------------------------------------------

    def _prepare(self, resource: str, pages: Sequence[Page]) -> tuple[list, int]:
        allowed = RESOURCE_OPERATIONS[resource]
        stripped = [0]
        prepared = []
        for index, page in enumerate(pages):
            if page.operation not in allowed:
                raise SanitizationError("operation is not allowlisted for resource")
            params = _check_request_params(page.request_params)
            body = page.body
            parsed = parse_json(body) if isinstance(body, (bytes, str)) else body
            clean = _strip(parsed, stripped)
            plaintext = canonical_json(clean)
            prepared.append(
                _Prepared(
                    index,
                    page.operation,
                    page.media_type,
                    params,
                    parse_json(plaintext),
                    plaintext,
                    self._cipher.address(plaintext),
                )
            )
        return prepared, stripped[0]

    def write_batch(
        self,
        sync_run_id: str,
        *,
        binding_id: str,
        remote_account_id: str,
        resource: str,
        pages: Sequence[Page],
        completeness: FetchCompleteness,
        schema_version: str,
        adapter_version: str,
        source_as_of: str | None = None,
        before_commit: Callable[[], str | None] | None = None,
    ) -> BatchResult:
        """Store one fetch batch atomically and seal it before the commit.

        ``before_commit`` (optional) runs as the last step inside the write
        transaction; a non-``None`` reason rolls everything back and raises
        :class:`CommitVetoed` (FS-024 kill switch / policy epoch, PRD 15.2).
        """
        if resource not in _BUILDERS:
            raise ValueError(f"resource {resource!r} has no mirror writer yet")
        if not pages:
            raise ValueError("a batch needs at least one page")
        if len(remote_account_id) > _RID_MAX:
            raise ValueError("remote account id exceeds schema capacity")
        prepared, stripped = self._prepare(resource, pages)

        full_set = (
            completeness.complete
            and completeness.expected_pages == len(prepared)
            and len({p.locator_index for p in prepared}) == len(prepared)
        )
        table, builder = _BUILDERS[resource]
        rows: list[dict[str, Any]] = []
        error_class: str | None = None
        if full_set:
            try:
                rows = builder(remote_account_id, [p.parsed for p in prepared])
                state = "complete" if rows else "complete_empty"
            except NormalizationError:
                state, error_class, rows = "quarantined", "normalization", []
        else:
            state = "incomplete"
        coverage_state = {
            "complete": "complete",
            "complete_empty": "verified_empty",
            "incomplete": "incomplete",
            "quarantined": "error",
        }[state]

        batch_id = _new_id()
        now = _now()
        new = reused = 0
        try:
            with self._transaction() as cur:
                if self._storage_exceeded(cur):
                    raise StorageThresholdExceeded(
                        "mirror storage reached its safety threshold; sync paused"
                    )
                cur.execute(
                    "SELECT state FROM source_sync_runs WHERE id = %s", (sync_run_id,)
                )
                run = cur.fetchone()
                if run is None or run[0] not in ("fetching", "validating"):
                    raise MirrorError("sync run is not fetching", "run_state")
                cur.execute(
                    "INSERT INTO source_snapshot_batches (id, binding_id, "
                    "remote_account_id, resource, sync_run_id, source_as_of, "
                    "retrieved_at, completion_state, page_count, row_count, "
                    "schema_version, adapter_version) "
                    "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)",
                    (
                        batch_id,
                        binding_id,
                        remote_account_id,
                        resource,
                        sync_run_id,
                        source_as_of,
                        now,
                        "open",
                        0,
                        0,
                        schema_version,
                        adapter_version,
                    ),
                )
                stored_addresses: list[str] = []
                for page in prepared:
                    payload_id, created, address = self._store_payload(
                        cur, page, schema_version
                    )
                    stored_addresses.append(address)
                    new += created
                    reused += not created
                    cur.execute(
                        "INSERT INTO source_payload_observations (payload_id, "
                        "sync_run_id, batch_id, page_locator, observed_at) "
                        "VALUES (%s, %s, %s, %s, %s)",
                        (
                            payload_id,
                            sync_run_id,
                            batch_id,
                            f"{batch_id}:{page.locator_index}",
                            now,
                        ),
                    )
                for row in rows:
                    cols = ["batch_id", *row]
                    cur.execute(
                        f"INSERT INTO {table} ({', '.join(cols)}) "  # noqa: S608
                        f"VALUES ({', '.join(['%s'] * len(cols))})",
                        (batch_id, *row.values()),
                    )
                cur.execute(
                    "INSERT INTO source_fetch_coverage (binding_id, "
                    "remote_account_id, resource, batch_id, state, page_count, "
                    "initial_sync_state, sync_run_id, error_class, recorded_at) "
                    "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)",
                    (
                        binding_id,
                        remote_account_id,
                        resource,
                        batch_id,
                        coverage_state,
                        len(prepared),
                        completeness.initial_sync_state,
                        sync_run_id,
                        error_class,
                        now,
                    ),
                )
                # Seal last: the batch becomes "committed" in the same
                # transaction that holds every page and the completeness record.
                cur.execute(
                    "UPDATE source_snapshot_batches SET completion_state = %s, "
                    "page_count = %s, row_count = %s, payload_set_hmac = %s, "
                    "content_sha256 = %s, committed_at = %s WHERE id = %s",
                    (
                        state,
                        len(prepared),
                        len(rows),
                        self._cipher.mac("|".join(stored_addresses)),
                        typed_content_sha256(resource, rows),
                        _now(),
                        batch_id,
                    ),
                )
                _veto(before_commit)
        except StorageThresholdExceeded:
            self._pause_run(sync_run_id, "storage_threshold")
            raise
        logger.info(
            "mirror batch %s %s: pages=%d rows=%d new_payloads=%d stripped=%d",
            batch_id,
            state,
            len(prepared),
            len(rows),
            new,
            stripped,
        )
        return BatchResult(
            batch_id,
            state,
            len(prepared),
            len(rows),
            new,
            reused,
            stripped,
            error_class,
        )

    def _store_payload(
        self, cur: Any, page: _Prepared, schema_version: str
    ) -> tuple[int, bool, str]:
        """Reuse the live payload row for these bytes, or insert a fresh one.

        Returns ``(payload_id, created, stored_address)``.

        An erased row (tombstone) is never linked to a new batch. Its address
        stays taken (UNIQUE), so the bytes are stored under the next
        generation's address instead.
        """
        address = None
        for generation in range(MAX_PAYLOAD_GENERATIONS + 1):
            candidate = (
                page.content_hmac
                if generation == 0
                else self._cipher.address(page.plaintext, generation)
            )
            cur.execute(
                "SELECT id, erased_at FROM source_payloads WHERE content_hmac = %s",
                (candidate,),
            )
            row = cur.fetchone()
            if row is None:
                address = candidate
                break
            if row[1] is None:
                return int(row[0]), False, candidate
        if address is None:
            raise MirrorError(
                "payload address generations exhausted by erasures", "payload_erased"
            )
        key_id, blob = self._cipher.seal(page.plaintext, address)
        cur.execute(
            "INSERT INTO source_payloads (content_hmac, key_id, ciphertext, "
            "media_type, schema_version, operation, request_params, byte_length) "
            "VALUES (%s, %s, %s, %s, %s, %s, %s, %s)",
            (
                address,
                key_id,
                blob,
                page.media_type,
                schema_version,
                page.operation,
                canonical_json(page.request_params).decode("utf-8"),
                len(page.plaintext),
            ),
        )
        return int(cur.lastrowid), True, address

    # -- rebuild (AT-29) -----------------------------------------------------------

    def _load_batch(self, batch_id: str) -> tuple[tuple, list[StoredPage]]:
        with self._transaction() as cur:
            cur.execute(
                "SELECT resource, remote_account_id, completion_state, "
                "content_sha256, committed_at, binding_id, schema_version, "
                "adapter_version FROM source_snapshot_batches WHERE id = %s",
                (batch_id,),
            )
            batch = cur.fetchone()
            if batch is None:
                raise MirrorError("batch not found", "not_found")
            cur.execute(
                "SELECT o.page_locator, p.operation, p.key_id, p.content_hmac, "
                "p.ciphertext, p.erased_at FROM source_payload_observations o "
                "JOIN source_payloads p ON p.id = o.payload_id "
                "WHERE o.batch_id = %s",
                (batch_id,),
            )
            found = cur.fetchall()
        pages = []
        for locator, operation, key_id, content_hmac, blob, erased in found:
            if erased is not None:
                raise PayloadIntegrityError("payload was erased", "payload_erased")
            pages.append(
                StoredPage(
                    locator, operation, self._cipher.open(blob, key_id, content_hmac)
                )
            )
        pages.sort(key=lambda p: int(p.locator.rsplit(":", 1)[1]))
        return batch, pages

    def read_payloads(self, batch_id: str) -> list[StoredPage]:
        """Decrypt a batch's pages in fetch order (needs payload read access)."""
        return self._load_batch(batch_id)[1]

    def rebuild(self, batch_id: str) -> RebuildResult:
        """Re-derive the typed rows of a batch from its stored payloads only."""
        batch, pages = self._load_batch(batch_id)
        resource, account_id, _state, stored_sha = (
            batch[0],
            batch[1],
            batch[2],
            batch[3],
        )
        if resource not in _BUILDERS:
            raise ValueError(f"resource {resource!r} has no rebuilder")
        _table, builder = _BUILDERS[resource]
        rows = builder(account_id, [parse_json(p.plaintext) for p in pages])
        digest = typed_content_sha256(resource, rows)
        return RebuildResult(
            batch_id, resource, tuple(rows), digest, digest == stored_sha
        )

    def rebuild_into_new_batch(self, batch_id: str, sync_run_id: str) -> BatchResult:
        """Write a new generation from a complete batch's stored payloads."""
        batch, pages = self._load_batch(batch_id)
        resource, account_id, state = batch[0], batch[1], batch[2]
        if state not in ("complete", "complete_empty"):
            raise ValueError("only complete batches can be rebuilt into a generation")
        return self.write_batch(
            sync_run_id,
            binding_id=batch[5],
            remote_account_id=account_id,
            resource=resource,
            pages=[Page(body=p.plaintext, operation=p.operation) for p in pages],
            completeness=FetchCompleteness(complete=True, expected_pages=len(pages)),
            schema_version=batch[6],
            adapter_version=batch[7],
        )


def _quiet_rollback(conn: Any) -> None:
    try:
        conn.rollback()
    except Exception:  # noqa: BLE001  # pylint: disable=broad-except
        logger.debug("mirror rollback failed")
