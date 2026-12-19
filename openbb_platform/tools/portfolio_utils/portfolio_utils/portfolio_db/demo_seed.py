r"""Synthetic demo database seed (#1686, epic #1540 demo track).

Fills a **separate, synthetic-only** pair of schemas (``openbb_portfolio_demo``
and ``openbb_snaptrade_cache_demo`` by default) so the advisor Workspace, the
canonical read API and the mirror status API can be shown end to end. It never
touches ``openbb_portfolio``, the source mirror or the FMP cache, and never reads
real exports, personal databases, ``user_settings.json``, ``DB_*`` or ``MYSQL_*``.

What it does, through the real code paths so every trigger and fence applies:

1. Creates both schemas (``--reset`` drops and recreates them first) and runs the
   real migrations in the runbook's apply order
   (``docs/operations/portfolio-data-platform-runbook.md`` section 2), as the one
   seeding account (it is the trigger definer). Grants are not applied: the demo
   has no per-role users (see the README for a read-only demo user). The compat
   views use ``DEFINER = CURRENT_USER`` instead of the locked view definer.
2. Bootstrap identity rows (owners, households, accounts, instruments, source
   links, the connector binding) are plain INSERTs, as in the live tests: no
   production writer exists for them.
3. Consents and the connector lifecycle go through :class:`ConnectorControl`
   over MySQL; SnapTrade evidence through :class:`MirrorRepository` (encrypted
   with throwaway in-process keys); owner approvals through
   :func:`record_owner_decision`; positions, balances and activities through the
   snapshot and activity publishers (including a correction and a cancellation);
   the erasure through :class:`ErasureService` (preview, then confirm) with a
   demo tombstone ledger; the approval policy through
   :func:`create_policy_version`.

Data: one demo owner with a SnapTrade-sourced brokerage account and a
CSV-sourced IRA, plus a second demo owner whose SnapTrade connector is
disconnected and erased. Round values, the fixed ticker basket
:data:`BASKET`, fake labels; dates are relative to the seed time so the demo
reads as fresh.

Guards (each refusal exits 2 before any connection): the schema names must end
in ``_demo`` and must not name a live schema; the host must be loopback or the
exact ``--allow-host`` value; the password comes only from ``--password-file``
or :data:`PASSWORD_ENV` and is never printed; the ledger file name must contain
``demo``. ``--dry-run`` prints the planned row counts only and never connects.
A re-run on a seeded database changes nothing (exit 0); a partial seed asks for
``--reset``.

Usage (from ``openbb_platform/tools/portfolio_utils``)::

    python -m portfolio_utils.portfolio_db.demo_seed --dry-run
    python -m portfolio_utils.portfolio_db.demo_seed --port 34086 --user root \\
        --password-file /path/to/pw --ledger /abs/path/erasure.demo.ledger [--reset]
"""

# CLI: prints are its output (counts and names only, never credentials or values).
# ruff: noqa: T201, S608
# pylint: disable=too-many-lines,too-many-locals,too-many-positional-arguments
# pylint: disable=unused-argument,line-too-long

from __future__ import annotations

import argparse
import contextlib
import io
import os
import re
import sys
import uuid
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from typing import Any

from ..db_tls import DbTlsError, tls_kwargs
from ..snaptrade_normalize.types import Amount, FieldState

DEFAULT_DATABASE = "openbb_portfolio_demo"
DEFAULT_MIRROR_DATABASE = "openbb_snaptrade_cache_demo"
DEMO_SUFFIX = "_demo"
PASSWORD_ENV = "PDP_DEMO_DB_PASSWORD"  # noqa: S105  # nosec B105 (a variable name)
LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost"})
#: Live schema names (and stems) a demo target must never be or contain.
LIVE_STEMS = ("openbb_portfolio", "openbb_snaptrade_cache")
FORBIDDEN_STEMS = ("openbb_fmp_cache",)
_NAME = re.compile(r"[a-z][a-z0-9_]{0,63}")
SEED_MARKER = ("demo_seed_1686", "1")  # (name, version) in schema_migrations
#: The fixed ticker basket: symbol -> (kind, round price in USD).
BASKET: Mapping[str, tuple[str, str]] = {
    "AAPL": ("equity", "200"),
    "MSFT": ("equity", "400"),
    "VTI": ("etf", "250"),
    "BND": ("etf", "100"),
    "SPY": ("etf", "500"),
}
_NS = uuid.UUID("16861686-0000-5000-8000-000000001686")  # demo-only id namespace


class DemoSeedRefused(ValueError):
    """A guard refused the run (message is a fixed, value-free reason)."""


# ---- guards -------------------------------------------------------------------


def check_database(name: str, *, live_stem: str) -> str:
    """Return ``name`` if it is an allowed demo schema name, else refuse.

    ``live_stem`` is the live schema this demo stands in for: the name may
    contain it only as ``<live_stem>_demo``.
    """
    if not isinstance(name, str) or not _NAME.fullmatch(name):
        raise DemoSeedRefused("database name must be a lowercase identifier")
    if not name.endswith(DEMO_SUFFIX) or name == DEMO_SUFFIX.lstrip("_"):
        raise DemoSeedRefused("database name must end with _demo")
    if any(stem in name for stem in FORBIDDEN_STEMS):
        raise DemoSeedRefused("the FMP cache schemas are never a demo target")
    for stem in LIVE_STEMS:
        if stem in name and f"{stem}{DEMO_SUFFIX}" not in name:
            raise DemoSeedRefused(f"refused: names a live schema ({stem})")
    if live_stem not in LIVE_STEMS:
        raise DemoSeedRefused("unknown live stem")
    return name


def check_host(host: str, allow_host: str | None) -> str:
    """Loopback, or exactly the ``--allow-host`` value; anything else refuses."""
    h = (host or "").strip().lower()
    if h in LOOPBACK_HOSTS:
        return h
    if allow_host and h == allow_host.strip().lower():
        return h
    raise DemoSeedRefused("host is not loopback and not the --allow-host value")


def read_password(
    password_file: str | None, env: Mapping[str, str] | None = None
) -> str:
    """Return the password from ``--password-file`` or :data:`PASSWORD_ENV`."""
    if password_file:
        try:
            text = Path(password_file).read_text(encoding="utf-8")
        except OSError:
            raise DemoSeedRefused("password file is not readable") from None
        value = text.strip("\r\n")  # a trailing CR from Windows editors too
    else:
        value = (os.environ if env is None else env).get(PASSWORD_ENV, "")
    if not value:
        raise DemoSeedRefused(
            f"no password: pass --password-file or set {PASSWORD_ENV}"
        )
    return value


def check_ledger(path: str | None) -> Path:
    """Return the demo ledger path: absolute, file name contains ``demo``."""
    if not path:
        raise DemoSeedRefused("--ledger is required (absolute path to a demo ledger)")
    p = Path(path)
    if not p.is_absolute():
        raise DemoSeedRefused("--ledger must be an absolute path")
    if "demo" not in p.name.lower():
        raise DemoSeedRefused("--ledger file name must contain 'demo'")
    return p


# ---- plan (what --dry-run prints) ---------------------------------------------

#: Rows the seed creates per table (a dry run prints these; no connection).
PLAN: Mapping[str, int] = {
    "owners": 2,
    "households": 2,
    "accounts": 3,
    "instruments": 2 * len(BASKET),
    "connector_bindings": 2,
    "consents approved": 2,
    "account_source_links": 3,
    "mirror sync runs": 2,
    "mirror batches": 4,
    "positions publishes": 5,
    "balances publishes": 3,
    "activity batches": 4,
    "activity corrections": 1,
    "activity cancellations": 1,
    "connector disconnects": 1,
    "erasures (owner b, SnapTrade data)": 1,
    "auto-publish policy versions": 1,
}


# ---- connection ---------------------------------------------------------------


@dataclass(frozen=True)
class Target:
    """Validated server settings (password hidden from repr)."""

    host: str
    port: int
    user: str
    password: str = field(repr=False)
    tls: str = "required"
    tls_ca: str | None = None

    def connect(self, database: str | None, autocommit: bool = False) -> Any:
        """Open a pymysql connection (strict session, autocommit off by default)."""
        import pymysql  # noqa: PLC0415  # pylint: disable=import-outside-toplevel

        return pymysql.connect(
            host=self.host,
            port=self.port,
            user=self.user,
            password=self.password,
            database=database,
            charset="utf8mb4",
            autocommit=autocommit,
            connect_timeout=10,
            **tls_kwargs(self.tls, self.host, self.tls_ca),
        )


def _exec(conn: Any, sql: str, args: Sequence[Any] | None = None) -> Any:
    cur = conn.cursor()
    cur.execute(sql, args)
    return cur


def _id(*parts: str) -> str:
    return str(uuid.uuid5(_NS, "|".join(parts)))


def val(x: str) -> Amount:
    """Return a present value (exact decimal text)."""
    return Amount(FieldState.VALUE, Decimal(x))


NULL = Amount(FieldState.NULL)


# ---- migrations ---------------------------------------------------------------


def _portfolio_migrations() -> list[Any]:
    """Return the canonical migrations in the runbook's apply order."""
    # pylint: disable=import-outside-toplevel
    from . import (
        migrate_activity_lifecycle,
        migrate_activity_supersession,
        migrate_auto_decision_guard,
        migrate_auto_publish,
        migrate_compat,
        migrate_connector_binding_creation,
        migrate_connector_guards,
        migrate_connector_secret_ref_update,
        migrate_consent_revocation_final,
        migrate_core,
        migrate_decision_immutability,
        migrate_erasure,
        migrate_erasure_era,
        migrate_erasure_hardening,
        migrate_erasure_lifecycle_guard,
        migrate_erasure_repoint,
        migrate_facts,
        migrate_generation_intervals,
        migrate_hold_release,
        migrate_lifecycle_channel,
        migrate_mapping,
        migrate_owner_control_binding_insert_revoke,
        migrate_owner_control_update_revoke,
        migrate_owner_decisions,
        migrate_pointer_rollback,
        migrate_policy_uniqueness,
        migrate_publication,
        migrate_publisher_decision_revoke,
        migrate_sweep_classification,
    )

    return [
        m.MIGRATION
        for m in (
            migrate_core,
            migrate_facts,
            migrate_publication,
            migrate_policy_uniqueness,
            migrate_owner_decisions,
            migrate_decision_immutability,
            migrate_connector_guards,
            migrate_connector_binding_creation,  # #1710
            migrate_connector_secret_ref_update,  # #1726
            migrate_erasure,
            migrate_erasure_hardening,
            migrate_auto_publish,
            migrate_pointer_rollback,
            migrate_lifecycle_channel,
            migrate_generation_intervals,
            migrate_auto_decision_guard,
            migrate_publisher_decision_revoke,
            migrate_owner_control_update_revoke,
            migrate_consent_revocation_final,
            migrate_owner_control_binding_insert_revoke,
            migrate_erasure_repoint,
            migrate_activity_lifecycle,
            migrate_erasure_lifecycle_guard,
            migrate_erasure_era,  # #1751
            migrate_sweep_classification,  # #1634
            migrate_hold_release,  # #1626
            migrate_activity_supersession,  # #1607
            migrate_mapping,
            migrate_compat,
        )
    ]


def _demo_migration(migration: Any, database: str) -> Any:
    """Retarget one migration at the demo schema (compat views: CURRENT_USER)."""
    # pylint: disable=import-outside-toplevel
    from . import _migrate, migrate_compat, migrate_compat_views

    if migration is migrate_compat.MIGRATION:
        tables = tuple(
            _migrate.Table(
                t.name,
                t.ddl.replace(
                    f"DEFINER = {migrate_compat_views.DEFINER}",
                    "DEFINER = CURRENT_USER",
                ),
                t.guard,
            )
            for t in migration.tables
        )
        migration = replace(migration, tables=tables)
    return replace(migration, database=database)


# ---- the seeder ---------------------------------------------------------------


@dataclass
class Owner:
    """One synthetic owner's ids."""

    id: str
    household: str
    accounts: dict[str, str] = field(default_factory=dict)
    instruments: dict[str, str] = field(default_factory=dict)
    binding: str = ""
    remote: dict[str, str] = field(default_factory=dict)


class Seeder:  # pylint: disable=too-many-instance-attributes
    """Seeds one demo schema pair on one server through the real writers."""

    def __init__(  # pylint: disable=too-many-arguments
        self,
        target: Target,
        database: str,
        mirror: str,
        ledger: Path,
        out: Callable[[str], None] = print,
        now: datetime | None = None,
    ) -> None:
        self.t = target
        self.db = check_database(database, live_stem="openbb_portfolio")
        self.mirror = check_database(mirror, live_stem="openbb_snaptrade_cache")
        if self.db == self.mirror:
            raise DemoSeedRefused("portfolio and mirror demo schemas must differ")
        self.ledger_path = ledger
        self.out = out
        self.now = (now or datetime.now(timezone.utc)).replace(
            minute=0, second=0, microsecond=0
        )
        self._keys = _DemoKeys()

    # -- connections ----------------------------------------------------------
    def core(self, _db: str | None = None) -> Any:
        """Transactional connection to the demo canonical schema."""
        return self.t.connect(self.db)

    def mirror_conn(self) -> Any:
        """Transactional connection to the demo mirror schema."""
        return self.t.connect(self.mirror)

    def _with(self, fn: Callable[[Any], Any]) -> Any:
        conn = self.core()
        try:
            return fn(conn)
        finally:
            conn.close()

    # -- schemas --------------------------------------------------------------
    def ensure_schemas(self, reset: bool) -> None:
        """Create both demo schemas; ``reset`` drops them first."""
        conn = self.t.connect(None, autocommit=True)
        try:
            for name in (self.db, self.mirror):
                if reset:
                    _exec(conn, f"DROP DATABASE IF EXISTS `{name}`")
                _exec(
                    conn,
                    f"CREATE DATABASE IF NOT EXISTS `{name}` CHARACTER SET utf8mb4",
                )
        finally:
            conn.close()
        if reset and self.ledger_path.exists():
            self.ledger_path.unlink()

    def migrate(self) -> None:
        """Apply the mirror and canonical migrations (each re-run is a no-op)."""
        # pylint: disable=import-outside-toplevel,protected-access
        from ..snaptrade_cache import (
            migrate_mirror_erasure as mme,
            migrate_source_mirror as mm,
        )
        from . import (
            _migrate,
            migrate_activity_lifecycle as mal,
            migrate_generation_intervals as mgi,
        )

        sink = io.StringIO()  # the modules print DDL summaries; keep output to counts
        for module in (mm, mme):
            conn = self.mirror_conn()
            try:
                with contextlib.redirect_stdout(sink), contextlib.redirect_stderr(sink):
                    code = module._apply(conn, self.mirror)
            finally:
                conn.close()
            if code != 0:
                raise RuntimeError(f"mirror migration failed (exit {code})")
        for migration in _portfolio_migrations():
            code = _migrate.run_migration(
                _demo_migration(migration, self.db),
                ["--apply", "--yes"],
                connect=self.core,
                out=sink.write,
            )
            if code != 0:
                raise RuntimeError(f"migration {migration.name} failed (exit {code})")
        # Production steps 9(g) and 16(g): a fresh schema needs no backfill;
        # close both for good.
        conn = self.core()
        try:
            for closed in (mgi.CLOSED_TABLE, mal.CLOSED_TABLE):
                _exec(conn, f"INSERT IGNORE INTO {closed} (id) VALUES (1)")
            conn.commit()
        finally:
            conn.close()
        self.out(f"migrations: {len(_portfolio_migrations())} canonical + 2 mirror")

    # -- state ----------------------------------------------------------------
    def state(self) -> str:
        """``done`` (marker present), ``partial`` (owner rows, no marker) or ``empty``."""

        def read(conn: Any) -> str:
            row = _exec(
                conn,
                "SELECT COUNT(*) FROM schema_migrations WHERE name=%s AND version=%s",
                SEED_MARKER,
            ).fetchone()
            if int(row[0]):
                return "done"
            owners = _exec(conn, "SELECT COUNT(*) FROM owners").fetchone()
            return "partial" if int(owners[0]) else "empty"

        return self._with(read)

    def counts(self) -> dict[str, int]:
        """Row counts of the main demo tables (no values)."""
        tables = (
            "owners",
            "accounts",
            "consent_policies",
            "account_snapshots",
            "position_snapshots",
            "balances",
            "activities",
            "activity_revisions",
            "canonical_generations",
            "reconciliation_decisions",
            "approval_policies",
            "erasure_tombstones",
        )

        def read(conn: Any) -> dict[str, int]:
            out = {
                t: int(_exec(conn, f"SELECT COUNT(*) FROM {t}").fetchone()[0])
                for t in tables
            }
            for t in (
                "source_sync_runs",
                "source_snapshot_batches",
                "source_fetch_coverage",
            ):
                n = _exec(conn, f"SELECT COUNT(*) FROM `{self.mirror}`.{t}").fetchone()[
                    0
                ]
                out[f"mirror.{t}"] = int(n)
            return out

        return self._with(read)

    # -- bootstrap rows (no production writer exists for these) ----------------
    def _owner(self, slug: str, accounts: Sequence[tuple[str, str, str]]) -> Owner:
        o = Owner(_id("owner", slug), _id("household", slug))

        def write(conn: Any) -> None:
            _exec(
                conn,
                "INSERT INTO owners (id, owner_id, label) VALUES (%s,%s,%s)",
                (o.id, o.id, f"Demo owner {slug}"),
            )
            _exec(
                conn,
                "INSERT INTO households (id, owner_id, slug) VALUES (%s,%s,%s)",
                (o.household, o.id, f"demo-household-{slug}"),
            )
            for key, label, institution in accounts:
                aid = _id("account", slug, key)
                o.accounts[key] = aid
                _exec(
                    conn,
                    "INSERT INTO accounts (id, owner_id, household_id, account_kind,"
                    " institution, masked_label, base_currency) VALUES"
                    " (%s,%s,%s,'investment',%s,%s,'USD')",
                    (aid, o.id, o.household, institution, label),
                )
            for symbol, (kind, _price) in BASKET.items():
                iid = _id("instrument", slug, symbol)
                o.instruments[symbol] = iid
                _exec(
                    conn,
                    "INSERT INTO instruments (id, owner_id, kind, primary_symbol,"
                    " currency) VALUES (%s,%s,%s,%s,'USD')",
                    (iid, o.id, kind, symbol),
                )
            conn.commit()

        self._with(write)
        return o

    def _binding(self, o: Owner, slug: str) -> None:
        o.binding = _id("binding", slug)

        def write(conn: Any) -> None:
            _exec(
                conn,
                "INSERT INTO connector_bindings (id, owner_id, provider, secret_ref,"
                " state) VALUES (%s,%s,'snaptrade',%s,'consent_required')",
                (o.binding, o.id, f"demo-synthetic-key-ref-{slug}"),
            )
            conn.commit()

        self._with(write)

    def _link(self, o: Owner, account: str, kind: str) -> None:
        def write(conn: Any) -> None:
            _exec(
                conn,
                "INSERT INTO account_source_links (id, owner_id, account_id,"
                " source_kind, binding_id, source_key, link_state, effective_from,"
                " active_marker) VALUES (%s,%s,%s,%s,%s,%s,'included',%s,1)",
                (
                    _id("link", o.id, account, kind),
                    o.id,
                    account,
                    kind,
                    o.binding if kind == "snaptrade" else None,
                    f"{kind}:demo:{account[:8]}",
                    self.now.replace(tzinfo=None) - timedelta(days=10),
                ),
            )
            conn.commit()

        self._with(write)

    # -- real code paths ------------------------------------------------------
    def control(self) -> Any:
        """:class:`ConnectorControl` over MySQL on the demo schema."""
        # pylint: disable=import-outside-toplevel
        from .connector_control import ConnectorControl, InMemoryJobQueue
        from .connector_control_mysql import MySqlControlRepository

        # Demo schema via constructor args; its SELECT DATABASE() check still runs.
        repo = MySqlControlRepository(
            connect=self.core, database=self.db, allowed=self.db
        )
        return ConnectorControl(repo, InMemoryJobQueue(), channel=None)

    def _mirror_repo(self) -> Any:
        # pylint: disable=import-outside-toplevel
        from ..snaptrade_cache.repository import MirrorRepository, StoragePolicy

        return MirrorRepository(
            self.mirror_conn,
            self._keys,
            StoragePolicy(capacity_bytes=10**12),
            database=self.mirror,
        )

    def _mirror_sync(self, o: Owner, consent_id: str, epoch: int, slug: str) -> dict:
        """One complete sync run: positions_all and balances_v2 per remote account."""
        # pylint: disable=import-outside-toplevel
        from ..snaptrade_cache.repository import FetchCompleteness, Page

        repo = self._mirror_repo()
        run = repo.start_sync_run(
            binding_id=o.binding,
            consent_policy_id=consent_id,
            policy_epoch=epoch,
            requested_by="owner",
            scope={"resources": ["positions_all", "balances_v2"]},
        )
        as_of = self._iso(self.now - timedelta(hours=1))
        batches: dict[str, str] = {}
        for key, remote in o.remote.items():
            holdings = HOLDINGS[slug][key]["snaptrade"][-1]
            positions = {
                "results": [
                    {
                        "instrument": {
                            "kind": "stock" if BASKET[s][0] == "equity" else "etf",
                            "id": _id("remote-instrument", s),
                            "symbol": s,
                            "raw_symbol": s,
                            "description": f"DEMO {s}",
                            "currency": "USD",
                            "exchange": "DEMO",
                            "figi_instrument": None,
                        },
                        "units": units,
                        "price": BASKET[s][1],
                        "cost_basis": str(
                            Decimal(units) * Decimal(BASKET[s][1]) * Decimal("0.8")
                        ),
                        "currency": "USD",
                        "cash_equivalent": False,
                    }
                    for s, units in holdings
                ],
                "data_freshness": {"as_of": as_of},
            }
            cash = CASH[slug][key][1]
            balances = {
                "account_id": remote,
                "cash_or_margin": "cash",
                "net_value": {
                    "amount": str(_net(holdings) + Decimal(cash)),
                    "currency": "USD",
                },
                "cash": [{"currency": "USD", "amount": cash}],
                "buying_power": [
                    {"currency": "USD", "amount": cash, "basis": "settled"}
                ],
                "data_freshness": {"as_of": as_of},
            }
            for resource, body, op in (
                ("positions_all", positions, "get_positions"),
                ("balances_v2", balances, "get_balances"),
            ):
                res = repo.write_batch(
                    run,
                    binding_id=o.binding,
                    remote_account_id=remote,
                    resource=resource,
                    pages=[Page(body=body, operation=op)],
                    completeness=FetchCompleteness(complete=True, expected_pages=1),
                    schema_version="demo-snaptrade-openapi",
                    adapter_version="demo-adapter/1",
                )
                if not res.success:
                    raise RuntimeError("mirror batch was not complete")
                batches[f"{key}:{resource}"] = res.batch_id
        repo.complete_sync_run(
            run, {"requests": 2 * len(o.remote), "pages": 2 * len(o.remote)}
        )
        return batches

    @staticmethod
    def _iso(value: datetime) -> str:
        return value.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

    def _approve(self, c: Any) -> dict[str, str]:
        """Record the owner's approval of exactly this candidate."""
        # pylint: disable=import-outside-toplevel
        from ..import_wizard.sync_batches import targets
        from .publish import owner_decisions as od

        epoch = self.control().current_epoch(c.owner_id)
        req = od.OwnerDecisionRequest(
            owner_id=c.owner_id,
            action="approve",
            reviewed_sha256=c.candidate_sha256,
            source_kind=c.source_kind,
            candidate_epoch=epoch,
            targets=targets(c),
        )
        conn = self.core()
        try:
            report = od.record_owner_decision(conn, req, database=self.db, apply=True)
        finally:
            conn.close()
        return dict(report.decision_ids)

    def _snapshot(  # pylint: disable=too-many-arguments
        self,
        o: Owner,
        account: str,
        resource: str,
        kind: str,
        as_of: datetime,
        rows: Sequence[Any],
        source_ref: str,
    ) -> Any:
        # pylint: disable=import-outside-toplevel
        from .policy.owner_policies import schema_versions
        from .publish import snapshots as sp

        adapter, normalizer = (
            schema_versions(resource)
            if kind == "snaptrade"
            else ("demo-csv-import/1", "demo-csv/1")
        )
        c = sp.SnapshotCandidate(
            owner_id=o.id,
            account_id=account,
            resource=resource,
            source_kind=kind,
            valid_as_of=as_of,
            observed_at=as_of + timedelta(minutes=5),
            completeness="complete",
            adapter_version=adapter,
            normalizer_version=normalizer,
            source_ref=source_ref,
            policy_epoch=self.control().current_epoch(o.id),
            positions=tuple(rows) if resource == "positions" else (),
            balances=tuple(rows) if resource == "balances" else (),
        )
        ids = self._approve(c)
        conn = self.core()
        try:
            res = sp.publish_snapshot(
                conn, c, approval_ref=ids[c.candidate_ref], database=self.db
            )
        finally:
            conn.close()
        if res.outcome != sp.OUTCOME_PUBLISHED:
            raise RuntimeError(f"snapshot not published ({res.outcome})")
        return res

    def _activities(  # pylint: disable=too-many-arguments
        self,
        o: Owner,
        account: str,
        kind: str,
        as_of: datetime,
        rows: Sequence[Any],
        ref: str,
    ) -> Any:
        # pylint: disable=import-outside-toplevel
        from .policy.owner_policies import schema_versions
        from .publish import activities as ap

        adapter, normalizer = (
            schema_versions("activities")
            if kind == "snaptrade"
            else ("demo-csv-import/1", "demo-csv/1")
        )
        c = ap.ActivityCandidate(
            owner_id=o.id,
            account_id=account,
            source_kind=kind,
            valid_as_of=as_of,
            observed_at=as_of + timedelta(minutes=5),
            adapter_version=adapter,
            normalizer_version=normalizer,
            source_ref=ref,
            policy_epoch=self.control().current_epoch(o.id),
            rows=tuple(rows),
        )
        ids = self._approve(c)
        approvals = {r.lineage_key: ids[c.revision_ref(r)] for r in c.rows}
        conn = self.core()
        try:
            res = ap.publish_activities(conn, c, approvals=approvals, database=self.db)
        finally:
            conn.close()
        if res.outcome != ap.OUTCOME_PUBLISHED:
            raise RuntimeError(f"activities not published ({res.outcome})")
        return res

    def _publish_owner(
        self, o: Owner, slug: str, kinds: Mapping[str, str], batches: dict
    ) -> None:
        """Positions (two generations), balances and activities per account."""
        # pylint: disable=import-outside-toplevel
        from .publish import (
            activities as ap,
            snapshots as sp,
        )

        for key, kind in kinds.items():
            account = o.accounts[key]
            gens = HOLDINGS[slug][key][kind]
            for n, holdings in enumerate(gens):
                as_of = self.now - timedelta(days=len(gens) - n, hours=2)
                rows = [
                    sp.PositionRow(
                        instrument_id=o.instruments[s],
                        position_discriminator="",
                        currency="USD",
                        units=val(units),
                        price=val(BASKET[s][1]),
                        market_value=val(str(Decimal(units) * Decimal(BASKET[s][1]))),
                        cost_basis_total=val(
                            str(Decimal(units) * Decimal(BASKET[s][1]) * Decimal("0.8"))
                        ),
                        cost_basis_per_unit=NULL,
                    )
                    for s, units in holdings
                ]
                ref = (
                    f"batch:{batches.get(f'{key}:positions_all', 'csv-demo')}"
                    if kind == "snaptrade"
                    else f"csv:demo-positions-{n + 1}"
                )
                self._snapshot(o, account, "positions", kind, as_of, rows, ref)
            cash_kind, cash = CASH[slug][key]
            self._snapshot(
                o,
                account,
                "balances",
                cash_kind,
                self.now - timedelta(hours=2),
                [sp.BalanceRow("cash", "USD", val(cash))],
                (
                    f"batch:{batches.get(f'{key}:balances_v2', 'csv-demo')}"
                    if cash_kind == "snaptrade"
                    else "csv:demo-balances-1"
                ),
            )
            first = self._activity_rows(o, slug, key, kind)
            day = self.now - timedelta(days=3)
            self._activities(o, account, kind, day, first, f"{kind}:demo-activities-1")
            if kind == "snaptrade" and slug == "a":
                # a correction (dividend 20 -> 25) and a cancellation (the AAPL buy)
                div = next(r for r in first if r.activity_class == "dividend")
                buy = next(
                    r
                    for r in first
                    if r.original_type == "BUY"
                    and r.instrument_id == o.instruments["AAPL"]
                )
                fixes = [
                    replace(
                        div,
                        amount=val("25"),
                        valid_as_of=day + timedelta(days=1),
                        supersedes_content_sha256=div.content_sha256,
                    ),
                    replace(
                        buy,
                        lifecycle=ap.LIFECYCLE_CANCELLED,
                        valid_as_of=day + timedelta(days=1),
                        supersedes_content_sha256=buy.content_sha256,
                    ),
                ]
                self._activities(
                    o,
                    account,
                    kind,
                    day + timedelta(days=1),
                    fixes,
                    f"{kind}:demo-activities-2",
                )

    def _activity_rows(self, o: Owner, slug: str, key: str, kind: str) -> list[Any]:
        # pylint: disable=import-outside-toplevel
        from .publish import activities as ap

        day = self.now - timedelta(days=3)
        prefix = (
            f"snaptrade:{o.binding}:{o.remote.get(key, '')}"
            if kind == "snaptrade"
            else f"csv_import:demo:{key}"
        )
        rows = []
        for n, (klass, otype, symbol, units, amount) in enumerate(
            ACTIVITIES[slug][key], 1
        ):
            rows.append(
                ap.ActivityRevisionRow(
                    lineage_key=f"{prefix}:t{n:04d}",
                    activity_class=klass,
                    trade_date=(day - timedelta(days=n)).date(),
                    original_type=otype,
                    currency="USD",
                    valid_as_of=day,
                    instrument_id=o.instruments[symbol] if symbol else None,
                    units=val(units) if units else NULL,
                    price=val(BASKET[symbol][1]) if symbol and units else NULL,
                    amount=val(amount),
                    fee=val("0"),
                    description=f"Demo {otype.lower()}",
                )
            )
        return rows

    def _erase(self, o: Owner) -> dict[str, Any]:
        """Disconnect, preview and confirm a local erasure of owner B's connector."""
        # pylint: disable=import-outside-toplevel
        from .erasure import ErasureService
        from .erasure_ledger import TombstoneLedger
        from .erasure_mysql import MySqlErasureStore

        control = self.control()
        control.disconnect(o.id, "snaptrade", confirm="disconnect")
        store = MySqlErasureStore(
            connect=self.core,
            database=self.db,
            mirror_database=self.mirror,
            allowed=self.db,
        )
        service = ErasureService(control, store, TombstoneLedger(self.ledger_path))
        preview = service.preview(o.id, "snaptrade", "owner")
        result = service.confirm(
            o.id,
            "snaptrade",
            "owner",
            preview["preview_sha256"],
            preview["confirm_token"],
            "erase",
        )
        if result.get("status") != "erased":
            raise RuntimeError("erasure did not complete")
        return result

    def _policy(self, o: Owner) -> None:
        """Create an auto-publish policy version for the brokerage account."""
        # pylint: disable=import-outside-toplevel
        from .policy import auto_publish as ap_policy
        from .policy.owner_policies import CreateRequest, create_policy_version

        req = CreateRequest(
            owner_id=o.id,
            accounts=(o.accounts["brokerage"],),
            resources=("positions", "balances", "activities"),
            expected_epoch=self.control().current_epoch(o.id),
        )
        conn = self.core()
        try:
            create_policy_version(
                conn, req, apply=True, database=self.db, env={ap_policy.ENABLE_ENV: "1"}
            )
        finally:
            conn.close()

    def _ensure_ledger(self) -> None:
        # pylint: disable=import-outside-toplevel
        from .erasure_ledger import LEDGER_ENV, TombstoneLedger

        if not self.ledger_path.exists():
            TombstoneLedger.create(self.ledger_path)
        # The publishers read the restore-fence ledger from the environment; this
        # process only, and only the demo ledger.
        os.environ[LEDGER_ENV] = str(self.ledger_path)

    def seed(self) -> None:
        """Write the whole demo data set (call on an ``empty`` schema)."""
        self._ensure_ledger()
        control = self.control()
        resources = ("accounts", "positions", "balances", "transactions")
        owners: dict[str, Owner] = {}
        for slug, accounts in OWNER_ACCOUNTS.items():
            o = self._owner(slug, accounts)
            owners[slug] = o
            self._binding(o, slug)
            control.approve_consent(o.id, "snaptrade", f"demo-{slug}-v1", resources)
            for key, kind in SOURCES[slug].items():
                self._link(o, o.accounts[key], kind)
                if kind == "snaptrade":
                    o.remote[key] = f"demo-remote-{slug}-{key}"
            consent = control.repo.active_consent(o.id, "snaptrade")
            batches = self._mirror_sync(
                o, consent.id, control.current_epoch(o.id), slug
            )
            self._publish_owner(o, slug, SOURCES[slug], batches)
        self._erase(owners["b"])
        self._policy(owners["a"])

        def mark(conn: Any) -> None:
            _exec(
                conn,
                "INSERT INTO schema_migrations (name, version) VALUES (%s,%s)",
                SEED_MARKER,
            )
            conn.commit()

        self._with(mark)
        self.out(f"demo owner id (PDP_READ_API_OWNER_ID): {owners['a'].id}")


class _DemoKeys:
    """Throwaway in-process mirror keys: demo payloads are unreadable afterwards."""

    def __init__(self) -> None:
        self._enc, self._addr = os.urandom(32), os.urandom(32)

    def active_key_id(self) -> str:
        """Key id stored with each payload."""
        return "demo-ephemeral"

    def encryption_key(self, key_id: str) -> bytes:  # noqa: ARG002
        """AES-256-GCM key."""
        return self._enc

    def addressing_key(self) -> bytes:
        """HMAC addressing key."""
        return self._addr


def _net(holdings: Sequence[tuple[str, str]]) -> Decimal:
    return sum((Decimal(u) * Decimal(BASKET[s][1]) for s, u in holdings), Decimal(0))


# ---- the synthetic data set (shape documented in the README) -----------------

#: Owner slug -> accounts (key, masked label, institution).
OWNER_ACCOUNTS: Mapping[str, tuple[tuple[str, str, str], ...]] = {
    "a": (
        ("brokerage", "Demo Brokerage ****0001", "Demo Broker"),
        ("ira", "Demo IRA ****0002", "Demo CSV Custodian"),
    ),
    "b": (("closed", "Demo Closed ****0009", "Demo Broker"),),
}
#: Owner slug -> account key -> source kind of its facts.
SOURCES: Mapping[str, Mapping[str, str]] = {
    "a": {"brokerage": "snaptrade", "ira": "csv_import"},
    "b": {"closed": "snaptrade"},
}
#: Positions generations per account and source: (symbol, units); the last is effective.
HOLDINGS: Mapping[
    str, Mapping[str, Mapping[str, tuple[tuple[tuple[str, str], ...], ...]]]
] = {
    "a": {
        "brokerage": {
            "snaptrade": (
                (("AAPL", "10"), ("MSFT", "10"), ("VTI", "20")),
                (("AAPL", "10"), ("MSFT", "10"), ("VTI", "24")),
            )
        },
        "ira": {
            "csv_import": (
                (("BND", "50"), ("SPY", "10")),
                (("BND", "50"), ("SPY", "12")),
            )
        },
    },
    "b": {"closed": {"snaptrade": ((("SPY", "2"),),)}},
}
#: Cash balance per account: (source kind, amount).
CASH: Mapping[str, Mapping[str, tuple[str, str]]] = {
    "a": {"brokerage": ("snaptrade", "1000"), "ira": ("csv_import", "500")},
    "b": {"closed": ("snaptrade", "100")},
}
#: Activities per account: (class, original type, symbol, units, amount).
ACTIVITIES: Mapping[
    str, Mapping[str, tuple[tuple[str, str, str | None, str | None, str], ...]]
] = {
    "a": {
        "brokerage": (
            ("buy", "BUY", "VTI", "4", "-1000"),
            ("dividend", "DIV", "MSFT", None, "20"),
            ("buy", "BUY", "AAPL", "1", "-200"),
        ),
        "ira": (
            ("deposit", "DEPOSIT", None, None, "1000"),
            ("buy", "BUY", "SPY", "2", "-1000"),
        ),
    },
    "b": {"closed": (("buy", "BUY", "SPY", "2", "-1000"),)},
}


# ---- CLI ----------------------------------------------------------------------


def _parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        description="Seed the synthetic demo database (never a live schema)."
    )
    p.add_argument("--database", default=DEFAULT_DATABASE)
    p.add_argument("--mirror-database", default=DEFAULT_MIRROR_DATABASE)
    p.add_argument("--host", default="127.0.0.1")
    p.add_argument("--allow-host", default=None, help="one explicit non-loopback host")
    p.add_argument("--port", type=int, default=None)
    p.add_argument("--user", default=None)
    p.add_argument("--password-file", default=None, help=f"else ${PASSWORD_ENV}")
    p.add_argument(
        "--tls", default="required", choices=("required", "verify", "disabled")
    )
    p.add_argument("--tls-ca", default=None)
    p.add_argument(
        "--ledger", default=None, help="absolute path; file name contains 'demo'"
    )
    p.add_argument(
        "--reset", action="store_true", help="drop and recreate both demo schemas"
    )
    p.add_argument("--dry-run", action="store_true", help="print planned counts only")
    return p


def main(
    argv: list[str] | None = None,
    out: Callable[[str], None] = print,
    env: Mapping[str, str] | None = None,
) -> int:
    """CLI: 0 ok, 2 refused, 1 failed (error class only)."""
    args = _parser().parse_args(argv)
    try:
        db = check_database(args.database, live_stem="openbb_portfolio")
        mirror = check_database(
            args.mirror_database, live_stem="openbb_snaptrade_cache"
        )
        if db == mirror:
            raise DemoSeedRefused("portfolio and mirror demo schemas must differ")
        host = check_host(args.host, args.allow_host)
        if args.dry_run:
            out(
                f"dry run: {db} + {mirror} on a {'loopback' if host in LOOPBACK_HOSTS else 'allowed'} host"
            )
            for name, n in PLAN.items():
                out(f"  {name}: {n}")
            return 0
        if not args.port or not 1 <= args.port <= 65535:
            raise DemoSeedRefused("--port is required")
        if not args.user:
            raise DemoSeedRefused("--user is required")
        ledger = check_ledger(args.ledger)
        password = read_password(args.password_file, env)
        try:
            tls_kwargs(args.tls, host, args.tls_ca)
        except DbTlsError as exc:
            raise DemoSeedRefused(f"--tls: {exc.code}") from None
    except DemoSeedRefused as exc:
        out(f"refused: {exc}")
        return 2
    target = Target(host, args.port, args.user, password, args.tls, args.tls_ca)
    seeder = Seeder(target, db, mirror, ledger, out=out)
    try:
        seeder.ensure_schemas(args.reset)
        seeder.migrate()
        state = seeder.state()
        if state == "partial":
            out("refused: a partial seed is present; re-run with --reset")
            return 2
        if state == "empty":
            seeder.seed()
            out("seeded")
        else:
            out("already seeded: nothing written")
        for name, n in seeder.counts().items():
            out(f"  {name}: {n}")
        return 0
    except Exception as exc:  # noqa: BLE001  # pylint: disable=broad-except
        out(f"error: {type(exc).__name__}: {_safe(exc)}")
        return 1


def _safe(exc: BaseException) -> str:
    """Return a short, value-free reason: a refusal code, else nothing."""
    code = getattr(exc, "code", None)
    return str(code) if isinstance(code, str) else ""


if __name__ == "__main__":
    sys.exit(main())
