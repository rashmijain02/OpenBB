r"""Read-only response-provenance audit of the 23 advisor PI widgets (#1536).

Calls each widget endpoint through the token-gated gateway with the widget's
default parameters (``widgets.json``, as the advisor app layouts place them:
the header scope is empty unless ``--owner``/``--account``/``--symbol`` is
given) and records, per widget: id, HTTP status, data state, data source,
data as-of and the reason. The state comes from the ``X-PI-Data-*`` headers,
or from the body's provenance (row fields, chart ``layout.meta``, metric
``Data State`` card, Markdown disclosure) when a header is missing.

Only GET requests are sent. The bearer token is read from ``--token-file``
(a file holding the token, or an env file with a ``PI_WIDGET_BACKEND_TOKEN=``
line) and is never printed or written. The report goes to ``--out`` (``.json``
or ``.csv``); stdout carries counts by state only, never values.

Usage::

    python scripts/pi_provenance_audit.py --token-file <generated.env> \\
        --out <local>/pi-provenance.json [--base-url https://masterslab.lan/intel] \\
        [--ca-file <ca.pem>]

Exit codes: 0 = no widget answered ``demo``; 1 = at least one did;
2 = setup error (token file, widgets.json).
"""

from __future__ import annotations

import argparse
import csv
import json
import re
import ssl
import sys
import urllib.error
import urllib.parse
import urllib.request
from collections import Counter
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any

DEFAULT_BASE_URL = "https://masterslab.lan/intel"
TOKEN_KEY = "PI_WIDGET_BACKEND_TOKEN"  # noqa: S105  # nosec B105 - a name
TIMEOUT = 60.0
MAX_BODY = 16 * 1024 * 1024

#: The 23 advisor widgets with a source-declared demo/sample path.
ADVISOR_WIDGETS: tuple[str, ...] = (
    "pi_xray_sector",
    "pi_xray_country",
    "pi_lookthrough_top25",
    "pi_concentration_gauge",
    "pi_event_calendar",
    "pi_risk_dashboard",
    "pi_risk_vol_chart",
    "pi_paper_ticket",
    "pi_paper_blotter",
    "pi_paper_performance",
    "pi_paper_perf_kpis",
    "pi_whatif_card",
    "pi_brinson_attribution",
    "pi_news_ribbon",
    "pi_alerts_panel",
    "pi_backtest_button",
    "pi_equity_profile_header",
    "pi_equity_key_stats",
    "pi_equity_financial_charts",
    "pi_institutional_ownership",
    "pi_insider_trading",
    "pi_charting",
    "pi_peer_multiples",
)
FIELDS = (
    "widget_id",
    "endpoint",
    "http_status",
    "data_state",
    "data_source",
    "data_as_of",
    "reason",
    "provenance_from",
)
_STATES = "Live|Cached|Demo|Stale|Partial|Unavailable|Forbidden"
_MARKDOWN_RE = re.compile(
    rf"\*\*Data state:\*\* ({_STATES}) - (.*?)\. Source: `([^`]*)`; as of (\S+?)\.?$",
    re.MULTILINE,
)
_METRIC_RE = re.compile(rf"^({_STATES}): (.*)$", re.DOTALL)
#: The header-linked params an operator may set for a real-scope run.
SCOPE_PARAMS = ("owner", "account", "symbol")
EMPTY_BY_DEFAULT = frozenset({"owner", "account"})

Fetch = Callable[[str, Mapping[str, str]], tuple[int, dict[str, str], bytes]]


class AuditError(RuntimeError):
    """A setup problem (token file, catalogue) that stops the audit."""


def read_token(path: Path) -> str:
    """Return the bearer token from ``path`` (never logged)."""
    try:
        text = path.read_text(encoding="utf-8")
    except OSError as exc:
        raise AuditError("token file is not readable") from exc
    for line in text.splitlines():
        key, sep, value = line.partition("=")
        if sep and key.strip() == TOKEN_KEY:
            token = value.strip().strip("'\"")
            break
    else:
        lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
        token = lines[0] if len(lines) == 1 and "=" not in lines[0] else ""
    if not token:
        raise AuditError(f"token file holds no token (or no {TOKEN_KEY}= line)")
    return token


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """Never follow a redirect: the token must only reach the chosen host."""

    def redirect_request(self, *_args: Any, **_kwargs: Any) -> None:  # type: ignore[override]
        return None


def make_fetch(
    token: str, ca_file: str | None = None, allow_http: bool = False
) -> Fetch:
    """Return a GET-only fetcher that sends the bearer token.

    https only unless ``allow_http``; environment proxies are ignored and
    redirects are never followed, so the token cannot be sent elsewhere.
    """
    context = ssl.create_default_context(cafile=ca_file)
    opener = urllib.request.build_opener(
        urllib.request.ProxyHandler({}),
        urllib.request.HTTPSHandler(context=context),
        _NoRedirect,
    )

    def fetch(url: str, params: Mapping[str, str]) -> tuple[int, dict, bytes]:
        query = urllib.parse.urlencode(params)
        full = f"{url}?{query}" if query else url
        lowered = full.lower()
        if not (
            lowered.startswith("https://")
            or (allow_http and lowered.startswith("http://"))
        ):
            raise AuditError(
                "base url must be https (pass --allow-http for a trusted loopback)"
            )
        request = urllib.request.Request(  # noqa: S310 - scheme checked above
            full,
            method="GET",
            headers={"Authorization": f"Bearer {token}", "Accept": "application/json"},
        )
        try:
            with opener.open(
                request, timeout=TIMEOUT
            ) as resp:  # noqa: S310  # nosec B310
                return resp.status, dict(resp.headers.items()), resp.read(MAX_BODY)
        except urllib.error.HTTPError as exc:
            return exc.code, dict(exc.headers.items()), exc.read(MAX_BODY)

    return fetch


def default_params(widget: Mapping[str, Any], scope: Mapping[str, str]) -> dict:
    """Return the widget's default params, plus any operator-set header scope."""
    params = {
        str(p["paramName"]): str(p["value"])
        for p in widget.get("params", [])
        if isinstance(p, dict)
        and p.get("paramName")
        and p.get("value") not in (None, "")
    }
    names = {
        p.get("paramName") for p in widget.get("params", []) if isinstance(p, dict)
    }
    for name in SCOPE_PARAMS:
        if name in EMPTY_BY_DEFAULT:
            params.pop(name, None)  # the header starts with no scope chosen
        if scope.get(name) and name in names:
            params[name] = scope[name]
    return params


def _from_body(body: bytes) -> dict[str, str]:
    """Read the provenance a response body declares (headers missing)."""
    try:
        data: Any = json.loads(body.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        return {}
    if isinstance(data, dict):
        meta = (data.get("layout") or {}).get("meta") or {}
        if isinstance(meta, dict) and "state" in meta:
            return {
                "data_state": str(meta.get("state", "")),
                "data_source": str(meta.get("source", "")),
                "data_as_of": str(meta.get("asOf", "")),
                "reason": str(meta.get("reason", "")),
            }
        return {}
    if isinstance(data, str):
        match = _MARKDOWN_RE.search(data)
        if not match:
            return {}
        label, reason, source, as_of = match.groups()
        return {
            "data_state": label.lower(),
            "data_source": source,
            "data_as_of": as_of,
            "reason": reason,
        }
    if isinstance(data, list):
        rows = [r for r in data if isinstance(r, dict)]
        for row in rows:
            if row.get("label") == "Data State":
                match = _METRIC_RE.match(str(row.get("value", "")))
                if match:
                    return {
                        "data_state": match.group(1).lower(),
                        "reason": match.group(2),
                    }
        for row in rows:
            if "data_state" in row:
                message = str(row.get("message", ""))
                return {
                    "data_state": str(row["data_state"]),
                    "data_source": str(row.get("data_source", "")),
                    "data_as_of": str(row.get("data_as_of", "")),
                    "reason": message.removeprefix("Unavailable: "),
                }
    return {}


def audit_widget(
    base_url: str,
    widget_id: str,
    widget: Mapping[str, Any] | None,
    fetch: Fetch,
    scope: Mapping[str, str],
) -> dict[str, Any]:
    """Call one widget and return its report row (no data values)."""
    row: dict[str, Any] = dict.fromkeys(FIELDS, "")
    row["widget_id"] = widget_id
    if widget is None:
        row.update(data_state="missing", reason="widget not in the backend catalogue")
        return row
    endpoint = "/" + str(widget.get("endpoint", "")).lstrip("/")
    row["endpoint"] = endpoint
    try:
        status, headers, body = fetch(
            base_url.rstrip("/") + endpoint, default_params(widget, scope)
        )
    except (OSError, AuditError) as exc:
        row.update(data_state="error", reason=f"request failed: {type(exc).__name__}")
        return row
    lower = {k.lower(): v for k, v in headers.items()}
    row["http_status"] = status
    body_meta = _from_body(body) if status == 200 else {}
    if lower.get("x-pi-data-state"):
        row.update(
            data_state=lower["x-pi-data-state"],
            data_source=lower.get("x-pi-data-source", ""),
            data_as_of=lower.get("x-pi-data-as-of", ""),
            reason=body_meta.get("reason", ""),
            provenance_from="headers",
        )
    elif body_meta:
        row.update(body_meta, provenance_from="body")
    else:
        row.update(
            data_state="error" if status != 200 else "no-provenance",
            reason="" if status == 200 else f"HTTP {status}",
            provenance_from="none",
        )
    return row


def load_catalogue(base_url: str, fetch: Fetch) -> dict[str, Any]:
    """Fetch the deployed backend's ``widgets.json``."""
    try:
        status, _headers, body = fetch(base_url.rstrip("/") + "/widgets.json", {})
    except (urllib.error.URLError, OSError) as exc:
        raise AuditError(f"gateway unreachable ({type(exc).__name__})") from None
    if status != 200:
        raise AuditError(f"widgets.json answered HTTP {status}")
    try:
        catalogue = json.loads(body.decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as exc:
        raise AuditError("widgets.json is not JSON") from exc
    if not isinstance(catalogue, dict):
        raise AuditError("widgets.json is not an object")
    return catalogue


def write_report(rows: Sequence[Mapping[str, Any]], out: Path) -> None:
    """Write the rows as JSON (default) or CSV (``.csv``)."""
    out.parent.mkdir(parents=True, exist_ok=True)
    if out.suffix.lower() == ".csv":
        with out.open("w", encoding="utf-8", newline="") as handle:
            writer = csv.DictWriter(handle, fieldnames=FIELDS)
            writer.writeheader()
            writer.writerows(rows)
    else:
        out.write_text(json.dumps(list(rows), indent=2) + "\n", encoding="utf-8")


def run(
    base_url: str,
    fetch: Fetch,
    out: Path,
    scope: Mapping[str, str] | None = None,
    widgets: Sequence[str] = ADVISOR_WIDGETS,
) -> Counter:
    """Audit ``widgets``, write the report and return the counts by state."""
    catalogue = load_catalogue(base_url, fetch)
    rows = [
        audit_widget(base_url, wid, catalogue.get(wid), fetch, scope or {})
        for wid in widgets
    ]
    write_report(rows, out)
    return Counter(str(r["data_state"]) for r in rows)


def main(argv: Sequence[str] | None = None) -> int:
    """CLI entry point."""
    parser = argparse.ArgumentParser(description=__doc__.split("\n", 1)[0])
    parser.add_argument("--token-file", required=True, type=Path)
    parser.add_argument("--out", required=True, type=Path)
    parser.add_argument("--base-url", default=DEFAULT_BASE_URL)
    parser.add_argument("--ca-file", default=None, help="CA bundle for the gateway")
    parser.add_argument(
        "--allow-http",
        action="store_true",
        help="allow a plain-http base url (trusted loopback only)",
    )
    for name in SCOPE_PARAMS:
        parser.add_argument(f"--{name}", default="", help=f"header {name} param")
    args = parser.parse_args(argv)
    scope = {name: getattr(args, name) for name in SCOPE_PARAMS}
    try:
        token = read_token(args.token_file)
        fetch = make_fetch(token, args.ca_file, args.allow_http)
        counts = run(args.base_url, fetch, args.out, scope)
    except (urllib.error.URLError, OSError) as exc:
        print(  # noqa: T201
            f"audit failed: gateway unreachable ({type(exc).__name__})",
            file=sys.stderr,
        )
        return 2
    except AuditError as exc:
        print(f"audit failed: {exc}", file=sys.stderr)  # noqa: T201
        return 2
    total = sum(counts.values())
    print(f"widgets audited: {total}")  # noqa: T201
    for state, count in sorted(counts.items()):
        print(f"  {state}: {count}")  # noqa: T201
    return 1 if counts.get("demo") else 0


if __name__ == "__main__":
    sys.exit(main())
