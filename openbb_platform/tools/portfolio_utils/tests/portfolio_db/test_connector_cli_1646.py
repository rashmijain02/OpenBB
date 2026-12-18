"""Operator connector CLI (#1646, runbook G-3): offline tests, synthetic data only.

The CLI must drive the same :class:`ConnectorControl` methods as the wizard
routes (state checks, epoch bump, lifecycle event), write nothing in a dry run,
bind to the configured owner, stamp ``channel = 'operator_cli'`` and print only
fixed status fields.
"""

# ruff: noqa: D101, D102, D103, D105, S101, S106

from __future__ import annotations

import ast
import hashlib
import json
import unicodedata
from datetime import datetime, timezone
from pathlib import Path

import pytest
from portfolio_utils.portfolio_db import (
    connector_cli as cli,
    connector_control as cc,
    migrate_lifecycle_channel as mlc,
)
from portfolio_utils.portfolio_db.connector_control_mysql import (
    LIFECYCLE_CHANNEL_SQL,
    MySqlControlRepository,
)

from .test_connector_control_mysql import FakeConn, repo_with

OWNER = "00000000-0000-4000-8000-00000000000a"
OTHER = "00000000-0000-4000-8000-00000000000b"
BIND = "bind-canary-1"
SECRET_REF = "secret-ref-canary"  # noqa: S105  # nosec B105 (a name)
T0 = datetime(2026, 12, 17, 12, 0, tzinfo=timezone.utc)
ENV = {cli.OWNER_ID_ENV: OWNER}
PKG = Path(cli.__file__).resolve().parents[1]


def world(state: str = "ready"):
    repo = cc.InMemoryControlRepository()
    repo.add_binding(cc.Binding(BIND, OWNER, "snaptrade", state), SECRET_REF)
    repo.record_consent(
        cc.ConsentRecord("c-1", OWNER, "snaptrade", "v1", ("positions",), T0)
    )
    repo.epochs.append((OWNER, 3, "consent", T0))
    return repo


def run(repo, *argv: str, env=None) -> tuple[int, dict]:
    lines: list[str] = []
    code = cli.main(
        list(argv), repo=repo, environ=ENV if env is None else env, out=lines.append
    )
    assert len(lines) == 1
    return code, json.loads(lines[0])


def snapshot(repo: cc.InMemoryControlRepository):
    return (
        dict(repo.bindings),
        list(repo.consents),
        list(repo.epochs),
        list(repo.lifecycle),
        dict(repo.secret_refs),
    )


@pytest.fixture
def reason(tmp_path) -> str:
    f = tmp_path / "reason.txt"
    f.write_text("synthetic drill reason\n", encoding="utf-8")
    return str(f)


class Exploding:
    """A repository that fails the test if the CLI touches it."""

    def __getattr__(self, name: str):
        raise AssertionError(f"repository touched: {name}")


# -- dry run -------------------------------------------------------------------


@pytest.mark.parametrize(
    ("action", "state", "extra", "planned"),
    [
        ("pause", "ready", [], "paused"),
        ("resume", "paused", [], "ready"),
        ("disconnect", "ready", ["--confirm", "disconnect"], "disconnected"),
    ],
)
def test_dry_run_writes_nothing_and_shows_the_plan(action, state, extra, planned):
    repo = world(state)
    before = snapshot(repo)
    code, body = run(repo, action, "--owner", OWNER, *extra)
    assert code == 0
    assert snapshot(repo) == before  # nothing written
    assert body["dry_run"] is True
    assert body["from_state"] == state
    assert body["to_state"] == planned
    assert body["from_policy_epoch"] == 3
    assert body["policy_epoch"] == 4  # the epoch it would commit


def test_dry_run_runs_the_same_state_checks():
    repo = world("paused")
    code, body = run(repo, "pause", "--owner", OWNER)
    assert code == 2
    assert body == {"refused": "connector is paused", "kind": "conflict"}
    code, body = run(world("ready"), "resume", "--owner", OWNER)
    assert (code, body["refused"]) == (2, "connector is not paused")


# -- apply ---------------------------------------------------------------------


def test_pause_apply_bumps_epoch_blocks_enqueue_and_records_operator_channel():
    repo = world()
    code, body = run(repo, "pause", "--owner", OWNER, "--apply")
    assert code == 0
    assert body["to_state"] == "paused" and body["policy_epoch"] == 4
    assert body["status"]["blocked_reason"] == "paused"
    assert repo.binding(OWNER, "snaptrade").state == "paused"
    assert repo.current_epoch(OWNER) == 4
    (event,) = repo.lifecycle
    assert (event.event, event.actor, event.channel) == (
        "pause",
        "owner",
        "operator_cli",
    )
    assert event.reason_sha256 is None
    control = cc.ConnectorControl(repo, cc.InMemoryJobQueue())
    with pytest.raises(cc.SyncBlocked):
        control.request_sync(OWNER, "snaptrade", ["positions"])
    # resume through the CLI returns it to ready under a new epoch
    code, body = run(repo, "resume", "--owner", OWNER, "--apply")
    assert (code, body["to_state"], body["policy_epoch"]) == (0, "ready", 5)
    assert [e.event for e in repo.lifecycle] == ["pause", "resume"]
    assert control.request_sync(OWNER, "snaptrade", ["positions"]).policy_epoch == 5


def test_disconnect_needs_the_confirmation_word(reason):
    for extra in ([], ["--confirm", "yes"], ["--confirm", "DISCONNECT"]):
        repo = world()
        before = snapshot(repo)
        code, body = run(
            repo,
            "disconnect",
            "--owner",
            OWNER,
            "--reason-file",
            reason,
            "--apply",
            *extra,
        )
        assert code == 2, extra
        assert body["refused"] == "disconnect needs its explicit confirmation"
        assert snapshot(repo) == before


def test_disconnect_apply_requires_a_reason_file():
    code, body = run(
        Exploding(),
        "disconnect",
        "--owner",
        OWNER,
        "--confirm",
        "disconnect",
        "--apply",
    )
    assert (code, body) == (2, {"refused": "reason_required"})
    # a dry run, pause and resume keep it optional
    repo = world()
    code, _ = run(repo, "disconnect", "--owner", OWNER, "--confirm", "disconnect")
    assert code == 0
    code, _ = run(repo, "pause", "--owner", OWNER, "--apply")
    assert code == 0
    code, _ = run(repo, "resume", "--owner", OWNER, "--apply")
    assert code == 0


def test_disconnect_apply_locks_secret_ref_and_revokes_consent(reason):
    repo = world()
    code, body = run(
        repo,
        "disconnect",
        "--owner",
        OWNER,
        "--confirm",
        "disconnect",
        "--reason-file",
        reason,
        "--apply",
    )
    assert code == 0
    assert body["to_state"] == "disconnected"
    assert body["upstream_revoked"] is False and body["vendor_data_erased"] is False
    assert repo.secret_ref(BIND) == f"{cc.LOCKED_SECRET_PREFIX}{SECRET_REF}"
    assert repo.active_consent(OWNER, "snaptrade") is None
    (event,) = repo.lifecycle
    assert (event.event, event.outcome_class, event.channel) == (
        "disconnect",
        "local_disconnect",
        "operator_cli",
    )
    # resume never undoes a disconnect
    code, body = run(repo, "resume", "--owner", OWNER, "--apply")
    assert code == 2


# -- owner binding -------------------------------------------------------------


@pytest.mark.parametrize(
    ("owner", "env", "code"),
    [
        (OTHER, ENV, "owner_mismatch"),
        (OWNER, {}, "owner_unconfigured"),
        (OWNER, {cli.OWNER_ID_ENV: "  "}, "owner_unconfigured"),
        (OWNER.upper(), ENV, "owner_invalid"),
        ("not-a-uuid", ENV, "owner_invalid"),
    ],
)
@pytest.mark.parametrize("action", ["status", "pause", "resume", "disconnect"])
def test_wrong_or_unconfigured_owner_is_refused_before_any_read(
    owner, env, code, action
):
    result, body = run(Exploding(), action, "--owner", owner, "--apply", env=env)
    assert (result, body) == (2, {"refused": code})


def test_binding_of_another_owner_is_refused():
    repo = cc.InMemoryControlRepository()
    repo.add_binding(cc.Binding(BIND, OTHER, "snaptrade", "ready"), SECRET_REF)
    before = snapshot(repo)
    code, body = run(repo, "pause", "--owner", OWNER, "--apply")
    assert (code, body["refused"]) == (2, "connector is not configured")
    assert snapshot(repo) == before


def test_owner_env_matches_the_wizard(monkeypatch):
    owner_auth = pytest.importorskip("portfolio_utils.import_wizard.owner_auth")
    assert cli.OWNER_ID_ENV == owner_auth.OWNER_ID_ENV
    monkeypatch.setenv(owner_auth.OWNER_ID_ENV, f"  {OWNER}xyz  ")
    import os  # pylint: disable=import-outside-toplevel

    assert cli.configured_owner_id(os.environ) == owner_auth.configured_owner_id()


# -- reason --------------------------------------------------------------------


def test_reason_is_hashed_never_printed(tmp_path):
    reason = "operator drill: pause for rollback step 1 (synthetic)"
    f = tmp_path / "reason.txt"
    f.write_text(f"\n{reason}\n", encoding="utf-8")
    repo = world()
    lines: list[str] = []
    code = cli.main(
        ["pause", "--owner", OWNER, "--reason-file", str(f), "--apply"],
        repo=repo,
        environ=ENV,
        out=lines.append,
    )
    assert code == 0
    assert "drill" not in lines[0] and str(tmp_path) not in lines[0]
    assert json.loads(lines[0])["reason_recorded"] is True
    (event,) = repo.lifecycle
    assert event.reason_sha256 == hashlib.sha256(reason.encode()).hexdigest()


def test_reason_hash_normalises_line_endings_and_unicode(tmp_path):
    # one line (#1740: a reason is a single line on every channel)
    lf = "Pause for drill, step 1: Z\u00fcrich (synthetic)"  # precomposed u-umlaut
    crlf_nfd = unicodedata.normalize("NFD", lf).replace("\n", "\r\n")
    assert crlf_nfd != lf
    a, b = tmp_path / "a.txt", tmp_path / "b.txt"
    a.write_bytes(f"{lf}\n".encode())
    b.write_bytes(f"\r\n{crlf_nfd}\r\n".encode())
    expected = hashlib.sha256(lf.encode("utf-8")).hexdigest()
    assert cli.reason_digest(str(a)) == cli.reason_digest(str(b)) == expected


@pytest.mark.parametrize(
    "content", [b"", b"   \n", b"x" * (cli.REASON_MAX + 1), b"\xff\xfe"]
)
def test_bad_reason_is_refused_and_nothing_written(tmp_path, content):
    f = tmp_path / "reason.txt"
    f.write_bytes(content)
    code, body = run(
        Exploding(), "pause", "--owner", OWNER, "--reason-file", str(f), "--apply"
    )
    assert (code, body) == (2, {"refused": "reason_invalid"})


def test_missing_reason_file_is_refused(tmp_path):
    code, body = run(
        Exploding(), "pause", "--owner", OWNER, "--reason-file", str(tmp_path / "x")
    )
    assert (code, body) == (2, {"refused": "reason_unreadable"})


# -- output allowlist ----------------------------------------------------------


def test_status_prints_only_the_fixed_fields():
    repo = world()
    lines: list[str] = []
    assert (
        cli.main(["status", "--owner", OWNER], repo=repo, environ=ENV, out=lines.append)
        == 0
    )
    body = json.loads(lines[0])
    assert set(body) == set(cc.STATUS_FIELDS)
    assert body["connection_state"] == "ready" and body["policy_epoch"] == 3
    for canary in (OWNER, BIND, SECRET_REF):
        assert canary not in lines[0]


def test_action_output_has_no_ids_or_secret_refs(reason):
    for argv in (
        ["pause", "--owner", OWNER],
        ["pause", "--owner", OWNER, "--apply"],
        [
            "disconnect",
            "--owner",
            OWNER,
            "--confirm",
            "disconnect",
            "--reason-file",
            reason,
            "--apply",
        ],
    ):
        repo = world()
        lines: list[str] = []
        assert cli.main(argv, repo=repo, environ=ENV, out=lines.append) == 0
        for canary in (OWNER, BIND, SECRET_REF):
            assert canary not in lines[0], argv
        status = json.loads(lines[0]).get("status")
        assert status is None or set(status) == set(cc.STATUS_FIELDS)


@pytest.mark.parametrize(
    "argv",
    [
        ["status", "--owner", OWNER, "--apply"],
        ["status", "--owner", OWNER, "--confirm", "disconnect"],
        ["pause", "--owner", OWNER, "--confirm", "disconnect"],
    ],
)
def test_flags_that_do_not_apply_are_refused(argv):
    code, body = run(Exploding(), *argv)
    assert code == 2 and "refused" in body


def test_reconnect_is_not_offered():
    with pytest.raises(SystemExit):
        cli.main(["reconnect", "--owner", OWNER], repo=Exploding(), environ=ENV)


# -- database failure ----------------------------------------------------------


class Err1054(Exception):
    pass


def test_missing_migration_fails_closed_with_a_hint():
    """1054 on the lifecycle INSERT: the transaction rolls back, exit 1."""
    conn = FakeConn(
        rows=[
            (3,),  # gate_snapshot: epoch
            (BIND, OWNER, "snaptrade", "ready"),  # binding
            None,  # consent
            (BIND, OWNER, "snaptrade", "ready"),  # status: binding
            (BIND, OWNER, "snaptrade", "ready"),  # _owned_binding
            (3,),  # commit_change: epoch FOR UPDATE
        ],
        fail_on="INSERT INTO connector_lifecycle_events",
    )
    repo = repo_with(conn)
    lines: list[str] = []
    code = cli.main(
        ["pause", "--owner", OWNER, "--apply"], repo=repo, environ=ENV, out=lines.append
    )
    assert code == 1
    # one FakeConn serves every read (the gate read committed it); the change
    # itself rolled back before its epoch row
    assert conn.rolled_back
    assert not any(sql.startswith("INSERT INTO policy_epochs") for sql, _ in conn.log)
    assert OWNER not in lines[0]

    exc = Err1054(1054, "Unknown column 'channel' in 'field list' canary")
    body = cli._db_error(exc)  # pylint: disable=protected-access
    assert body == {
        "error": "Err1054",
        "errno": 1054,
        "hint": "apply migrate_lifecycle_channel",
    }


class Unmigrated(cc.InMemoryControlRepository):
    """In-memory control state on a schema without the ``channel`` column."""

    def lifecycle_channel_present(self) -> bool:
        return False


@pytest.mark.parametrize(
    ("action", "state", "extra"),
    [
        ("pause", "ready", []),
        ("resume", "paused", []),
        ("disconnect", "ready", ["--confirm", "disconnect"]),
    ],
)
def test_dry_run_surfaces_a_missing_migration(action, state, extra):
    repo = Unmigrated()
    repo.add_binding(cc.Binding(BIND, OWNER, "snaptrade", state), SECRET_REF)
    repo.epochs.append((OWNER, 3, "consent", T0))
    before = snapshot(repo)
    code, body = run(repo, action, "--owner", OWNER, *extra)
    assert code == 2
    assert body["migration_missing"] == "apply migrate_lifecycle_channel"
    assert body["dry_run"] is True
    assert snapshot(repo) == before
    # status needs no channel column
    assert run(repo, "status", "--owner", OWNER)[0] == 0


def test_mysql_probe_reads_information_schema_columns():
    for row, present in (((1,), True), (None, False)):
        conn = FakeConn(rows=[row])
        assert repo_with(conn).lifecycle_channel_present() is present
        ((sql, params),) = [e for e in conn.log if "information_schema" in e[0]]
        assert "information_schema.COLUMNS" in sql and "'channel'" in sql
        assert params == ()


# -- channel plumbing ----------------------------------------------------------


def test_wizard_control_leaves_channel_null():
    repo = world()
    control = cc.ConnectorControl(repo, cc.InMemoryJobQueue())
    control.pause(OWNER, "snaptrade")
    (event,) = repo.lifecycle
    assert event.channel is None and event.reason_sha256 is None


@pytest.mark.parametrize(
    ("kw", "bad"),
    [
        ({"channel": "mcp"}, "invalid channel"),
        ({"reason_sha256": "AB"}, "invalid reason digest"),
    ],
)
def test_control_rejects_unknown_channel_or_digest(kw, bad):
    with pytest.raises(cc.ControlError, match=bad):
        cc.ConnectorControl(world(), cc.InMemoryJobQueue(), **kw)


def _commit(event: cc.LifecycleEvent) -> list[tuple[str, tuple]]:
    conn = FakeConn(rows=[(4,)])
    repo_with(conn).commit_change(
        cc.PolicyChange(
            owner_id=OWNER,
            provider="snaptrade",
            reason_class="paused",
            at=T0,
            binding_id=BIND,
            binding_state="paused",
            lifecycle=event,
        )
    )
    return [e for e in conn.log if "connector_lifecycle_events" in e[0]]


def test_mysql_route_events_use_the_legacy_insert():
    ((sql, params),) = _commit(
        cc.LifecycleEvent(OWNER, BIND, "pause", "owner", T0, "ok")
    )
    assert "channel" not in sql and len(params) == 6


def test_mysql_cli_events_write_channel_and_digest():
    digest = "a" * 64
    event = cc.LifecycleEvent(
        OWNER, BIND, "pause", "owner", T0, "ok", "operator_cli", digest
    )
    ((sql, params),) = _commit(event)
    assert sql == LIFECYCLE_CHANNEL_SQL
    assert params[-2:] == ("operator_cli", digest)


# -- migration -----------------------------------------------------------------


def test_migration_is_guarded_additive_and_after_core():
    assert mlc.MIGRATION.requires == ((mlc.CORE_NAME, mlc.CORE_VERSION),)
    table, check = mlc.MIGRATION.tables
    assert table.ddl.startswith("ALTER TABLE connector_lifecycle_events ADD COLUMN")
    for ddl in (table.ddl, check.ddl):
        assert "DROP" not in ddl.upper() and "MODIFY" not in ddl.upper()
    assert "ENUM('owner_session','operator_cli') NULL" in table.ddl
    # columns are INSTANT and carry no constraint; the CHECK is its own COPY step
    assert table.ddl.endswith("ALGORITHM=INSTANT") and "CHECK" not in table.ddl
    assert table.guard is not None and table.guard[1] == (
        "connector_lifecycle_events",
        "channel",
    )
    assert check.ddl.startswith(
        "ALTER TABLE connector_lifecycle_events ADD CONSTRAINT "
        "chk_lifecycle_reason_sha256 CHECK"
    )
    assert check.ddl.endswith("ALGORITHM=COPY") and "ADD COLUMN" not in check.ddl
    assert check.guard is not None
    assert "TABLE_CONSTRAINTS" in check.guard[0] and "'CHECK'" in check.guard[0]
    assert check.guard[1] == (
        "connector_lifecycle_events",
        "chk_lifecycle_reason_sha256",
    )
    lines: list[str] = []
    assert mlc.run([], out=lines.append) == 0  # dry run never connects
    assert any("dry run" in ln for ln in lines)
    grants: list[str] = []
    assert mlc.run(["--emit-grants"], out=grants.append) == 0
    assert "GRANT" not in "".join(grants)


def test_channel_values_match_the_column():
    assert set(cc.CHANNELS) == {"owner_session", "operator_cli"}
    for value in cc.CHANNELS:
        assert f"'{value}'" in mlc.ALTER.ddl


# -- no HTTP / MCP surface ----------------------------------------------------


MCP_SERVER = PKG.parents[2] / "extensions" / "mcp_server"


def _imports(path: Path, root: Path) -> set[str]:
    """Return imported names, relative imports resolved against ``path``'s package.

    ``from a.b import c`` yields ``a.b`` and ``a.b.c`` (``c`` may be a module),
    so ``from portfolio_utils.portfolio_db import connector_cli`` and
    ``from . import connector_cli`` are both caught.
    """
    # the containing package (for ``__init__.py`` that is the package itself)
    package = list(path.relative_to(root).parts[:-1])
    tree = ast.parse(path.read_text(encoding="utf-8"))
    names: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            names.update(a.name for a in node.names)
        elif isinstance(node, ast.ImportFrom):
            if node.level:
                base = package[: len(package) - (node.level - 1)]
                module = ".".join([*base, *([node.module] if node.module else [])])
            else:
                module = node.module or ""
            names.add(module)
            names.update(f"{module}.{alias.name}" for alias in node.names)
    return names


def _scanned() -> list[tuple[Path, Path]]:
    assert MCP_SERVER.is_dir(), MCP_SERVER
    files = [(p, PKG.parent) for p in PKG.rglob("*.py")]
    files += [(p, MCP_SERVER) for p in MCP_SERVER.rglob("*.py")]
    return files


def test_import_scan_resolves_relative_and_from_imports(tmp_path):
    mod = tmp_path / "portfolio_utils" / "import_wizard" / "routes.py"
    mod.parent.mkdir(parents=True)
    for src in (
        "from portfolio_utils.portfolio_db import connector_cli\n",
        "from ..portfolio_db import connector_cli as c\n",
        "from ..portfolio_db.connector_cli import main\n",
        "import portfolio_utils.portfolio_db.connector_cli\n",
    ):
        mod.write_text(src, encoding="utf-8")
        assert "portfolio_utils.portfolio_db.connector_cli" in _imports(mod, tmp_path)
    sibling = tmp_path / "portfolio_utils" / "portfolio_db" / "x.py"
    sibling.parent.mkdir(parents=True)
    sibling.write_text("from . import connector_cli\n", encoding="utf-8")
    assert "portfolio_utils.portfolio_db.connector_cli" in _imports(sibling, tmp_path)


def test_cli_has_no_web_surface_and_no_route_imports_it():
    names = _imports(Path(cli.__file__), PKG.parent)
    assert not any(
        n.split(".")[0] in {"fastapi", "starlette", "httpx", "requests"}
        or "import_wizard" in n
        or "mcp" in n
        for n in names
    ), names
    me = Path(cli.__file__).resolve()
    for path, root in _scanned():
        if path.resolve() == me:
            continue
        # no module (routes, app, MCP server) imports the CLI
        assert not any(
            "connector_cli" in n.split(".") for n in _imports(path, root)
        ), path


def test_default_repository_is_the_mysql_control_repo(monkeypatch):
    made: list[object] = []

    class Spy(MySqlControlRepository):
        def __init__(self) -> None:  # pylint: disable=super-init-not-called
            made.append(self)

    monkeypatch.setattr(
        "portfolio_utils.portfolio_db.connector_control_mysql.MySqlControlRepository",
        Spy,
    )
    assert isinstance(cli._default_repo(), Spy)  # pylint: disable=protected-access
    assert made
