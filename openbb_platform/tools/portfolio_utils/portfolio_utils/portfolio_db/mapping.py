"""Account discovery and owner-reviewed mapping engine (FS-016, #1557).

Pure domain logic over in-memory records plus a narrow persistence seam
(:class:`MappingRepository`). PRD FR-005..FR-007 and section 10 "Account and
instrument identity":

* Newly discovered remote accounts are **excluded** until the owner decides.
  Accounts at institutions outside the allowlist (default: Fidelity only) are
  rejected with a reason code and never stored as candidates.
* Match suggestions carry structured evidence (institution, account type,
  opening date, institution reference digest, masked suffix). A masked suffix
  (last four digits) is only ever **weak** evidence. Suggestions are never
  applied; the only way a remote account is included or merged is an explicit
  owner :class:`MappingDecision`, which is append-only.
* Joint / duplicate connections (same institution reference seen through
  different connections) resolve to one canonical account: once one twin is
  included, every other twin may only map to that same account (or stay
  excluded). ``include_new`` and ``map_existing`` to any other account are
  refused, so holdings are never double counted.
* A new remote id after a reconnect produces a ``continuity`` review item,
  never a new canonical account; confirming it keeps the predecessor's
  account (another target is refused) and supersedes the old link.
* Each decision and each discovery pass runs inside one repository unit of
  work (:meth:`MappingRepository.transaction`) that first takes the owner's
  mapping lock (:meth:`MappingRepository.lock_owner`, a locking read in the
  MySQL repository, #1611). Validation reads and writes happen under that
  lock, so concurrent decisions on one account (or on joint twins) apply one
  after the other, fully or not at all.

Remote ids are aliases (``snaptrade:<binding>:<remote>``), not identity. Labels
are masked through ``import_wizard.masking`` (all digits counted). The raw
institution account reference is never retained: only an HMAC-SHA-256 digest
under a local key supplied by a :class:`RefKeyProvider` (plan R6; no default
key exists in code) and compared in constant time. Errors
carry reason codes only and logs carry counts only. This module never imports
the ``snaptrade`` adapter package (it duck-types normalized accounts).
"""

from __future__ import annotations

import hashlib
import hmac
import logging
import re
import threading
import uuid
from collections.abc import Callable, Iterable, Iterator, Sequence
from contextlib import AbstractContextManager, contextmanager
from dataclasses import dataclass, field, replace
from datetime import date, datetime
from typing import Any, Protocol

from portfolio_utils.import_wizard.masking import last4_digits, mask_label_in_place

logger = logging.getLogger(__name__)

SOURCE_KIND = "snaptrade"
DEFAULT_ALLOWED_INSTITUTIONS: tuple[str, ...] = ("Fidelity", "Fidelity Investments")

# Evidence strength per field. ``masked_suffix`` (last four) is pinned to weak:
# it can inform the owner but never establish identity (FR-006).
EVIDENCE_STRENGTH: dict[str, str] = {
    "institution": "moderate",
    "account_type": "moderate",
    "opening_date": "strong",
    "institution_ref": "strong",
    "masked_suffix": "weak",
}

MIN_REF_KEY_BYTES = 32
_DIGEST = re.compile(r"[0-9a-f]{64}")

ACTIONS = frozenset({"exclude", "include_new", "map_existing", "confirm_continuity"})
_CATEGORY_TO_KIND = {
    "investment": "investment",
    "retirement": "investment",
    "deposit": "deposit",
    "cash": "deposit",
    "credit": "credit",
}


class MappingError(ValueError):
    """A refused mapping operation. ``str()`` is the reason code only."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


def _norm(text: str | None) -> str:
    return " ".join((text or "").split()).casefold()


class RefKeyProvider(Protocol):
    """Supplies the local HMAC key for institution reference digests (R6).

    The key lives outside the repository and the database (owner custody,
    plan Q5). Tests pass a synthetic key; there is no default.
    """

    def ref_hmac_key(self) -> bytes:
        """Return the raw HMAC key (at least ``MIN_REF_KEY_BYTES`` bytes)."""


def ref_digest(
    institution: str | None, ref: str | None, *, key: RefKeyProvider
) -> str | None:
    """Keyed one-way digest of an institution account reference.

    HMAC-SHA-256 under a local key: a short or masked reference cannot be
    confirmed by guessing without the key. The raw reference is never kept.
    """
    raw = key.ref_hmac_key()
    if not isinstance(raw, bytes) or len(raw) < MIN_REF_KEY_BYTES:
        raise MappingError("ref_key_invalid")
    if not ref:
        return None
    payload = f"{_norm(institution)}\x1f{ref.strip()}".encode()
    return hmac.new(raw, payload, hashlib.sha256).hexdigest()


def _same_ref(a: str | None, b: str | None) -> bool | None:
    """Constant-time digest comparison; ``None`` when either side is unknown."""
    if not a or not b:
        return None
    return hmac.compare_digest(a.encode(), b.encode())


def source_key(binding_id: str, provider_account_id: str) -> str:
    """Namespaced alias key for one remote account under one binding."""
    return f"{SOURCE_KIND}:{binding_id}:{provider_account_id}"


# -- records -------------------------------------------------------------------


@dataclass(frozen=True)
class DiscoveredAccount:
    """One remote account as discovered (masked; no full number, no names)."""

    binding_id: str
    provider_account_id: str
    connection_id: str | None
    institution_name: str | None
    masked_number: str
    account_type: str | None
    category: str | None
    status: str | None
    opening_date: date | None = None
    institution_ref: str | None = field(default=None, repr=False)  # digest only
    currency: str | None = None

    def __post_init__(self) -> None:
        """Mask again (defense in depth): at most four digits survive.

        ``institution_ref`` must be a lowercase HMAC-SHA-256 hex digest (or
        ``None``), so a raw institution reference can never be stored.
        """
        safe = mask_label_in_place(self.masked_number) or "****"
        object.__setattr__(self, "masked_number", safe)
        ref = self.institution_ref
        if ref is not None and not (isinstance(ref, str) and _DIGEST.fullmatch(ref)):
            raise MappingError("institution_ref_invalid")

    @property
    def source_key(self) -> str:
        """Namespaced alias key."""
        return source_key(self.binding_id, self.provider_account_id)

    @classmethod
    def from_normalized(
        cls,
        acct: Any,
        *,
        binding_id: str,
        ref_key: RefKeyProvider,
        opening_date: date | None = None,
    ) -> DiscoveredAccount:
        """Build from an FS-014 ``NormalizedAccount`` (duck-typed).

        The provider display name is deliberately dropped (it may carry owner
        names); the institution account reference is kept only as a keyed
        digest under ``ref_key``.
        """
        inst = getattr(acct, "institution_name", None)
        ccy = getattr(acct, "reported_total_currency", None)
        return cls(
            binding_id=binding_id,
            provider_account_id=acct.provider_account_id,
            connection_id=getattr(acct, "connection_id", None),
            institution_name=inst,
            masked_number=getattr(acct, "number_masked", "") or "****",
            account_type=getattr(acct, "raw_type", None),
            category=getattr(acct, "category", None),
            status=getattr(acct, "status", None),
            opening_date=opening_date,
            institution_ref=ref_digest(
                inst, getattr(acct, "institution_account_id", None), key=ref_key
            ),
            currency=ccy if isinstance(ccy, str) and ccy != "XXX" else None,
        )


@dataclass(frozen=True)
class CanonicalAccount:
    """A local, owner-scoped economic account (``openbb_portfolio.accounts``)."""

    id: str
    owner_id: str
    household_id: str
    account_kind: str
    institution: str
    masked_label: str
    base_currency: str
    account_type: str | None = None
    opening_date: date | None = None
    lifecycle: str = "active"


@dataclass(frozen=True)
class SourceLink:
    """One link row (``account_source_links``); closed, never deleted."""

    id: str
    owner_id: str
    account_id: str | None
    source_key: str
    binding_id: str
    remote_account_id: str
    link_state: str  # candidate | included | excluded | superseded
    decision_id: str | None
    effective_from: datetime
    effective_to: datetime | None = None


@dataclass(frozen=True)
class Evidence:
    """One structured evidence fact: field, outcome (None = unknown), strength."""

    field: str
    matched: bool | None
    strength: str


@dataclass(frozen=True)
class MatchSuggestion:
    """A candidate canonical account with evidence. Never applied by itself."""

    account_id: str
    evidence: tuple[Evidence, ...]
    auto_apply: bool = False

    def __post_init__(self) -> None:
        """Suggestions can never be auto-applied."""
        if self.auto_apply:
            raise MappingError("auto_apply_forbidden")


@dataclass(frozen=True)
class ReviewItem:
    """Owner work item: mapping_required | joint_duplicate | continuity."""

    id: str
    owner_id: str
    source_key: str
    kind: str
    suggestions: tuple[MatchSuggestion, ...]
    created_at: datetime
    status: str = "open"
    related_source_key: str | None = None
    predecessor_source_key: str | None = None
    resolved_by_decision_id: str | None = None


@dataclass(frozen=True)
class Rejection:
    """A discovered account refused before storage, with a reason code."""

    source_key: str
    provider_account_id: str
    reason: str


@dataclass(frozen=True)
class DiscoveryResult:
    """Outcome of one discovery pass (counts are safe to log)."""

    accepted: tuple[DiscoveredAccount, ...]
    rejected: tuple[Rejection, ...]
    new_review_items: tuple[ReviewItem, ...]


@dataclass(frozen=True)
class DecisionRequest:
    """What the owner asked for; validated before becoming a decision."""

    owner_id: str
    source_key: str
    action: str
    decided_by: str
    target_account_id: str | None = None
    household_id: str | None = None
    base_currency: str | None = None


@dataclass(frozen=True)
class MappingDecision:
    """Append-only owner decision with the evidence the owner saw."""

    id: str
    owner_id: str
    source_key: str
    action: str
    decided_by: str
    decided_at: datetime
    target_account_id: str | None
    review_item_id: str | None
    evidence: tuple[Evidence, ...]


# -- persistence seam ----------------------------------------------------------


class MappingRepository(Protocol):
    """Narrow persistence seam. Decisions are append-only (no update/delete)."""

    def transaction(self) -> AbstractContextManager[None]:
        """Open a unit of work: writes inside commit together or not at all."""

    def lock_owner(self, owner_id: str) -> None:
        """Serialize this owner's mapping writes until the unit of work ends.

        Called first inside :meth:`transaction`; later reads in the same unit
        see every decision committed before the lock was granted.
        """

    def add_account(self, account: CanonicalAccount) -> None:
        """Insert a canonical account."""

    def list_accounts(self, owner_id: str) -> Sequence[CanonicalAccount]:
        """All canonical accounts of one owner."""

    def add_discovery(self, owner_id: str, rec: DiscoveredAccount) -> None:
        """Record an accepted discovered account (idempotent by source key)."""

    def list_discoveries(self, owner_id: str) -> Sequence[DiscoveredAccount]:
        """All accepted discovered accounts of one owner."""

    def add_rejection(self, owner_id: str, rej: Rejection) -> None:
        """Record an out-of-scope rejection."""

    def list_rejections(self, owner_id: str) -> Sequence[Rejection]:
        """All rejections of one owner."""

    def add_link(self, link: SourceLink) -> None:
        """Insert a link row."""

    def close_link(
        self, owner_id: str, link_id: str, effective_to: datetime, state: str
    ) -> None:
        """Close an open link (set ``effective_to``; ``state`` for superseded)."""

    def list_links(self, owner_id: str) -> Sequence[SourceLink]:
        """All link rows (history included) in insertion order."""

    def add_review_item(self, item: ReviewItem) -> None:
        """Insert a review item."""

    def resolve_review_item(
        self, owner_id: str, item_id: str, decision_id: str
    ) -> None:
        """Mark an open review item resolved by a decision (only once)."""

    def list_review_items(self, owner_id: str) -> Sequence[ReviewItem]:
        """All review items of one owner."""

    def append_decision(self, decision: MappingDecision) -> None:
        """Append a decision (never updated or deleted)."""

    def list_decisions(self, owner_id: str) -> Sequence[MappingDecision]:
        """All decisions of one owner in order."""


class InMemoryMappingRepository:
    """In-memory :class:`MappingRepository` for tests and dry runs."""

    def __init__(self) -> None:
        """Start empty."""
        self._accounts: list[CanonicalAccount] = []
        self._disc: dict[tuple[str, str], DiscoveredAccount] = {}
        self._rej: list[tuple[str, Rejection]] = []
        self._links: list[SourceLink] = []
        self._items: list[ReviewItem] = []
        self._decisions: list[MappingDecision] = []
        self._lock = threading.RLock()

    @contextmanager
    def transaction(self) -> Iterator[None]:
        """Hold the repository lock; snapshot state and restore it on error."""
        with self._lock:
            yield from self._unit_of_work()

    def _unit_of_work(self) -> Iterator[None]:
        state = (
            list(self._accounts),
            dict(self._disc),
            list(self._rej),
            list(self._links),
            list(self._items),
            list(self._decisions),
        )
        try:
            yield
        except BaseException:
            (
                self._accounts,
                self._disc,
                self._rej,
                self._links,
                self._items,
                self._decisions,
            ) = state
            raise

    def lock_owner(self, owner_id: str) -> None:
        """No-op: :meth:`transaction` already holds the repository lock."""

    def add_account(self, account: CanonicalAccount) -> None:
        """Insert a canonical account (id must be new)."""
        if any(a.id == account.id for a in self._accounts):
            raise MappingError("account_exists")
        self._accounts.append(account)

    def list_accounts(self, owner_id: str) -> Sequence[CanonicalAccount]:
        """Owner's accounts."""
        return tuple(a for a in self._accounts if a.owner_id == owner_id)

    def add_discovery(self, owner_id: str, rec: DiscoveredAccount) -> None:
        """Record (or refresh) a discovered account."""
        self._disc[(owner_id, rec.source_key)] = rec

    def list_discoveries(self, owner_id: str) -> Sequence[DiscoveredAccount]:
        """Owner's discovered accounts."""
        return tuple(r for (o, _), r in self._disc.items() if o == owner_id)

    def add_rejection(self, owner_id: str, rej: Rejection) -> None:
        """Record a rejection."""
        self._rej.append((owner_id, rej))

    def list_rejections(self, owner_id: str) -> Sequence[Rejection]:
        """Owner's rejections."""
        return tuple(r for o, r in self._rej if o == owner_id)

    def add_link(self, link: SourceLink) -> None:
        """Insert a link row."""
        self._links.append(link)

    def close_link(
        self, owner_id: str, link_id: str, effective_to: datetime, state: str
    ) -> None:
        """Close one open link."""
        for i, lk in enumerate(self._links):
            if lk.id == link_id and lk.owner_id == owner_id:
                self._links[i] = replace(
                    lk, effective_to=effective_to, link_state=state
                )
                return
        raise MappingError("link_not_found")

    def list_links(self, owner_id: str) -> Sequence[SourceLink]:
        """Owner's link rows."""
        return tuple(lk for lk in self._links if lk.owner_id == owner_id)

    def add_review_item(self, item: ReviewItem) -> None:
        """Insert a review item."""
        self._items.append(item)

    def resolve_review_item(
        self, owner_id: str, item_id: str, decision_id: str
    ) -> None:
        """Resolve one review item."""
        for i, it in enumerate(self._items):
            if it.id == item_id and it.owner_id == owner_id:
                if it.status != "open":
                    raise MappingError("review_item_resolved")
                self._items[i] = replace(
                    it, status="resolved", resolved_by_decision_id=decision_id
                )
                return
        raise MappingError("review_item_not_found")

    def list_review_items(self, owner_id: str) -> Sequence[ReviewItem]:
        """Owner's review items."""
        return tuple(it for it in self._items if it.owner_id == owner_id)

    def append_decision(self, decision: MappingDecision) -> None:
        """Append a decision."""
        self._decisions.append(decision)

    def list_decisions(self, owner_id: str) -> Sequence[MappingDecision]:
        """Owner's decisions."""
        return tuple(d for d in self._decisions if d.owner_id == owner_id)


# -- engine --------------------------------------------------------------------


def _cmp(a: Any, b: Any) -> bool | None:
    if a is None or b is None or a == "" or b == "":
        return None
    return a == b


def _evidence(name: str, matched: bool | None) -> Evidence:
    return Evidence(name, matched, EVIDENCE_STRENGTH[name])


class MappingEngine:
    """Discovery + owner-reviewed mapping over a :class:`MappingRepository`."""

    def __init__(
        self,
        repo: MappingRepository,
        *,
        allowed_institutions: Iterable[str] = DEFAULT_ALLOWED_INSTITUTIONS,
        id_factory: Callable[[], str] | None = None,
        default_household_id: str | None = None,
    ) -> None:
        """Bind the repository and the institution allowlist."""
        self._repo = repo
        self._allowed = frozenset(_norm(i) for i in allowed_institutions)
        self._new_id = id_factory or (lambda: str(uuid.uuid4()))
        self._household = default_household_id

    # ---- queries ---------------------------------------------------------

    def accounts(self, owner_id: str) -> tuple[CanonicalAccount, ...]:
        """Owner's canonical accounts."""
        return tuple(self._repo.list_accounts(owner_id))

    def discoveries(self, owner_id: str) -> tuple[DiscoveredAccount, ...]:
        """Owner's accepted discovered accounts."""
        return tuple(self._repo.list_discoveries(owner_id))

    def links(self, owner_id: str) -> tuple[SourceLink, ...]:
        """Owner's link rows including closed history."""
        return tuple(self._repo.list_links(owner_id))

    def decisions(self, owner_id: str) -> tuple[MappingDecision, ...]:
        """Owner's append-only decisions."""
        return tuple(self._repo.list_decisions(owner_id))

    def open_review_items(self, owner_id: str) -> tuple[ReviewItem, ...]:
        """Owner's open review items."""
        return tuple(
            i for i in self._repo.list_review_items(owner_id) if i.status == "open"
        )

    def review_item_for(self, owner_id: str, key: str) -> ReviewItem | None:
        """Latest review item for a source key (open or resolved)."""
        items = [
            i for i in self._repo.list_review_items(owner_id) if i.source_key == key
        ]
        return items[-1] if items else None

    def _discovery(self, owner_id: str, key: str) -> DiscoveredAccount | None:
        for rec in self._repo.list_discoveries(owner_id):
            if rec.source_key == key:
                return rec
        return None

    def _open_link(self, owner_id: str, key: str) -> SourceLink | None:
        for lk in self._repo.list_links(owner_id):
            if lk.source_key == key and lk.effective_to is None:
                return lk
        return None

    def link_state(self, owner_id: str, key: str) -> str:
        """``included``/``excluded``/``superseded``/``rejected``/``unknown``.

        A discovered account without an owner decision is ``excluded``.
        """
        links = [lk for lk in self._repo.list_links(owner_id) if lk.source_key == key]
        if links:
            return links[-1].link_state
        if self._discovery(owner_id, key) is not None:
            return "excluded"
        if any(r.source_key == key for r in self._repo.list_rejections(owner_id)):
            return "rejected"
        return "unknown"

    def included_account_ids(self, owner_id: str) -> frozenset[str]:
        """Canonical accounts with at least one open included link (once each)."""
        return frozenset(
            lk.account_id
            for lk in self._repo.list_links(owner_id)
            if lk.link_state == "included"
            and lk.effective_to is None
            and lk.account_id is not None
        )

    def _linked_records(
        self, owner_id: str, account_id: str
    ) -> list[DiscoveredAccount]:
        keys = {
            lk.source_key
            for lk in self._repo.list_links(owner_id)
            if lk.account_id == account_id
            and lk.link_state in ("included", "superseded")
        }
        return [
            r for r in self._repo.list_discoveries(owner_id) if r.source_key in keys
        ]

    # ---- suggestions -----------------------------------------------------

    def _suggest(
        self, owner_id: str, rec: DiscoveredAccount
    ) -> tuple[MatchSuggestion, ...]:
        out: list[tuple[tuple[int, int], MatchSuggestion]] = []
        for acct in self._repo.list_accounts(owner_id):
            if acct.lifecycle == "closed":
                continue
            if _norm(acct.institution) != _norm(rec.institution_name):
                continue
            refs = {r.institution_ref for r in self._linked_records(owner_id, acct.id)}
            refs.discard(None)
            ref_match = (
                any(_same_ref(r, rec.institution_ref) for r in refs)
                if refs and rec.institution_ref
                else None
            )
            ev = (
                _evidence("institution", True),
                _evidence(
                    "account_type",
                    _cmp(
                        _norm(acct.account_type) or None,
                        _norm(rec.account_type) or None,
                    ),
                ),
                _evidence("opening_date", _cmp(acct.opening_date, rec.opening_date)),
                _evidence("institution_ref", ref_match),
                _evidence(
                    "masked_suffix",
                    _cmp(
                        last4_digits(acct.masked_label) or None,
                        last4_digits(rec.masked_number) or None,
                    ),
                ),
            )
            rank = (
                sum(1 for e in ev if e.matched and e.strength == "strong"),
                sum(1 for e in ev if e.matched and e.strength == "moderate"),
            )
            out.append((rank, MatchSuggestion(acct.id, ev)))
        out.sort(key=lambda p: (-p[0][0], -p[0][1], p[1].account_id))
        return tuple(s for _, s in out)

    # ---- discovery -------------------------------------------------------

    def _reject_reason(self, rec: DiscoveredAccount) -> str | None:
        if not rec.institution_name or not rec.institution_name.strip():
            return "institution_missing"
        if _norm(rec.institution_name) not in self._allowed:
            return "institution_not_allowed"
        return None

    def _predecessor(
        self, owner_id: str, rec: DiscoveredAccount, present: set[str]
    ) -> SourceLink | None:
        """Find an included link, absent from this batch, for the same account.

        Requires structural evidence: same institution reference digest, or
        same opening date AND account type. Last four alone never qualifies.
        """
        for lk in self._repo.list_links(owner_id):
            if lk.link_state != "included" or lk.effective_to is not None:
                continue
            if lk.source_key in present or lk.source_key == rec.source_key:
                continue
            old = self._discovery(owner_id, lk.source_key)
            if old is None or _norm(old.institution_name) != _norm(
                rec.institution_name
            ):
                continue
            if _same_ref(old.institution_ref, rec.institution_ref):
                return lk
            if _cmp(old.opening_date, rec.opening_date) and _cmp(
                _norm(old.account_type) or None, _norm(rec.account_type) or None
            ):
                return lk
        return None

    def _duplicate_of(
        self, owner_id: str, rec: DiscoveredAccount, batch: Sequence[DiscoveredAccount]
    ) -> DiscoveredAccount | None:
        """Another present account with the same reference via another connection."""
        if not rec.institution_ref:
            return None
        pool = list(batch) + list(self._repo.list_discoveries(owner_id))
        for other in pool:
            if other.source_key == rec.source_key:
                continue
            if not _same_ref(other.institution_ref, rec.institution_ref):
                continue
            if (other.binding_id, other.connection_id) != (
                rec.binding_id,
                rec.connection_id,
            ):
                return other
        return None

    def discover(
        self,
        owner_id: str,
        records: Iterable[DiscoveredAccount],
        *,
        now: datetime,
    ) -> DiscoveryResult:
        """Accept/reject discovered accounts and open review items for new ones.

        Nothing is included or merged here: every new account stays excluded.
        The pass is one unit of work under the owner's mapping lock.
        """
        recs = list(records)
        with self._repo.transaction():
            self._repo.lock_owner(owner_id)
            result = self._discover_locked(owner_id, recs, now)
        logger.info(
            "account discovery: accepted=%d rejected=%d new_items=%d",
            len(result.accepted),
            len(result.rejected),
            len(result.new_review_items),
        )
        return result

    def _discover_locked(
        self, owner_id: str, recs: list[DiscoveredAccount], now: datetime
    ) -> DiscoveryResult:
        accepted: list[DiscoveredAccount] = []
        rejected: list[Rejection] = []
        for rec in recs:
            reason = self._reject_reason(rec)
            if reason:
                rej = Rejection(rec.source_key, rec.provider_account_id, reason)
                if self.link_state(owner_id, rec.source_key) == "unknown":
                    self._repo.add_rejection(owner_id, rej)
                rejected.append(rej)
            else:
                accepted.append(rec)
        present = {r.source_key for r in accepted}
        known = {r.source_key for r in self._repo.list_discoveries(owner_id)}
        new = [r for r in accepted if r.source_key not in known]
        for rec in accepted:
            self._repo.add_discovery(owner_id, rec)
        items: list[ReviewItem] = []
        for rec in new:
            kind, related, pred_key = "mapping_required", None, None
            pred = self._predecessor(owner_id, rec, present)
            dup = None if pred else self._duplicate_of(owner_id, rec, accepted)
            if pred is not None:
                kind, pred_key = "continuity", pred.source_key
            elif dup is not None:
                kind, related = "joint_duplicate", dup.source_key
            suggestions = self._suggest(owner_id, rec)
            if pred is not None and pred.account_id is not None:
                first = [s for s in suggestions if s.account_id == pred.account_id]
                rest = [s for s in suggestions if s.account_id != pred.account_id]
                suggestions = tuple(first + rest)
            item = ReviewItem(
                id=self._new_id(),
                owner_id=owner_id,
                source_key=rec.source_key,
                kind=kind,
                suggestions=suggestions,
                created_at=now,
                related_source_key=related,
                predecessor_source_key=pred_key,
            )
            self._repo.add_review_item(item)
            items.append(item)
        return DiscoveryResult(tuple(accepted), tuple(rejected), tuple(items))

    # ---- owner-side registration and decisions ---------------------------

    def register_existing_account(self, account: CanonicalAccount) -> CanonicalAccount:
        """Register a canonical account from another source (e.g. CSV import)."""
        if mask_label_in_place(account.masked_label) != account.masked_label:
            raise MappingError("label_not_masked")
        self._repo.add_account(account)
        return account

    def _unique_label(self, owner_id: str, base: str) -> str:
        taken = {a.masked_label for a in self._repo.list_accounts(owner_id)}
        if base not in taken:
            return base
        for ch in "bcdefghijklmnopqrstuvwxyz":
            cand = f"{base} ({ch})"
            if cand not in taken:
                return cand
        raise MappingError("label_collision")

    def _target(self, owner_id: str, account_id: str | None) -> CanonicalAccount:
        for acct in self._repo.list_accounts(owner_id):
            if acct.id == account_id:
                return acct
        raise MappingError("target_account_not_found")

    def decide(self, req: DecisionRequest, *, now: datetime) -> MappingDecision:
        """Apply one explicit owner decision. The only path to inclusion.

        Validation and writes run in one unit of work under the owner's mapping
        lock, so a concurrent decision is validated against this one's result.
        """
        if req.decided_by != "owner":
            raise MappingError("owner_decision_required")
        if req.action not in ACTIONS:
            raise MappingError("unknown_action")
        with self._repo.transaction():
            self._repo.lock_owner(req.owner_id)
            decision = self._decide_locked(req, now)
        logger.info("account mapping decision recorded: action=%s", req.action)
        return decision

    def _decide_locked(self, req: DecisionRequest, now: datetime) -> MappingDecision:
        owner = req.owner_id
        rec = self._discovery(owner, req.source_key)
        if rec is None:
            if any(
                r.source_key == req.source_key
                for r in self._repo.list_rejections(owner)
            ):
                raise MappingError("source_rejected")
            raise MappingError("source_not_discovered")
        item = self.review_item_for(owner, req.source_key)
        target: CanonicalAccount | None = None
        new_account: CanonicalAccount | None = None
        if req.action in ("map_existing", "confirm_continuity"):
            target = self._target(owner, req.target_account_id)
        if req.action == "confirm_continuity":
            self._check_continuity(owner, item, target)
        if req.action == "include_new":
            new_account = self._new_account(req, rec)
            target = new_account
        if req.action != "exclude":
            self._enforce_twin_target(owner, rec, item, new_account, target)
        evidence: tuple[Evidence, ...] = ()
        if item is not None and target is not None:
            for sug in item.suggestions:
                if sug.account_id == target.id:
                    evidence = sug.evidence
        elif item is not None and item.suggestions:
            evidence = item.suggestions[0].evidence
        decision = MappingDecision(
            id=self._new_id(),
            owner_id=owner,
            source_key=req.source_key,
            action=req.action,
            decided_by="owner",
            decided_at=now,
            target_account_id=target.id if target else None,
            review_item_id=item.id if item else None,
            evidence=evidence,
        )
        if new_account is not None:
            self._repo.add_account(new_account)
        self._repo.append_decision(decision)
        self._apply(owner, rec, decision, item, now)
        return decision

    def _check_continuity(
        self,
        owner: str,
        item: ReviewItem | None,
        target: CanonicalAccount | None,
    ) -> None:
        """Require continuity to keep the predecessor's account (never move it)."""
        if item is None or item.kind != "continuity":
            raise MappingError("not_a_continuity_item")
        pred = (
            self._open_link(owner, item.predecessor_source_key)
            if item.predecessor_source_key
            else None
        )
        if pred is None or pred.link_state != "included" or pred.account_id is None:
            raise MappingError("predecessor_not_included")
        if target is None or target.id != pred.account_id:
            raise MappingError("continuity_target_mismatch")

    def _twin_keys(
        self, owner: str, rec: DiscoveredAccount, item: ReviewItem | None
    ) -> set[str]:
        """Joint/duplicate twins: related item key plus same reference digest."""
        twins: set[str] = set()
        if item is not None and item.related_source_key:
            twins.add(item.related_source_key)
        if rec.institution_ref:
            for other in self._repo.list_discoveries(owner):
                if other.source_key != rec.source_key and _same_ref(
                    other.institution_ref, rec.institution_ref
                ):
                    twins.add(other.source_key)
        twins.discard(rec.source_key)
        return twins

    def _enforce_twin_target(
        self,
        owner: str,
        rec: DiscoveredAccount,
        item: ReviewItem | None,
        new_account: CanonicalAccount | None,
        target: CanonicalAccount | None,
    ) -> None:
        """Pin every other twin to the canonical account of an included twin."""
        for key in self._twin_keys(owner, rec, item):
            link = self._open_link(owner, key)
            if link is None or link.link_state != "included":
                continue
            if new_account is not None:
                raise MappingError("duplicate_requires_existing_account")
            if target is None or target.id != link.account_id:
                raise MappingError("duplicate_requires_same_account")

    def _new_account(
        self, req: DecisionRequest, rec: DiscoveredAccount
    ) -> CanonicalAccount:
        household = req.household_id or self._household
        if not household:
            raise MappingError("household_required")
        currency = req.base_currency or rec.currency
        if not currency:
            raise MappingError("currency_unknown")
        base = mask_label_in_place(
            f"{rec.institution_name} {rec.account_type or 'Account'} {rec.masked_number}"
        )
        kind = _CATEGORY_TO_KIND.get(_norm(rec.category), "other")
        return CanonicalAccount(
            id=self._new_id(),
            owner_id=req.owner_id,
            household_id=household,
            account_kind=kind,
            institution=rec.institution_name or "",
            masked_label=self._unique_label(req.owner_id, base or "Account"),
            base_currency=currency,
            account_type=rec.account_type,
            opening_date=rec.opening_date,
        )

    def _apply(
        self,
        owner: str,
        rec: DiscoveredAccount,
        decision: MappingDecision,
        item: ReviewItem | None,
        now: datetime,
    ) -> None:
        current = self._open_link(owner, rec.source_key)
        if current is not None:
            self._repo.close_link(owner, current.id, now, current.link_state)
        state = "excluded" if decision.action == "exclude" else "included"
        self._repo.add_link(
            SourceLink(
                id=self._new_id(),
                owner_id=owner,
                account_id=decision.target_account_id if state == "included" else None,
                source_key=rec.source_key,
                binding_id=rec.binding_id,
                remote_account_id=rec.provider_account_id,
                link_state=state,
                decision_id=decision.id,
                effective_from=now,
            )
        )
        if (
            decision.action == "confirm_continuity"
            and item
            and item.predecessor_source_key
        ):
            pred = self._open_link(owner, item.predecessor_source_key)
            if pred is not None:
                self._repo.close_link(owner, pred.id, now, "superseded")
        if item is not None and item.status == "open":
            self._repo.resolve_review_item(owner, item.id, decision.id)
