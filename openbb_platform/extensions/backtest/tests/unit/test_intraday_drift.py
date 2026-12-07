"""Unit tests for the intraday_drift strategy calculations.

Fixtures use **realistic 09:30-aligned intraday grids** because that is what
Yahoo Finance actually returns for US equities.  A 60-minute grid is
``09:30, 10:30, 11:30, 12:30, …`` -- it contains **no 12:00 bar** -- so
selecting the entry bar by hour alone would pick 12:30 ET (09:30 Pacific)
instead of the intended 12:00 ET (09:00 Pacific).  Several tests below
reverse-lock that regression.
"""

from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

import pandas as pd
import pytest
from openbb_backtest.strategies.intraday_drift import (
    BAR_MINUTES,
    ENTRY_HOUR,
    ENTRY_MINUTE,
    EXIT_HOUR,
    EXIT_MINUTE,
    DriftSummary,
    build_observations,
    exit_interval_end,
    filter_incomplete_exit_sessions,
    summarize_observations,
)

NY = ZoneInfo("America/New_York")
PT = ZoneInfo("America/Los_Angeles")

# Realistic Yahoo grids: anchored on the 09:30 regular-session open.
GRID_30M = [
    (9, 30),
    (10, 0),
    (10, 30),
    (11, 0),
    (11, 30),
    (12, 0),
    (12, 30),
    (13, 0),
    (13, 30),
    (14, 0),
    (14, 30),
    (15, 0),
    (15, 30),
]
GRID_60M = [(9, 30), (10, 30), (11, 30), (12, 30), (13, 30), (14, 30), (15, 30)]

# A far-past as-of instant is safe for every historical fixture below.
AS_OF = datetime(2026, 12, 31, 23, 59, tzinfo=NY)


def session_bars(
    session: date,
    symbol: str,
    overrides: dict | None = None,
    grid=GRID_30M,
    tz=NY,
    base: float = 100.0,
) -> list[dict]:
    """Return one session of realistic bars on *grid* for *symbol*.

    ``overrides`` maps ``(hour, minute)`` to ``(open, close)`` so a test can
    make a specific bar identifiable.
    """
    overrides = overrides or {}
    rows = []
    for i, (hour, minute) in enumerate(grid):
        open_, close = overrides.get((hour, minute), (base + i, base + i + 0.5))
        rows.append(
            {
                "timestamp": datetime(
                    session.year, session.month, session.day, hour, minute, tzinfo=tz
                ),
                "symbol": symbol,
                "open": open_,
                "close": close,
            }
        )
    return rows


# ---------------------------------------------------------------------------
# build_observations -- bar selection
# ---------------------------------------------------------------------------


def test_build_observations_uses_1200_open_and_1530_close():
    """Entry is the 12:00 ET open; exit is the 15:30 ET bar close."""
    rows = session_bars(
        date(2026, 2, 10),
        "AAA",
        overrides={(12, 0): (100.0, 101.0), (15, 30): (104.0, 105.0)},
    )
    rows += session_bars(
        date(2026, 7, 10),
        "BBB",
        overrides={(12, 0): (200.0, 198.0), (15, 30): (197.0, 196.0)},
        base=200.0,
    )
    # CCC has an entry bar but no exit bar for that session
    rows += [
        r
        for r in session_bars(
            date(2026, 7, 10), "CCC", overrides={(12, 0): (50.0, 51.0)}, base=50.0
        )
        if (r["timestamp"].hour, r["timestamp"].minute) != (15, 30)
    ]

    observations = build_observations(pd.DataFrame(rows), now=AS_OF)

    assert observations[["symbol", "entry_price", "exit_price", "win"]].to_dict(
        "records"
    ) == [
        {"symbol": "AAA", "entry_price": 100.0, "exit_price": 105.0, "win": True},
        {"symbol": "BBB", "entry_price": 200.0, "exit_price": 196.0, "win": False},
    ]


def test_build_observations_does_not_use_1230_bar_as_entry():
    """REVERSE-LOCK: 12:30 ET (09:30 PT) must never be chosen as the entry bar.

    Yahoo's 60-minute grid has a 12:30 bar and no 12:00 bar, so an
    ``hour == 12`` selector silently traded 30 minutes late.  The 12:30 open
    here is deliberately unmistakable (999.0).
    """
    rows = session_bars(
        date(2026, 2, 10),
        "AAA",
        overrides={
            (12, 0): (100.0, 101.0),
            (12, 30): (999.0, 999.5),
            (15, 30): (104.0, 105.0),
        },
    )

    obs = build_observations(pd.DataFrame(rows), now=AS_OF)

    assert len(obs) == 1
    assert obs.iloc[0]["entry_price"] == pytest.approx(100.0)
    assert obs.iloc[0]["entry_price"] != pytest.approx(999.0)


def test_build_observations_hourly_grid_yields_no_observations():
    """REVERSE-LOCK: a 09:30-aligned 60-minute grid has no 12:00 bar at all.

    With exact hour+minute matching this session is correctly dropped.  Under
    the old hour-only selector it would have produced an observation entered
    at 12:30 ET, which is the bug this test guards.
    """
    rows = session_bars(
        date(2026, 2, 10),
        "AAA",
        overrides={(12, 30): (999.0, 999.5), (15, 30): (104.0, 105.0)},
        grid=GRID_60M,
    )

    obs = build_observations(pd.DataFrame(rows), now=AS_OF)

    assert len(obs) == 0


def test_build_observations_entry_minute_is_zero_by_default():
    """Defaults must be exactly 12:00 -> 15:30 with 30-minute bars."""
    assert (ENTRY_HOUR, ENTRY_MINUTE) == (12, 0)
    assert (EXIT_HOUR, EXIT_MINUTE) == (15, 30)
    assert BAR_MINUTES == 30


def test_build_observations_custom_bar_times_are_honoured():
    """Entry/exit geometry is parameterised, not hard-coded."""
    rows = session_bars(
        date(2026, 2, 10),
        "AAA",
        overrides={(10, 30): (10.0, 11.0), (14, 0): (12.0, 13.0)},
    )

    obs = build_observations(
        pd.DataFrame(rows),
        now=AS_OF,
        entry_hour=10,
        entry_minute=30,
        exit_hour=14,
        exit_minute=0,
    )

    assert len(obs) == 1
    assert obs.iloc[0]["entry_price"] == pytest.approx(10.0)
    assert obs.iloc[0]["exit_price"] == pytest.approx(13.0)


def test_build_observations_invalid_geometry_raises():
    rows = session_bars(date(2026, 2, 10), "AAA")
    with pytest.raises(ValueError, match=r"entry_hour and exit_hour"):
        build_observations(pd.DataFrame(rows), now=AS_OF, entry_hour=25)
    with pytest.raises(ValueError, match=r"entry_minute and exit_minute"):
        build_observations(pd.DataFrame(rows), now=AS_OF, exit_minute=99)
    with pytest.raises(ValueError, match="bar_minutes must be positive"):
        build_observations(pd.DataFrame(rows), now=AS_OF, bar_minutes=0)


def test_build_observations_output_columns():
    rows = session_bars(date(2026, 2, 10), "AAA")
    obs = build_observations(pd.DataFrame(rows), now=AS_OF)
    assert set(obs.columns) >= {
        "session",
        "symbol",
        "entry_price",
        "exit_price",
        "return",
        "win",
    }


def test_build_observations_sorted_by_session_symbol():
    """Output must be sorted by (session ASC, symbol ASC) regardless of input order."""
    rows = session_bars(date(2026, 7, 10), "BBB", base=200.0)
    rows += session_bars(date(2026, 2, 10), "AAA")
    obs = build_observations(pd.DataFrame(rows), now=AS_OF)

    assert obs.iloc[0]["session"] == date(2026, 2, 10)
    assert obs.iloc[0]["symbol"] == "AAA"
    assert obs.iloc[1]["session"] == date(2026, 7, 10)
    assert obs.iloc[1]["symbol"] == "BBB"
    assert len(obs) == 2


def test_build_observations_missing_columns_raises():
    bars = pd.DataFrame(
        {"timestamp": [datetime(2026, 2, 10, 12, tzinfo=NY)], "symbol": ["AAA"]}
    )
    with pytest.raises(ValueError, match="bars missing required columns"):
        build_observations(bars, now=AS_OF)


def test_build_observations_excludes_nonpositive_prices():
    rows = session_bars(date(2026, 2, 10), "AAA", overrides={(12, 0): (0.0, 101.0)})
    rows += session_bars(date(2026, 2, 10), "BBB", base=200.0)
    obs = build_observations(pd.DataFrame(rows), now=AS_OF)
    assert "AAA" not in obs["symbol"].values
    assert "BBB" in obs["symbol"].values


def test_build_observations_tie_is_loss():
    """Exact tie (exit == entry) must produce win=False."""
    rows = session_bars(
        date(2026, 2, 10),
        "TIE",
        overrides={(12, 0): (100.0, 100.0), (15, 30): (100.0, 100.0)},
    )
    obs = build_observations(pd.DataFrame(rows), now=AS_OF)
    assert len(obs) == 1
    # Use bool() to coerce numpy.bool_ -> Python bool before identity check.
    assert bool(obs.iloc[0]["win"]) is False


def test_build_observations_missing_exit_excluded():
    """Stock-days with no 15:30 bar (e.g. a 13:00 early close) are excluded."""
    rows = [
        r
        for r in session_bars(date(2026, 11, 27), "CCC")
        if r["timestamp"].hour < 13  # half-day session
    ]
    obs = build_observations(pd.DataFrame(rows), now=AS_OF)
    assert len(obs) == 0


def test_build_observations_duplicate_entry_bars_raises():
    """Two 12:00 bars for the same session/symbol must raise, not Cartesian-join."""
    rows = session_bars(date(2026, 2, 10), "AAA")
    rows.append(
        {
            "timestamp": datetime(2026, 2, 10, 12, 0, tzinfo=NY),
            "symbol": "AAA",
            "open": 102.0,
            "close": 103.0,
        }
    )
    with pytest.raises(ValueError, match="duplicate 12:00 entry bars"):
        build_observations(pd.DataFrame(rows), now=AS_OF)


def test_build_observations_duplicate_exit_bars_raises():
    """Two 15:30 bars for the same session/symbol must raise ValueError."""
    rows = session_bars(date(2026, 2, 10), "AAA")
    rows.append(
        {
            "timestamp": datetime(2026, 2, 10, 15, 30, tzinfo=NY),
            "symbol": "AAA",
            "open": 106.0,
            "close": 107.0,
        }
    )
    with pytest.raises(ValueError, match="duplicate 15:30 exit bars"):
        build_observations(pd.DataFrame(rows), now=AS_OF)


def test_build_observations_pacific_time_converted_to_new_york():
    """09:00 PT == 12:00 ET (entry) and 12:30 PT == 15:30 ET (exit).

    Bars stamped in Pacific time must be converted before matching, so the
    Pacific 09:00 bar is the entry -- not the Pacific 12:00 bar, which is
    15:00 ET and is not a bar this study uses.
    """
    pt_grid = [(h - 3, m) for (h, m) in GRID_30M]
    rows = session_bars(
        date(2026, 2, 10),
        "ZZZ",
        overrides={
            (9, 0): (50.0, 51.0),  # 12:00 ET -> entry
            (12, 0): (777.0, 778.0),  # 15:00 ET -> not used
            (12, 30): (55.0, 56.0),  # 15:30 ET -> exit
        },
        grid=pt_grid,
        tz=PT,
    )

    obs = build_observations(pd.DataFrame(rows), now=AS_OF)

    assert len(obs) == 1
    row = obs.iloc[0]
    assert row["symbol"] == "ZZZ"
    assert row["entry_price"] == pytest.approx(50.0)
    assert row["exit_price"] == pytest.approx(56.0)
    assert bool(row["win"]) is True


def test_build_observations_dst_winter_and_summer_sessions():
    """Both EST and EDT sessions must match on wall-clock time."""
    rows = session_bars(
        date(2026, 1, 20),
        "AAA",
        overrides={(12, 0): (10.0, 10.5), (15, 30): (11.0, 12.0)},
    )
    rows += session_bars(
        date(2026, 7, 20),
        "AAA",
        overrides={(12, 0): (20.0, 20.5), (15, 30): (21.0, 22.0)},
    )
    obs = build_observations(pd.DataFrame(rows), now=AS_OF)
    assert list(obs["session"]) == [date(2026, 1, 20), date(2026, 7, 20)]
    assert list(obs["exit_price"]) == pytest.approx([12.0, 22.0])


def test_build_observations_tz_naive_treated_as_new_york():
    rows = session_bars(
        date(2026, 2, 10),
        "AAA",
        overrides={(12, 0): (100.0, 101.0), (15, 30): (104.0, 105.0)},
    )
    for row in rows:
        row["timestamp"] = row["timestamp"].replace(tzinfo=None)
    obs = build_observations(pd.DataFrame(rows), now=AS_OF)
    assert len(obs) == 1
    assert obs.iloc[0]["exit_price"] == pytest.approx(105.0)


# ---------------------------------------------------------------------------
# Currently-forming exit bars
# ---------------------------------------------------------------------------


def test_build_observations_drops_session_whose_exit_bar_is_still_forming():
    """A 15:30 bar mid-formation at 15:45 must not be treated as a close."""
    rows = session_bars(
        date(2026, 8, 12),
        "AAA",
        overrides={(12, 0): (100.0, 101.0), (15, 30): (104.0, 105.0)},
    )
    rows += session_bars(
        date(2026, 8, 13),
        "AAA",
        overrides={(12, 0): (110.0, 111.0), (15, 30): (114.0, 115.0)},
    )

    obs = build_observations(
        pd.DataFrame(rows), now=datetime(2026, 8, 13, 15, 45, tzinfo=NY)
    )

    assert list(obs["session"]) == [date(2026, 8, 12)]


def test_build_observations_keeps_session_when_exit_interval_just_closed():
    """At exactly 16:00 ET the 15:30-16:00 bar is complete and must be kept."""
    rows = session_bars(
        date(2026, 8, 13),
        "AAA",
        overrides={(12, 0): (110.0, 111.0), (15, 30): (114.0, 115.0)},
    )

    obs = build_observations(
        pd.DataFrame(rows), now=datetime(2026, 8, 13, 16, 0, tzinfo=NY)
    )

    assert list(obs["session"]) == [date(2026, 8, 13)]


def test_filter_incomplete_exit_sessions_requires_tz_aware_now():
    obs = pd.DataFrame(
        {
            "session": [date(2026, 8, 13)],
            "symbol": ["AAA"],
            "return": [0.01],
            "win": [True],
        }
    )
    with pytest.raises(ValueError, match="timezone-aware"):
        filter_incomplete_exit_sessions(obs, datetime(2026, 8, 13, 16, 0))


def test_filter_incomplete_exit_sessions_accepts_other_timezones():
    """A UTC as-of instant is converted, not compared naively."""
    obs = pd.DataFrame(
        {
            "session": [date(2026, 8, 13)],
            "symbol": ["AAA"],
            "return": [0.01],
            "win": [True],
        }
    )
    utc = ZoneInfo("UTC")
    # 19:59Z == 15:59 EDT -> exit bar still forming
    still_forming = filter_incomplete_exit_sessions(
        obs, datetime(2026, 8, 13, 19, 59, tzinfo=utc)
    )
    # 20:00Z == 16:00 EDT -> complete
    complete = filter_incomplete_exit_sessions(
        obs, datetime(2026, 8, 13, 20, 0, tzinfo=utc)
    )
    assert len(still_forming) == 0
    assert len(complete) == 1


def test_filter_incomplete_exit_sessions_empty_frame_is_passthrough():
    obs = pd.DataFrame(columns=["session", "symbol", "return", "win"])
    out = filter_incomplete_exit_sessions(obs, datetime(2026, 8, 13, 16, 0, tzinfo=NY))
    assert out.empty


def test_exit_interval_end_is_dst_aware():
    """16:00 ET is UTC-05:00 in winter and UTC-04:00 in summer."""
    winter = exit_interval_end(date(2026, 1, 20))
    summer = exit_interval_end(date(2026, 7, 20))
    assert winter.hour == 16 and winter.minute == 0
    assert summer.hour == 16 and summer.minute == 0
    assert winter.utcoffset() == timedelta(hours=-5)
    assert summer.utcoffset() == timedelta(hours=-4)


# ---------------------------------------------------------------------------
# summarize_observations
# ---------------------------------------------------------------------------


def test_summary_reports_stock_day_and_equal_weight_basket_rates():
    observations = pd.DataFrame(
        {
            "session": pd.to_datetime(
                ["2026-08-10", "2026-08-10", "2026-08-11", "2026-08-11"]
            ).date,
            "symbol": ["AAA", "BBB", "AAA", "BBB"],
            "return": [0.02, -0.01, -0.02, -0.01],
            "win": [True, False, False, False],
        }
    )

    summary = summarize_observations(observations, expected_symbols=2)

    # Rates and coverage
    assert summary.stock_day_win_rate_pct == pytest.approx(25.0)
    assert summary.basket_day_win_rate_pct == pytest.approx(50.0)
    assert summary.valid_stock_days == 4
    assert summary.coverage_pct == pytest.approx(100.0)
    # Return statistics
    # mean([0.02, -0.01, -0.02, -0.01]) = -0.005 -> -0.5 %
    assert summary.mean_stock_day_return_pct == pytest.approx(-0.5)
    # median(sorted: -0.02, -0.01, -0.01, 0.02) = (-0.01 + -0.01)/2 = -0.01 -> -1.0 %
    assert summary.median_stock_day_return_pct == pytest.approx(-1.0)
    # basket daily: 2026-08-10 = mean(0.02,-0.01)=0.005; 2026-08-11 = mean(-0.02,-0.01)=-0.015
    # cumulative: (1.005)(0.985) - 1 = -0.010075 -> -1.0075 %
    assert summary.cumulative_basket_return_pct == pytest.approx(-1.0075, rel=1e-4)
    # Session and symbol metadata
    assert summary.start_session == date(2026, 8, 10)
    assert summary.end_session == date(2026, 8, 11)
    assert summary.sessions == 2
    assert summary.symbols_observed == 2
    assert summary.expected_stock_days == 4


def test_summary_missing_columns_raises():
    """Observations lacking any of session/symbol/return/win must raise ValueError."""
    obs_no_win = pd.DataFrame(
        {
            "session": pd.to_datetime(["2026-08-10"]).date,
            "symbol": ["AAA"],
            "return": [0.01],
            # "win" deliberately omitted
        }
    )
    with pytest.raises(ValueError, match="observations missing required columns"):
        summarize_observations(obs_no_win, expected_symbols=1)


def test_summary_missing_multiple_columns_names_all():
    """Error message must name every missing column, not just the first."""
    obs_bare = pd.DataFrame({"session": pd.to_datetime(["2026-08-10"]).date})
    with pytest.raises(ValueError, match="observations missing required columns"):
        summarize_observations(obs_bare, expected_symbols=1)


def test_summary_empty_observations_raises():
    obs = pd.DataFrame(columns=["session", "symbol", "return", "win"])
    with pytest.raises(ValueError, match="no complete stock-days"):
        summarize_observations(obs, expected_symbols=2)


def test_summary_nonpositive_expected_symbols_raises():
    obs = pd.DataFrame(
        {
            "session": pd.to_datetime(["2026-08-10"]).date,
            "symbol": ["AAA"],
            "return": [0.01],
            "win": [True],
        }
    )
    with pytest.raises(ValueError, match="expected_symbols must be positive"):
        summarize_observations(obs, expected_symbols=0)


def test_summary_valid_stock_days_exceeds_expected_raises():
    """valid_stock_days > n_sessions * expected_symbols must raise ValueError."""
    observations = pd.DataFrame(
        {
            # 3 stock-days in 1 session but expected_symbols=2 -> exceeds
            "session": pd.to_datetime(["2026-08-10", "2026-08-10", "2026-08-10"]).date,
            "symbol": ["AAA", "BBB", "CCC"],
            "return": [0.01, 0.02, 0.03],
            "win": [True, True, True],
        }
    )
    with pytest.raises(
        ValueError, match="valid_stock_days.*exceeds expected_stock_days"
    ):
        summarize_observations(observations, expected_symbols=2)


def test_summary_drift_summary_is_immutable():
    observations = pd.DataFrame(
        {
            "session": pd.to_datetime(["2026-08-10", "2026-08-10"]).date,
            "symbol": ["AAA", "BBB"],
            "return": [0.02, -0.01],
            "win": [True, False],
        }
    )
    summary = summarize_observations(observations, expected_symbols=2)
    assert isinstance(summary, DriftSummary)
    with pytest.raises((TypeError, AttributeError)):
        summary.sessions = 999  # type: ignore[misc]
