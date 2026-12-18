"""#1700: the MCP cache-job status view carries no holdings-derived count or token.

Both allowlisted jobs read held symbols from ``Portfolio_Positions``. The
status view keeps only a warning flag (not a count, which revealed how many
held symbols failed) and admits ``outcome`` / ``data_status`` only from the
explicit sets of values the two handlers produce, so a bare ticker never
passes.
"""

# pylint: disable=protected-access

from datetime import datetime, timezone

import pytest
from openbb_core.app.jobs.models import JobResult, JobRun
from openbb_mcp_server.adapters import cache_jobs
from openbb_mcp_server.adapters.cache_jobs import CacheJobRunStatus, _status_view
from portfolio_utils.fmp_sync.checks import DATA_STATUSES

FIXTURE_TIME = datetime(2026, 12, 16, 6, 0, tzinfo=timezone.utc)


def _run(*, warnings=(), outcome=None, data_status=None) -> JobRun:
    summary: dict = {}
    if outcome is not None:
        summary["outcome"] = outcome
    if data_status is not None:
        summary["readiness"] = {
            "target_date": "2026-12-15",
            "data_status": data_status,
        }
    return JobRun(
        run_id="run-1700",
        job_name="portfolio.position_history",
        status="succeeded_with_warnings" if warnings else "succeeded",
        created_at=FIXTURE_TIME,
        updated_at=FIXTURE_TIME,
        result=JobResult(summary=summary, warnings=list(warnings)),
    )


def test_status_view_has_no_warning_count():
    """The count of warnings (= failed held symbols) is not a field (#1700)."""
    assert "warning_count" not in CacheJobRunStatus.model_fields
    assert CacheJobRunStatus.model_fields["has_warnings"].annotation is bool


@pytest.mark.parametrize("count", [1, 2, 7, 100])
def test_any_number_of_warnings_projects_to_the_same_flag(count):
    """One failed held symbol and a hundred are indistinguishable."""
    one = _status_view(_run(warnings=["w"])).model_dump(mode="json")
    many = _status_view(_run(warnings=["w"] * count)).model_dump(mode="json")
    assert one == many
    assert many["has_warnings"] is True
    assert str(count * 1000 + 17) not in str(many)


def test_run_without_warnings_reports_false():
    """No warnings, or no result at all, reports the flag as False."""
    assert _status_view(_run()).has_warnings is False
    bare = JobRun(
        run_id="run-queued",
        job_name="portfolio.etf_holdings",
        created_at=FIXTURE_TIME,
        updated_at=FIXTURE_TIME,
    )
    assert _status_view(bare).has_warnings is False


def test_data_status_enum_matches_the_readiness_vocabulary():
    """The admitted data statuses are exactly the readiness aggregate set."""
    assert frozenset(DATA_STATUSES) == cache_jobs._DATA_STATUSES
    assert frozenset({"SKIPPED_BUSY"}) == cache_jobs._OUTCOMES


@pytest.mark.parametrize("value", sorted(DATA_STATUSES))
def test_known_data_status_is_kept(value):
    """Every real readiness status passes through."""
    assert _status_view(_run(data_status=value)).data_status == value


def test_known_outcome_is_kept():
    """The only handler outcome token passes through."""
    assert _status_view(_run(outcome="SKIPPED_BUSY")).outcome == "SKIPPED_BUSY"


@pytest.mark.parametrize("token", ["AAPL", "BRK_B", "SYNTHFIDELITY", "MSFT", "STALE"])
def test_ticker_shaped_tokens_are_dropped(token):
    """A bare ticker matched the old token regex; the enum rejects it."""
    view = _status_view(_run(outcome=token, data_status=token))
    assert view.outcome is None
    assert view.data_status is None
    assert token not in view.model_dump_json()
