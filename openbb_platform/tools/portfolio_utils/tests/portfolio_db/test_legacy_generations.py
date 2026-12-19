"""#1625: csv_legacy positions generations, offline rules and CLI safety.

The SQL path runs on a throwaway MySQL in ``test_legacy_generations_live.py``;
here are the pure decision rules, the emitted grants and the CLI refusals.
Nothing connects to a database.
"""

# ruff: noqa: D103,S101
# pylint: disable=missing-function-docstring

from __future__ import annotations

import re
from datetime import datetime
from pathlib import Path

import pytest
from portfolio_utils.portfolio_db import legacy_import as li
from portfolio_utils.portfolio_db.publish import legacy_generations as lg

T1 = datetime(2026, 1, 5, 10)
T2 = datetime(2026, 2, 5, 10)


def snap(  # pylint: disable=too-many-arguments
    sid="s2",
    as_of=T2,
    observed=T2,
    completeness="legacy_unverified",
    adapter=f"legacy_import/{li.IMPORT_VERSION}",
):
    return (
        sid,
        as_of,
        observed,
        completeness,
        3,
        "legacy:Portfolio_Positions",
        adapter,
    )


def test_first_legacy_snapshot_publishes():
    assert lg.decide(0, [snap()], None, False) is None


def test_newer_legacy_snapshot_supersedes_the_effective_legacy_one():
    assert lg.decide(0, [snap()], ("s1", T1, T1), False) is None


@pytest.mark.parametrize(
    ("args", "outcome"),
    [
        ((1, [snap()], None, False), lg.NON_LEGACY_CHAIN),
        ((0, [snap(), snap("s3")], None, False), lg.AMBIGUOUS),
        ((0, [snap(completeness="complete")], None, False), lg.NOT_UNVERIFIED),
        ((0, [snap()], ("s2", T2, T2), False), lg.ALREADY_CURRENT),
        ((0, [snap()], ("s1", T1, T1), True), lg.ALREADY_PUBLISHED),
        ((0, [snap(as_of=T1, observed=T1)], ("s1", T2, T2), False), lg.OLDER),
        ((0, [snap(as_of=T2, observed=T1)], ("s1", T2, T1), False), lg.OLDER),
    ],
    ids=["non-legacy", "tie", "complete", "current", "replay", "older", "same"],
)
def test_refusals(args, outcome):
    assert lg.decide(*args) == outcome


@pytest.mark.parametrize("completeness", ["partial", "complete", "complete_empty"])
def test_only_legacy_unverified_is_publishable(completeness):
    """Review finding 2: a planted csv_legacy/partial row is never published."""
    assert lg.decide(0, [snap(completeness=completeness)], None, False) == (
        lg.NOT_UNVERIFIED
    )
    assert lg.UNVERIFIED == ("legacy_unverified",)


@pytest.mark.parametrize(
    "adapter",
    [
        None,
        "",
        "demo-adapter/1",
        "legacy_import/",
        "legacy_import/1x",
        "xlegacy_import/1",
    ],
)
def test_only_the_importer_marker_is_publishable(adapter):
    assert lg.decide(0, [snap(adapter=adapter)], None, False) == lg.NOT_UNVERIFIED


def test_importer_marker_matches_what_the_importer_writes():
    assert lg.is_importer_marker(f"legacy_import/{li.IMPORT_VERSION}")


def test_receipt_hash_is_per_snapshot_and_fits_the_column():
    a, b = lg.receipt_sha256("s1"), lg.receipt_sha256("s2")
    assert a != b and re.fullmatch(r"[0-9a-f]{64}", a)
    assert len(lg.PUBLISHER_VERSION) <= 32  # source_lineage.normalizer_version


def test_grants_are_minimal():
    text = lg.grants_sql()
    upper = text.upper()
    for banned in ("DELETE", "*.*", "GRANT OPTION", "ALL PRIVILEGES", "DROP"):
        assert banned not in upper
    # no fact rows, no decisions, no legacy schema
    for table in ("position_snapshots", "reconciliation_decisions", "balances"):
        assert table not in text
    assert "openbb_fmp_cache" not in text
    updates = re.findall(r"GRANT UPDATE \(([^)]*)\) ON \S+\.(\w+)", text)
    assert sorted(updates) == [
        ("effective_marker, superseded_at", "canonical_generations"),
        ("in_force_to", "canonical_generation_intervals"),
    ]
    # the header read carries no amounts and no content hash
    header = re.search(r"GRANT SELECT \(([^)]*)\) ON \S+\.account_snapshots", text)
    assert header is not None and "candidate_sha256" not in header.group(1)


def test_cli_refuses_the_live_and_mirror_databases():
    for db in ("openbb_fmp_cache_test", "openbb_snaptrade_cache"):
        lines: list[str] = []
        assert lg.main(["--database", db, "--owner-label", "x"], out=lines.append) == 2
        assert lines and lines[0].startswith("refused")


def test_cli_emits_grants_without_connecting():
    def no_connect(*_a, **_k):
        raise AssertionError("must not connect")

    lines: list[str] = []
    assert lg.main(["--emit-grants"], connect=no_connect, out=lines.append) == 0
    assert "pdp_legacy_publisher" in lines[0]


def test_cli_apply_needs_typed_confirmation():
    def no_connect(*_a, **_k):
        raise AssertionError("must not connect")

    lines: list[str] = []
    code = lg.main(
        ["--owner-label", "x", "--apply"],
        connect=no_connect,
        out=lines.append,
        confirm=lambda _p: "wrong",
    )
    assert code == 2 and lines == ["aborted: database name did not match"]


def test_cli_without_settings_aborts_and_never_uses_db_env(monkeypatch):
    for name in ("USER", "PASSWORD"):
        monkeypatch.delenv(f"{lg.ENV_PREFIX}{name}", raising=False)
    lines: list[str] = []
    assert lg.main(["--owner-label", "x"], out=lines.append) == 2
    assert lines[0].startswith("aborted: missing settings: PDP_LEGACY_PUBLISHER_DB_")


def test_importer_publish_flag_needs_apply():
    with pytest.raises(SystemExit) as info:
        li.main(
            ["--legacy-schema", "legacy", "--owner-label", "x"]
            + ["--publish-generations"],
            legacy_connect=lambda _db: pytest.fail("must not connect"),
        )
    assert info.value.code == 2


class _Conn:  # stands in for both connections; the import itself is stubbed
    def cursor(self):
        return self

    def execute(self, *_a):
        return None

    def fetchone(self):
        return ("openbb_portfolio",)

    def close(self):
        return None


def _cli(monkeypatch, report, flag=True, raises=None):
    calls: list[tuple] = []
    monkeypatch.setattr(li, "run_import", lambda *_a, **_k: report)

    def fake_run(owner_label, **kw):
        calls.append((owner_label, kw["apply"], kw["database"]))
        if raises is not None:
            raise raises
        rep = lg.LegacyPublishReport(apply=True)
        rep.outcomes[lg.PUBLISHED] += 1
        return rep

    monkeypatch.setattr(lg, "run_for_owner", fake_run)
    lines: list[str] = []
    argv = ["--legacy-schema", "legacy", "--owner-label", "o", "--apply", "--yes"]
    code = li.main(
        argv + (["--publish-generations"] if flag else []),
        legacy_connect=lambda _db: _Conn(),
        target_connect=lambda _db: _Conn(),
        out=lines.append,
        account_key=b"k" * 32,
    )
    return code, calls, lines


def test_importer_publish_flag_runs_the_step_after_a_committed_import(monkeypatch):
    code, calls, lines = _cli(monkeypatch, li.Report(apply=True))
    assert code == 0
    assert calls == [("o", True, "openbb_portfolio")]
    assert "  published: 1" in lines


def test_importer_without_flag_or_with_source_change_never_publishes(monkeypatch):
    assert not _cli(monkeypatch, li.Report(apply=True), flag=False)[1]
    changed = li.Report(apply=True)
    changed.source_changed = True
    code, calls, _lines = _cli(monkeypatch, changed)
    assert code == 3 and not calls


def test_importer_reports_a_publish_refusal_cleanly_after_the_import(monkeypatch):
    """Review finding 5: a refusal is a code and a count, never a traceback."""
    code, calls, lines = _cli(
        monkeypatch,
        li.Report(apply=True),
        raises=lg.PublishRefused("non_strict_session"),
    )
    assert code == 2 and calls
    assert lines[-1] == "legacy generations: refused: non_strict_session (published: 0)"


PRIVILEGES = (
    Path(__file__).resolve().parents[5]
    / "specs"
    / "gh-1540-m1-offline-contract"
    / "privileges.md"
)


def test_privileges_doc_lists_the_exact_emitted_grants():
    """Review finding 3: the role row carries every grant the step emits."""
    doc = PRIVILEGES.read_text(encoding="utf-8")
    row = next(
        line for line in doc.splitlines() if line.startswith("| `pdp_legacy_publisher`")
    )
    grants = [
        line.split(f" TO '{lg.ROLE}'")[0]
        for line in lg.grants_sql().splitlines()
        if line.startswith("GRANT ")
    ]
    assert len(grants) == 9
    for grant in grants:
        assert f"`{grant}`" in row, grant
    assert "same publication power as `pdp_publisher`" in row
