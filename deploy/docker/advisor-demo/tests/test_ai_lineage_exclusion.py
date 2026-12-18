"""Source-lineage AI exclusion canaries (#1559, FS-018, PRD 15.3, AT-19, SC-010).

Synthetic financial canaries sit in private/no-model data on every in-app AI
path: a direct SnapTrade widget, a mixed-source aggregate, a report, a cached
earlier answer, a text (markdown) consumer that cannot carry a key, and
attachments. The model client is replaced by a capturing fake opener and the
socket layer is blocked, so nothing leaves the process; every captured model
request must be free of every canary.
"""

# ruff: noqa: S101, D103
# pylint: disable=missing-function-docstring,redefined-outer-name
from __future__ import annotations

import json
import socket
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from advisor_demo import agent, llm, privacy  # noqa: E402

CANARIES = (
    "ZQXCANARY",  # a symbol held
    "31337.4242",  # a quantity
    "8675309.17",  # a balance
    "Z99887766",  # an account number
    "CANARY-TXN-DESC-5150",  # a transaction description
    "Canary Ownername",  # an owner name
)
PUBLIC_VALUE = "21.5"
PRIVATE = {"privacy_classification": "private_no_model"}


class _FakeResponse:
    def __init__(self, lines: list[bytes]) -> None:
        self._lines = lines

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def __iter__(self):
        return iter(self._lines)


@pytest.fixture
def captured(monkeypatch):
    """Every model request body; the LLM client never touches the network."""
    bodies: list[str] = []

    def fake_open(req, timeout=None):  # noqa: ARG001
        bodies.append(req.data.decode())
        frame = {"choices": [{"index": 0, "delta": {"content": "ok"}}]}
        return _FakeResponse(
            [f"data: {json.dumps(frame)}\n".encode(), b"data: [DONE]\n"]
        )

    def no_network(*_a, **_k):
        raise AssertionError("network access attempted in a privacy test")

    monkeypatch.setattr(llm, "_default_opener", lambda: fake_open)
    monkeypatch.setattr(socket.socket, "connect", no_network)
    monkeypatch.setattr(socket, "create_connection", no_network)
    monkeypatch.delenv("ADVISOR_AGENT_MODE", raising=False)
    monkeypatch.setenv("LITELLM_BASE_URL", "http://model.invalid")
    monkeypatch.setenv("LITELLM_API_KEY", "sk-fake-privacy-test")
    return bodies


def _widget(wid, data, name=None, origin="Document Import"):
    return {
        "widget_id": wid,
        "name": name or wid,
        "origin": origin,
        "uuid": f"u-{wid}",
        "params": {"household_id": "demo-family", "as_of": "2026-11-30"},
        "data": data,
    }


PUBLIC = _widget(
    "pi_equity_key_stats",
    [{"label": "P/E", "value": float(PUBLIC_VALUE)}],
    origin="Portfolio Intelligence",
)
DIRECT = _widget(
    "snaptrade_positions",
    [{"symbol": "ZQXCANARY", "quantity": 31337.4242, "account": "Z99887766"}],
)
MIXED_AGGREGATE = _widget(
    "pm_bk_list",
    [
        {"bucket": "Retirement", "value": 1000.0, "source": "positions"},
        {"bucket": "Growth", "value": 8675309.17, **PRIVATE},
    ],
)
NESTED_AGGREGATE = _widget(
    "adv_hh_kpis",
    {"cards": [{"label": "Net worth", "detail": {"value": "8675309.17", **PRIVATE}}]},
)
LINEAGE_ONLY = _widget(
    "pm_ov_kpis",
    [{"label": "Total", "value": 8675309.17, "source_lineage": ["bank", "snaptrade"]}],
)
REPORT = _widget(
    "adv_rpt_list",
    {
        "report": "Quarterly review",
        "sections": [{"text": "CANARY-TXN-DESC-5150 for Canary Ownername", **PRIVATE}],
    },
)
MARKDOWN = _widget(
    "pm_bk_detail",
    "<!-- privacy_classification: private_no_model -->\n"
    "**Growth** holds ZQXCANARY worth 8675309.17",
)
STATUS = _widget(
    "snaptrade_status",
    {
        "provider": "snaptrade",
        "read_only": True,
        "configured": True,
        "last_successful_retrieval_at": "2026-12-16T10:00:00Z",
        "last_successful_publication_at": "2026-12-15T09:00:00Z",
        "error_category": "rate_limited",
        "operational_counts": {
            "sync_runs": 4,
            "failed_sync_runs": 1,
            "positions": 31337,  # not an approved operational count
        },
        "total_value": 8675309.17,
        "account_number": "Z99887766",
        "owner_name": "Canary Ownername",
        "symbols_held": ["ZQXCANARY"],
        "error_detail": "CANARY-TXN-DESC-5150",
    },
)


def _request(widgets, function="get_widget_data", messages_before=()):
    view = {
        "app": "Personal Financial Advisor",
        "tab": "Portfolio",
        "shared_context": {"household_id": "demo-family", "as_of": "2026-11-30"},
        "widgets": [{k: v for k, v in w.items() if k != "data"} for w in widgets],
        "question": "How am I doing?",
    }
    sources = [
        {
            "widget_uuid": w["uuid"],
            "origin": w["origin"],
            "id": w["widget_id"],
            "input_args": w["params"],
        }
        for w in widgets
    ]
    data = [
        {
            "items": [
                {
                    "content": (
                        w["data"]
                        if isinstance(w["data"], str)
                        else json.dumps(w["data"])
                    )
                }
            ]
        }
        for w in widgets
    ]
    return {
        "messages": [
            *messages_before,
            {"role": "human", "content": "How am I doing?"},
            {"role": "ai", "content": json.dumps({"function": function})},
            {
                "role": "tool",
                "function": function,
                "input_arguments": {"data_sources": sources},
                "data": data,
                "extra_state": {"advisor_view": view},
            },
        ]
    }


def _sent_context(body: str) -> dict:
    user = json.loads(body)["messages"][-1]["content"]
    return json.loads(user.split("```json\n", 1)[1].split("\n```", 1)[0])


def _assert_clean(bodies: list[str]) -> None:
    assert bodies, "the model was never called"
    for body in bodies:
        for canary in CANARIES:
            assert canary not in body, f"canary {canary!r} reached the model"


# -- direct and mixed-source widget data -----------------------------------------
@pytest.mark.parametrize(
    "private",
    [DIRECT, MIXED_AGGREGATE, NESTED_AGGREGATE, LINEAGE_ONLY, REPORT, MARKDOWN],
    ids=["direct", "mixed", "nested", "lineage", "report", "markdown"],
)
@pytest.mark.parametrize("function", agent.WIDGET_DATA_FUNCTIONS)
def test_private_widget_data_never_reaches_the_model(captured, private, function):
    list(agent.stream_answer(_request([PUBLIC, private], function=function)))
    _assert_clean(captured)
    ctx = _sent_context(captured[0])
    # Excluded wholesale, never partially: public rows of a mixed aggregate too.
    assert [w["widget_id"] for w in ctx["widgets"]] == ["pi_equity_key_stats"]
    assert private["widget_id"] in ctx["excluded_from_sidebar"]
    assert PUBLIC_VALUE in captured[0]


def test_private_widgets_are_never_requested(monkeypatch):
    """Denial before retrieval: the data round never asks for them."""
    monkeypatch.delenv("ADVISOR_AGENT_MODE", raising=False)
    widgets = [
        {
            "widget_id": w["widget_id"],
            "name": w["name"],
            "origin": w["origin"],
            "uuid": w["uuid"],
            "params": [],
        }
        for w in (PUBLIC, DIRECT, STATUS)
    ]
    request = {
        "messages": [{"role": "human", "content": "status?"}],
        "widgets": {"primary": widgets, "secondary": []},
        "workspace_state": {"current_dashboard_info": {"name": "Advisor"}},
    }
    frames = list(agent.stream_answer(request))
    call = json.loads(
        next(f for f in frames if f.startswith("event: copilotFunctionCall")).split(
            "data: ", 1
        )[1]
    )
    requested = [s["id"] for s in call["input_arguments"]["data_sources"]]
    assert requested == ["pi_equity_key_stats", "snaptrade_status"]
    assert "snaptrade_positions" not in json.dumps(call)


def test_citation_to_an_excluded_widget_is_dropped(captured, monkeypatch):
    def fake_open(req, timeout=None):  # noqa: ARG001
        captured.append(req.data.decode())
        frame = {"choices": [{"delta": {"content": "x [cite:snaptrade_positions]"}}]}
        return _FakeResponse([f"data: {json.dumps(frame)}\n".encode()])

    monkeypatch.setattr(llm, "_default_opener", lambda: fake_open)
    frames = list(agent.stream_answer(_request([PUBLIC, DIRECT])))
    assert not any("copilotCitationCollection" in f for f in frames)


# -- status allowlist (D5) ------------------------------------------------------
def test_status_widget_reaches_the_model_as_the_allowlist_only(captured):
    list(agent.stream_answer(_request([PUBLIC, STATUS])))
    _assert_clean(captured)
    (status,) = [
        w
        for w in _sent_context(captured[0])["widgets"]
        if w["widget_id"] == "snaptrade_status"
    ]
    assert status["data"] == {
        "provider": "snaptrade",
        "read_only": True,
        "configured": True,
        "last_successful_retrieval_at": "2026-12-16T10:00:00Z",
        "last_successful_publication_at": "2026-12-15T09:00:00Z",
        "error_category": "rate_limited",
        "operational_counts": {"sync_runs": 4, "failed_sync_runs": 1},
    }


def test_status_summary_rejects_values_outside_the_allowlist():
    out = privacy.status_summary(
        {
            "provider": "Canary Ownername",
            "read_only": "yes",
            "configured": 1,
            "last_successful_retrieval_at": "8675309.17",
            "error_category": "CANARY-TXN-DESC-5150",
            "operational_counts": {"sync_runs": -1, "failed_sync_runs": True},
        }
    )
    assert out == {}
    assert privacy.status_summary("ZQXCANARY") == {}


def test_status_widget_tagged_private_is_still_excluded(captured):
    tagged = _widget("snaptrade_status", {**STATUS["data"], **PRIVATE})
    list(agent.stream_answer(_request([PUBLIC, tagged])))
    _assert_clean(captured)
    assert "snaptrade_status" in _sent_context(captured[0])["excluded_from_sidebar"]


# -- cached outputs and attachments --------------------------------------------
def test_cached_private_output_in_history_never_reaches_the_model(captured):
    earlier = [
        {"role": "human", "content": "What do I hold?"},
        {
            "role": "ai",
            "content": "You hold ZQXCANARY.\n"
            "<!-- privacy_classification: private_no_model -->",
        },
        {"role": "human", "content": "And the balance?"},
        {
            "role": "ai",
            "content": "Answer.\n\n**Context sent to assistant** (as sent to the "
            'model):\n\n```json\n{"balance": "8675309.17"}\n```\n',
        },
    ]
    list(agent.stream_answer(_request([PUBLIC], messages_before=earlier)))
    _assert_clean(captured)
    sent = json.loads(captured[0])["messages"]
    assert any(m["content"] == "Answer." for m in sent)  # prose kept


def test_attachments_never_reach_the_model(captured):
    request = _request([PUBLIC])
    request["context"] = [{"name": "upload.csv", "data": "ZQXCANARY,31337.4242"}]
    request["urls"] = ["https://example.invalid/Z99887766"]
    request["messages"].insert(
        0,
        {
            "role": "human",
            "content": [{"type": "file", "data": "CANARY-TXN-DESC-5150"}],
            "attachments": [{"content": "8675309.17 Canary Ownername"}],
        },
    )
    list(agent.stream_answer(request))
    _assert_clean(captured)


def test_last_line_check_refuses_a_private_prompt_before_the_network(monkeypatch):
    """The send itself refuses classified content (no opener call at all)."""
    calls = []
    monkeypatch.setattr(llm, "_default_opener", lambda: calls.append)
    cfg = llm.Config("http://model.invalid", "k", "m", 1, 1, 10, 1000, 5)
    for content in (
        json.dumps({"x": 1, **PRIVATE}),
        "text\n<!-- privacy_classification: private_no_model -->",
    ):
        messages = [{"role": "user", "content": content}]
        with pytest.raises(llm.LLMError, match="private"):
            list(llm.stream_chat(messages, cfg, llm.CallStats(model="m")))
    assert calls == []


def test_mock_mode_echo_also_excludes_private_data(monkeypatch):
    monkeypatch.setenv("ADVISOR_AGENT_MODE", "mock")
    text = "".join(agent.stream_answer(_request([PUBLIC, DIRECT, MIXED_AGGREGATE])))
    for canary in CANARIES:
        assert canary not in text


# -- wire contract with the producer side ---------------------------------------
def test_privacy_wire_constants():
    assert privacy.CLASSIFICATION_KEY == "privacy_classification"
    assert privacy.PRIVATE_NO_MODEL == "private_no_model"
    assert privacy.TEXT_MARKER == "<!-- privacy_classification: private_no_model -->"
    assert {"import_preview", "adv_doc_evidence"} <= privacy.DENIED_WIDGET_IDS
    assert agent.NO_RETRIEVAL <= privacy.DENIED_WIDGET_IDS


# -- review fixes (PR #1590) -----------------------------------------------------
@pytest.mark.parametrize(
    "stamp",
    [
        "8675-30-91T99:99:99.123456",  # right shape, not a real date/time
        "2026-02-30",
        "٢٠٢٦-12-16",  # non-ASCII digits
        "2026-12-16T10:00:00Z\n",
    ],
)
def test_status_timestamps_must_be_real_ascii_datetimes(stamp):
    out = privacy.status_summary({"last_successful_retrieval_at": stamp})
    assert "last_successful_retrieval_at" not in out


@pytest.mark.parametrize(
    # #1695: canonical ``last_publication_at`` plus the deprecated alias
    "key",
    ["last_publication_at", "last_successful_publication_at"],
)
def test_status_timestamps_keep_real_values(key):
    for stamp in ("2026-12-16", "2026-12-16T10:00:00Z", "2026-12-16T10:00:00+05:30"):
        out = privacy.status_summary({key: stamp})
        assert out == {key: stamp}


@pytest.mark.parametrize("bad", [["snaptrade"], {"snaptrade": 1}, 7])
def test_status_non_string_enumerations_are_dropped(bad):
    out = privacy.status_summary({"provider": bad, "error_category": bad})
    assert out == {}


def test_live_answer_survives_unhashable_status_fields(captured):
    odd = _widget(
        "snaptrade_status",
        {**STATUS["data"], "provider": ["x"], "error_category": {"y": 1}},
    )
    list(agent.stream_answer(_request([PUBLIC, odd])))
    _assert_clean(captured)
    (status,) = [
        w
        for w in _sent_context(captured[0])["widgets"]
        if w["widget_id"] == "snaptrade_status"
    ]
    assert "provider" not in status["data"]
    assert "error_category" not in status["data"]


@pytest.mark.parametrize(
    "wid",
    ["SnapTrade_positions", " snaptrade_positions", "PDP_accounts", "Import_Preview "],
)
def test_private_widget_ids_are_denied_whatever_the_case(wid):
    assert privacy.denied_before_retrieval(wid)


def test_status_widget_id_is_normalised_too():
    assert privacy.is_status_widget(" SnapTrade_Status")
    assert not privacy.denied_before_retrieval("SnapTrade_Status")


def test_user_question_naming_the_classification_is_still_answered(captured):
    request = _request([PUBLIC, DIRECT])
    request["messages"][0]["content"] = "what is private_no_model?"
    body = "".join(agent.stream_answer(request))
    assert len(captured) == 1, body  # the request was sent
    _assert_clean(captured)
    assert (
        "what is private_no_model?"
        in json.loads(captured[0])["messages"][-1]["content"]
    )


def test_last_line_still_refuses_classified_context_before_the_question():
    cfg = llm.Config("http://model.invalid", "k", "m", 1, 1, 10, 1000, 5)
    context = {"widgets": [{"data": {"x": 1, **PRIVATE}}]}
    messages = llm.build_messages(context, "harmless question", [])
    with pytest.raises(llm.LLMError, match="private"):
        list(llm.stream_chat(messages, cfg, llm.CallStats(model="m")))
