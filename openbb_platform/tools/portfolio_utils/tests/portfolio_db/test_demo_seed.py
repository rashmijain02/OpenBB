"""Unit tests for the demo seed guards (#1686): every refusal, no connection."""

# ruff: noqa: D103, S104, S106

from __future__ import annotations

import pytest
from portfolio_utils.portfolio_db import demo_seed as ds


def _run(argv, env=None):
    lines: list[str] = []
    code = ds.main(argv, out=lines.append, env=env if env is not None else {})
    return code, "\n".join(lines)


@pytest.mark.parametrize(
    "name",
    [
        "openbb_portfolio",  # the live schema itself
        "openbb_portfolio_demo2",  # does not end in _demo
        "openbb_portfolio_x_demo",  # names the live schema without _demo
        "xopenbb_portfolio_demo_y",  # not ending in _demo
        "openbb_fmp_cache_demo",  # FMP cache, even with _demo
        "openbb_fmp_cache_test_demo",
        "demo",
        "Openbb_Portfolio_Demo",  # not a lowercase identifier
        "a;drop_demo",
        "",
    ],
)
def test_database_name_refusals(name):
    with pytest.raises(ds.DemoSeedRefused):
        ds.check_database(name, live_stem="openbb_portfolio")


def test_mirror_name_naming_live_mirror_is_refused():
    with pytest.raises(ds.DemoSeedRefused):
        ds.check_database("openbb_snaptrade_cache", live_stem="openbb_snaptrade_cache")
    with pytest.raises(ds.DemoSeedRefused):
        ds.check_database(
            "openbb_snaptrade_cache_x_demo", live_stem="openbb_snaptrade_cache"
        )


def test_allowed_demo_names():
    assert ds.check_database("openbb_portfolio_demo", live_stem="openbb_portfolio")
    assert ds.check_database("pdp_scratch_demo", live_stem="openbb_portfolio")


@pytest.mark.parametrize("host", ["10.0.0.4", "example.org", "0.0.0.0", ""])
def test_non_loopback_host_refused(host):
    with pytest.raises(ds.DemoSeedRefused):
        ds.check_host(host, None)


def test_allow_host_is_exact():
    assert ds.check_host("demo-db.internal", "demo-db.internal") == "demo-db.internal"
    with pytest.raises(ds.DemoSeedRefused):
        ds.check_host("other-db.internal", "demo-db.internal")
    assert ds.check_host("localhost", None) == "localhost"


def test_password_sources(tmp_path):
    with pytest.raises(ds.DemoSeedRefused):
        ds.read_password(None, {})
    with pytest.raises(ds.DemoSeedRefused):
        ds.read_password(str(tmp_path / "missing"), {})
    empty = tmp_path / "empty"
    empty.write_text("\r\n", encoding="utf-8")
    with pytest.raises(ds.DemoSeedRefused):
        ds.read_password(str(empty), {})
    pw = tmp_path / "pw"
    pw.write_bytes(b"synthetic-pass\r\n")  # trailing CR from Windows editors
    assert ds.read_password(str(pw), {}) == "synthetic-pass"
    assert ds.read_password(None, {ds.PASSWORD_ENV: "from-env"}) == "from-env"


def test_ledger_refusals(tmp_path):
    with pytest.raises(ds.DemoSeedRefused):
        ds.check_ledger(None)
    with pytest.raises(ds.DemoSeedRefused):
        ds.check_ledger("relative.demo.ledger")
    with pytest.raises(ds.DemoSeedRefused):
        ds.check_ledger(str(tmp_path / "erasure.ledger"))  # the real ledger name
    assert ds.check_ledger(str(tmp_path / "erasure.demo.ledger")).is_absolute()


def test_cli_refuses_live_database_before_connecting():
    code, text = _run(["--database", "openbb_portfolio", "--dry-run"])
    assert code == 2 and "refused" in text


def test_cli_refuses_same_schema_twice():
    code, _ = _run(["--database", "x_demo", "--mirror-database", "x_demo", "--dry-run"])
    assert code == 2


def test_cli_refuses_remote_host():
    code, text = _run(["--host", "10.0.0.4", "--dry-run"])
    assert code == 2 and "loopback" in text


def test_cli_requires_password_and_never_prints_it(tmp_path):
    ledger = str(tmp_path / "erasure.demo.ledger")
    code, text = _run(["--port", "34999", "--user", "root", "--ledger", ledger])
    assert code == 2 and ds.PASSWORD_ENV in text
    pw = tmp_path / "pw"
    pw.write_text("synthetic-secret-value", encoding="utf-8")
    # verify mode without a CA refuses before any connection; no secret printed
    code, text = _run(
        ["--port", "34999", "--user", "root", "--ledger", ledger, "--tls", "verify"]
        + ["--password-file", str(pw)]
    )
    assert code == 2 and "synthetic-secret-value" not in text


def test_cli_requires_port_user_and_ledger():
    assert _run(["--user", "root"])[0] == 2
    assert _run(["--port", "34999"])[0] == 2
    assert _run(["--port", "34999", "--user", "root"])[0] == 2  # no ledger


def test_dry_run_prints_counts_only_and_never_connects(monkeypatch):
    def boom(*_a, **_k):
        raise AssertionError("dry run must not connect")

    monkeypatch.setattr(ds.Target, "connect", boom)
    code, text = _run(["--dry-run"], env={ds.PASSWORD_ENV: "synthetic-secret"})
    assert code == 0
    assert "synthetic-secret" not in text
    for name, n in ds.PLAN.items():
        assert f"{name}: {n}" in text


def test_synthetic_data_uses_the_fixed_basket_and_round_values():
    from decimal import Decimal  # noqa: PLC0415

    symbols = {
        s
        for owner in ds.HOLDINGS.values()
        for acct in owner.values()
        for gens in acct.values()
        for gen in gens
        for s, _ in gen
    }
    symbols |= {
        a[2]
        for o in ds.ACTIVITIES.values()
        for rows in o.values()
        for a in rows
        if a[2]
    }
    assert symbols <= set(ds.BASKET)
    for _, price in ds.BASKET.values():
        assert Decimal(price) == Decimal(price).to_integral_value()
    for owner in ds.CASH.values():
        for _, amount in owner.values():
            assert Decimal(amount) % 100 == 0
    labels = [lbl for accts in ds.OWNER_ACCOUNTS.values() for _, lbl, _ in accts]
    assert all(lbl.startswith("Demo ") and "****" in lbl for lbl in labels)


def test_seeder_refuses_live_names_too(tmp_path):
    target = ds.Target("127.0.0.1", 34999, "root", "x", "disabled")
    with pytest.raises(ds.DemoSeedRefused):
        ds.Seeder(target, "openbb_portfolio", "m_demo", tmp_path / "e.demo.ledger")
    with pytest.raises(ds.DemoSeedRefused):
        ds.Seeder(target, "p_demo", "openbb_snaptrade_cache", tmp_path / "e.demo.l")


def test_reader_settings_accept_only_the_demo_names():
    from portfolio_utils.portfolio_db.read_api import settings as rs  # noqa: PLC0415
    from portfolio_utils.snaptrade_cache.read_api import (  # noqa: PLC0415
        settings as ms,
    )

    assert rs.allowed_database("openbb_portfolio_demo")
    assert not rs.allowed_database("openbb_portfolio_x_demo")
    assert not rs.allowed_database("openbb_fmp_cache_demo")
    assert ms.allowed_database("openbb_snaptrade_cache_demo")
    assert not ms.allowed_database("openbb_portfolio_demo")


def test_mirror_repository_refuses_a_non_demo_target():
    from portfolio_utils.snaptrade_cache import repository as mr  # noqa: PLC0415

    with pytest.raises(mr.MirrorTargetError):
        mr.MirrorRepository(
            lambda: None,
            ds._DemoKeys(),  # pylint: disable=protected-access
            mr.StoragePolicy(capacity_bytes=1),
            database="openbb_portfolio",
        )


@pytest.mark.parametrize(
    "name",
    ["openbb_snaptrade_cache_other_demo", "x_demo", "openbb_snaptrade_cache_demo_demo"],
)
def test_mirror_repository_refuses_other_demo_names(name):
    from portfolio_utils.snaptrade_cache import repository as mr  # noqa: PLC0415

    with pytest.raises(mr.MirrorTargetError):
        mr.MirrorRepository(
            lambda: None,
            ds._DemoKeys(),  # pylint: disable=protected-access
            mr.StoragePolicy(capacity_bytes=1),
            database=name,
        )


def test_mirror_repository_accepts_default_and_its_demo_copy():
    from portfolio_utils.snaptrade_cache import repository as mr  # noqa: PLC0415

    for name in (mr.TARGET_DATABASE, mr.TARGET_DATABASE + "_demo"):
        mr.MirrorRepository(
            lambda: None,
            ds._DemoKeys(),  # pylint: disable=protected-access
            mr.StoragePolicy(capacity_bytes=1),
            database=name,
        )


def test_seeder_repositories_are_constructed_with_demo_names(tmp_path, monkeypatch):
    from portfolio_utils.portfolio_db import (  # noqa: PLC0415
        connector_control_mysql as ccm,
        erasure_mysql as em,
    )

    target = ds.Target("127.0.0.1", 34999, "root", "x", "disabled")
    seeder = ds.Seeder(
        target, ds.DEFAULT_DATABASE, ds.DEFAULT_MIRROR_DATABASE, tmp_path / "e.demo.l"
    )
    repo = seeder.control().repo
    assert isinstance(repo, ccm.MySqlControlRepository)
    assert repo.database == ds.DEFAULT_DATABASE

    seen = {}

    class _Stop(Exception):
        pass

    class _Spy:
        def __init__(self, *args, **kwargs):
            seen.update(kwargs)
            raise _Stop

    class _Ctl:
        def disconnect(self, *args, **kwargs):
            return None

    monkeypatch.setattr(em, "MySqlErasureStore", _Spy)
    monkeypatch.setattr(seeder, "control", _Ctl)
    with pytest.raises(_Stop):
        seeder._erase(ds.Owner("o", "n"))  # pylint: disable=protected-access
    assert seen["database"] == ds.DEFAULT_DATABASE
    assert seen["mirror_database"] == ds.DEFAULT_MIRROR_DATABASE
    assert seen["allowed"] == ds.DEFAULT_DATABASE


def test_live_defaults_still_refuse_demo_names():
    from portfolio_utils.portfolio_db import (  # noqa: PLC0415
        connector_control_mysql as ccm,
        erasure_mysql as em,
    )
    from portfolio_utils.portfolio_db._migrate import TargetRefused  # noqa: PLC0415

    with pytest.raises(TargetRefused):
        ccm.MySqlControlRepository(database=ds.DEFAULT_DATABASE)
    with pytest.raises(TargetRefused):
        em.MySqlErasureStore(database=ds.DEFAULT_DATABASE)


def test_demo_migrations_cover_every_canonical_migration_in_order():
    """#1726: a migration missing from the seed leaves the publishers on 1146."""
    import importlib  # noqa: PLC0415
    import pkgutil  # noqa: PLC0415

    from portfolio_utils import portfolio_db  # noqa: PLC0415

    declared = set()
    for info in pkgutil.iter_modules(portfolio_db.__path__):
        if info.name.startswith("migrate_"):
            module = importlib.import_module(f"{portfolio_db.__name__}.{info.name}")
            if hasattr(module, "MIGRATION"):
                declared.add(module.MIGRATION.name)
    seeded = ds._portfolio_migrations()  # pylint: disable=protected-access
    assert {m.name for m in seeded} == declared
    applied: set[tuple[str, str]] = set()
    for migration in seeded:
        assert set(migration.requires) <= applied, migration.name
        applied.add((migration.name, migration.version))
