"""Advisor report preview, export approval queue and export (#1516, AC-25 part b).

* **Preview**: the sections of a report run are the widgets of its advisor
  view. Their rows are read now from the existing views (``fetch``), every
  string is masked (at most 4 account digits) and nothing is stored.
* **Export request**: a report run plus a format (``csv`` or ``md``) is queued
  as ``pending`` in ``advisor_report_export`` (DDL: ``migrate_report_exports``).
* **Approval**: one-time. A conditional update moves ``pending`` to
  ``approved`` with the role and time; a second approval finds no pending row
  and is refused. The file is then written once under
  ``<evidence store>/exports/<sha256>.<format>``: the name is the content hash
  and carries no account number or name.
* **Download**: only an approved, unexpired export whose file still matches
  its hash. Each download is logged by export id and hash only.
* **Lineage** (#1573, FR-049): a section whose rows carry a source,
  as-of, cache state or the ``private_no_model`` classification (the opt-in
  canonical advisor readers) keeps them as ``lineage``; the preview shows it
  before approval and the file carries it. Sections without one are unchanged.
* **Approved lineage** (#1624): a canonical section's lineage also lists the
  generation ids it was read from and the per-account coverage. The preview
  shows a ``lineage id`` (a hash of every section's lineage); approving such an
  export requires that id, so the approval refuses data that changed after the
  preview (409) and the written file, whose hash the approval records, carries
  exactly the lineage that was approved.
* **Retention**: :func:`prune` deletes export files older than 30 days
  (``prune_exports`` is the command; ``remote.sh prune-exports`` runs it daily).

Logs carry ids, hashes and counts only.
"""

from __future__ import annotations

import csv
import hashlib
import io
import json
import logging
import os
import re
import secrets
import time
from collections.abc import Callable
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from typing import Any

from portfolio_utils import ai_privacy

from .masking import mask_label
from .migrate_report_exports import DOWNLOAD_TABLE, EXPORT_TABLE
from .migrate_report_runs import RUN_TABLE
from .publish import SqlTarget
from .reports import INCLUDED, MISSING, REPORT_TYPES, UNAVAILABLE, VIEWS
from .store import UPLOAD_ID_RE, EvidenceStore

LOG = logging.getLogger("portfolio_utils.import_wizard")

PENDING, APPROVED, FAILED, EXPIRED = "pending", "approved", "failed", "expired"
STATES = (PENDING, APPROVED, FAILED, EXPIRED)
ROLES = ("owner", "advisor")
FORMATS: dict[str, str] = {
    "csv": "text/csv; charset=utf-8",
    "md": "text/markdown; charset=utf-8",
}
# Who each report type is for (owner decision in #1516).
RECIPIENTS: dict[str, str] = {
    "monthly_review": "Owner (personal records)",
    "portfolio_review": "Owner and advisor",
    "cpa_package": "CPA",
    "quarterly_ips_check": "Owner and advisor (IPS review)",
}
RETENTION_DAYS = 30
EXPORTS_SUBDIR = "exports"
PREVIEW_ROWS = 10
EXPORT_ROWS = 10_000

EXPORT_ID_RE = re.compile(r"^EXP-[0-9a-f]{16}$")
REPORT_ID_RE = re.compile(r"^RPT-[\w.-]{1,76}$")
SHA_RE = re.compile(r"^[0-9a-f]{64}$")
_EXPORT_FILE = re.compile(r"^[0-9a-f]{64}\.(csv|md)$")
_TEMP_FILE = re.compile(r"^\.tmp-[0-9a-f]{12}$")
# Strings with many digits that are not account numbers: kept as they are.
_SAFE = (
    re.compile(r"^\d{4}-\d{2}-\d{2}(?:[T ]\d{2}:\d{2}(?::\d{2})?(?:\.\d+)?Z?)?$"),
    SHA_RE,
    UPLOAD_ID_RE,
    REPORT_ID_RE,
    EXPORT_ID_RE,
)
_STAMP = "%Y-%m-%d %H:%M:%S"

Fetch = Callable[[str, dict[str, str]], Any]


class ExportError(ValueError):
    """A refused export action; ``status`` is the HTTP status to answer."""

    def __init__(self, status: int, message: str) -> None:
        super().__init__(message)
        self.status = status


def _now() -> datetime:
    return datetime.now(timezone.utc).replace(microsecond=0)


def _stamp(when: datetime) -> str:
    return when.strftime(_STAMP)


def _parse(value: Any) -> datetime | None:
    try:
        return datetime.strptime(str(value)[:19], _STAMP).replace(tzinfo=timezone.utc)
    except (TypeError, ValueError):
        return None


# -- masking and sections -------------------------------------------------------
def mask_value(value: Any) -> Any:
    """Mask a cell: numbers and ``None`` pass, strings keep <= 4 account digits."""
    if value is None or isinstance(value, (bool, int, float)):
        return value
    if isinstance(value, (dict, list, tuple)):
        value = json.dumps(value, sort_keys=True, default=str)
    text = str(value)
    if any(p.match(text) for p in _SAFE):
        return text
    return mask_label(text)


def _payload_rows(payload: Any) -> list[dict[str, Any]] | None:
    """Rows of a view response; ``None`` when it is not a table."""
    if hasattr(payload, "body") and hasattr(payload, "status_code"):
        if payload.status_code != 200:
            return None
        payload = json.loads(bytes(payload.body))
    if isinstance(payload, dict):
        payload = [payload]
    if isinstance(payload, list) and all(isinstance(r, dict) for r in payload):
        return payload
    return None


def sections(
    run: dict[str, Any],
    catalog: dict[str, dict[str, Any]],
    fetch: Fetch,
    limit: int = EXPORT_ROWS,
) -> list[dict[str, Any]]:
    """Read each widget of the run's view now; rows masked, at most ``limit``.

    ``status`` is ``included`` (rows), ``missing`` (the view answered with no
    rows) or ``unavailable`` (not served here, not a table, or it failed);
    ``row_count`` is ``None`` when unavailable, never an invented 0.
    """
    spec = VIEWS.get(str(run.get("view", "")))
    if spec is None:
        return []
    params = {
        "as_of": str(run.get("as_of", "")),
        "snapshot_date": str(run.get("as_of", "")),
        "household_id": str(run.get("household", "")),
    }
    out = []
    for wid in spec.widgets:
        entry = catalog.get(wid) or {}
        endpoint = str(entry.get("endpoint") or "")
        sec: dict[str, Any] = {
            "widget_id": wid,
            "name": str(entry.get("name") or wid),
            "status": UNAVAILABLE,
            "fields": [],
            "rows": [],
            "row_count": None,
        }
        out.append(sec)
        if not endpoint:
            continue
        try:
            rows = _payload_rows(fetch(endpoint, params))
        except Exception as exc:  # pylint: disable=broad-except
            LOG.info("reports: section %s unreadable (%s)", wid, type(exc).__name__)
            continue
        if rows is None:
            continue
        fields: list[str] = []
        for row in rows:
            fields += [k for k in row if k not in fields]
        found = _lineage(rows)
        if found:
            sec["lineage"] = found
        masked = [
            {str(mask_value(str(f))): mask_value(r.get(f)) for f in fields}
            for r in rows
        ]
        sec.update(
            status=INCLUDED if rows else MISSING,
            fields=[str(mask_value(str(f))) for f in fields],
            rows=masked[:limit],
            row_count=len(rows),
            # every masked row, whatever ``limit`` is: the preview and the
            # approval read different row counts but must agree (#1624)
            rows_sha256=_digest(masked),
        )
    return out


_LINEAGE_KEYS = ("source", "as_of", "cache_state")
LINEAGE_ID_LEN = 16
_UUID = re.compile(
    r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$", re.IGNORECASE
)


def _digest(value: Any) -> str:
    text = json.dumps(value, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _generation_text(gid: Any) -> str:
    """Return a generation id as shown: opaque, never masked as an account.

    A canonical id is a UUID: shown whole (it carries no account digits). Any
    other id that masking would change is shown as a stable hash prefix, so
    two ids never collapse into one ``Account (****NNNN)``.
    """
    text = str(gid)
    if _UUID.match(text) or mask_value(text) == text:
        return text
    return "gen-" + hashlib.sha256(text.encode("utf-8")).hexdigest()[:16]


def _provenance(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [r["provenance"] for r in rows if isinstance(r.get("provenance"), dict)]


def _coverage_text(entry: Any) -> str:
    if not isinstance(entry, dict):
        return ""
    # each value masked on its own: a label's digits are never counted with
    # the generation numbers beside it
    parts = [f"{k}={mask_value(v)}" for k, v in sorted(entry.items()) if k != "account"]
    return f"{mask_value(str(entry.get('account', '')))} ({', '.join(parts)})"


def _lineage(rows: list[dict[str, Any]]) -> dict[str, str]:
    """Source, as-of, cache state and classification of canonical rows (#1573).

    Only rows stamped ``private_no_model`` (the canonical advisor readers)
    carry lineage: CSV-only rows that happen to have a ``source`` or ``as_of``
    field leave the section, preview and file exactly as before.
    """
    if not any(
        r.get(ai_privacy.CLASSIFICATION_KEY) == ai_privacy.PRIVATE_NO_MODEL
        for r in rows
    ):
        return {}
    out: dict[str, str] = {}
    for key in _LINEAGE_KEYS:
        values = sorted(
            {str(mask_value(r[key])) for r in rows if r.get(key) not in (None, "")}
        )
        if values:
            out[key] = ", ".join(values)
    found = _provenance(rows)
    ids = sorted(
        {_generation_text(g) for p in found for g in p.get("generation_ids") or ()}
    )
    if ids:
        out["generation_ids"] = ", ".join(ids)
    coverage = sorted(
        {
            _coverage_text(c)
            for p in found
            for c in p.get("coverage") or ()
            if _coverage_text(c)
        }
    )
    if coverage:
        out["coverage"] = "; ".join(coverage)
    out[ai_privacy.CLASSIFICATION_KEY] = ai_privacy.PRIVATE_NO_MODEL
    return out


def lineage_id(secs: list[dict[str, Any]]) -> str:
    """Hash of what an approval approves (#1624); ``""`` when no section has lineage.

    Covers, per section: its lineage (generation ids, as-of, coverage), its
    status, row count and a hash of every masked row. So a value that changed,
    or a section that became unavailable, changes the id.
    """
    if not any(s.get("lineage") for s in secs):
        return ""
    found = [
        (
            s.get("widget_id"),
            s.get("lineage") or {},
            s.get("status"),
            s.get("row_count"),
            s.get("rows_sha256", ""),
        )
        for s in secs
    ]
    return _digest(found)[:LINEAGE_ID_LEN]


def _lineage_text(sec: dict[str, Any]) -> str:
    return " · ".join(f"{k}: {v}" for k, v in sec.get("lineage", {}).items())


# -- report runs ----------------------------------------------------------------------
def run_info(target: SqlTarget, report_id: str) -> dict[str, Any] | None:
    """Return the recorded run ``report_id``; ``None`` when there is no such run."""
    if not REPORT_ID_RE.match(report_id or ""):
        return None
    found = target.read_rows(
        "SELECT report_id, report_type, view_id, household, as_of, "  # noqa: S608
        f"input_count, unresolved_count FROM {RUN_TABLE} WHERE report_id = %s",
        (report_id,),
    )
    if not found:
        return None
    rid, rtype, view, household, as_of, inputs, unresolved = found[0]
    return {
        "report_id": str(rid),
        "report_type": str(rtype),
        "view": str(view),
        "household": str(household or ""),
        "as_of": str(as_of)[:10],
        "inputs": int(inputs),
        "unresolved": int(unresolved),
    }


def title(run: dict[str, Any]) -> str:
    """Human title of a run: type, view label and as-of date."""
    spec = VIEWS.get(run["view"])
    kind = REPORT_TYPES.get(run["report_type"], run["report_type"])
    return f"{kind} · {spec.label if spec else run['view']} ({run['as_of']})"


def recipient(report_type: str) -> str:
    """Who the report type is for; ``unknown`` for a type not configured."""
    return RECIPIENTS.get(report_type, "unknown")


# -- preview --------------------------------------------------------------------------
def _cell(value: Any) -> str:
    if value is None:
        return "n/a"
    return str(value).replace("|", "\\|").replace("\r", " ").replace("\n", " ")


def preview_markdown(run: dict[str, Any], secs: list[dict[str, Any]]) -> str:
    """Markdown preview of what an export of ``run`` would contain and for whom."""
    lines = [
        f"#### Export preview · {run['report_id']}",
        f"**Report:** {_cell(title(run))} · **Recipient:** "
        f"{recipient(run['report_type'])} · **As of:** {run['as_of']}",
        f"**Inputs:** {run['inputs']} ({run['unresolved']} missing, unknown or "
        f"unavailable) · **Formats:** CSV or Markdown · **Kept:** "
        f"{RETENTION_DAYS} days after approval",
        "",
        "Preview only: values are read now from the advisor views, account "
        "numbers are masked and nothing is stored. The file is written once, "
        "when an export is approved.",
        "",
        "| Section | Status | Rows | Fields |",
        "|---|---|---|---|",
    ]
    for sec in secs:
        rows = "n/a" if sec["row_count"] is None else str(sec["row_count"])
        fields = ", ".join(sec["fields"]) or "n/a"
        lines.append(
            f"| {_cell(sec['name'])} | {sec['status']} | {rows} | {_cell(fields)} |"
        )
    for sec in secs:
        if sec["status"] != INCLUDED:
            continue
        lines += ["", f"##### {_cell(sec['name'])}"]
        if sec.get("lineage"):
            lines.append("Lineage: " + _cell(_lineage_text(sec)))
        lines.append("Fields: " + _cell(", ".join(sec["fields"])))
        lines += ["", "| " + " | ".join(_cell(f) for f in sec["fields"]) + " |"]
        lines.append("|" + "---|" * len(sec["fields"]))
        for row in sec["rows"][:PREVIEW_ROWS]:
            lines.append(
                "| " + " | ".join(_cell(row.get(f)) for f in sec["fields"]) + " |"
            )
        more = sec["row_count"] - min(len(sec["rows"]), PREVIEW_ROWS)
        if more > 0:
            lines.append(f"\n_{more} more rows in the export._")
    if any(sec.get("lineage") for sec in secs):
        lines += [
            "",
            f"**Lineage id:** {lineage_id(secs)} (approving this export needs "
            "this id; it changes when the canonical data changes)",
        ]
        # a section read from a private/no-model source: the whole preview is
        # classified (#1573; the agent drops text carrying the marker)
        lines.insert(0, ai_privacy.TEXT_MARKER)
    return "\n".join(lines)


# -- export files -----------------------------------------------------------------------
def exports_dir(store: EvidenceStore) -> Path:
    """``<evidence store>/exports`` (mode 700), created when missing."""
    path = Path(store.root) / EXPORTS_SUBDIR
    if path.is_symlink():
        raise ExportError(410, "export file is not available")
    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    return path


def export_path(store: EvidenceStore, sha: str, fmt: str) -> Path:
    """Return the file of an export; refuse anything but ``<sha256>.<format>``."""
    if not SHA_RE.match(sha or "") or fmt not in FORMATS:
        raise ExportError(410, "export file is not available")
    folder = exports_dir(store).resolve()
    path = folder / f"{sha}.{fmt}"
    if path.is_symlink() or path.resolve().parent != folder:
        raise ExportError(410, "export file is not available")
    return path


def _csv_text(value: Any) -> str:
    text = "" if value is None else str(value)
    if isinstance(value, (int, float, Decimal)) and not isinstance(value, bool):
        return text  # numbers (incl. negatives) are data, not formulas
    # Spreadsheet formula injection: a leading = + - @ TAB CR is made literal.
    return "'" + text if text[:1] in ("=", "+", "-", "@", "\t", "\r") else text


def render(fmt: str, meta: dict[str, str], secs: list[dict[str, Any]]) -> bytes:
    """Render the export file: CSV (section, row, field, value) or Markdown."""
    if fmt == "csv":
        buf = io.StringIO()
        out = csv.writer(buf, lineterminator="\n")
        out.writerow(["section", "row", "field", "value"])
        for key, value in meta.items():
            out.writerow(["_export", "", key, _csv_text(value)])
        for sec in secs:
            out.writerow([sec["widget_id"], "", "_status", sec["status"]])
            for key, value in sec.get("lineage", {}).items():
                out.writerow(
                    [sec["widget_id"], "", f"_lineage.{key}", _csv_text(value)]
                )
            for i, row in enumerate(sec["rows"]):
                for field in sec["fields"]:
                    out.writerow(
                        [sec["widget_id"], i, field, _csv_text(row.get(field))]
                    )
        return buf.getvalue().encode("utf-8")
    lines = [f"# {_cell(meta['title'])}", ""]
    lines += [f"- **{k}:** {_cell(v)}" for k, v in meta.items() if k != "title"]
    for sec in secs:
        lines += ["", f"## {_cell(sec['name'])}", "", f"Status: {sec['status']}"]
        if sec.get("lineage"):
            lines.append("Lineage: " + _cell(_lineage_text(sec)))
        if sec["status"] != INCLUDED:
            continue
        lines += ["", "| " + " | ".join(_cell(f) for f in sec["fields"]) + " |"]
        lines.append("|" + "---|" * len(sec["fields"]))
        lines += [
            "| " + " | ".join(_cell(r.get(f)) for f in sec["fields"]) + " |"
            for r in sec["rows"]
        ]
    return ("\n".join(lines) + "\n").encode("utf-8")


def _write_once(store: EvidenceStore, fmt: str, data: bytes) -> str:
    sha = hashlib.sha256(data).hexdigest()
    path = export_path(store, sha, fmt)
    tmp = path.parent / f".tmp-{secrets.token_hex(6)}"
    with open(tmp, "xb") as handle:
        handle.write(data)
    os.chmod(tmp, 0o600)
    os.replace(tmp, path)
    return sha


# -- queue and approval ---------------------------------------------------------------
def request_export(target: SqlTarget, report_id: str, fmt: str = "csv") -> str:
    """Queue an export of ``report_id`` as ``pending``; return its export id.

    An export of the same run and format that is still pending is returned
    instead of queueing a second one.
    """
    if fmt not in FORMATS:
        raise ExportError(422, "format must be csv or md")
    if run_info(target, report_id) is None:
        raise ExportError(404, "unknown report")
    conn = target.connect()
    try:
        cur = target.cursor(conn)
        cur.execute(
            f"SELECT export_id FROM {EXPORT_TABLE} WHERE report_id = %s "  # noqa: S608
            "AND export_format = %s AND state = %s",
            (report_id, fmt, PENDING),
        )
        found = cur.fetchall()
        if found:
            return str(found[0][0])
        export_id = f"EXP-{secrets.token_hex(8)}"
        cur.execute(
            f"INSERT INTO {EXPORT_TABLE} (export_id, report_id, export_format, "  # noqa: S608
            "state, requested_at) VALUES (%s, %s, %s, %s, %s)",
            (export_id, report_id, fmt, PENDING, _stamp(_now())),
        )
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()
    LOG.info("reports: export requested %s", export_id)
    return export_id


def queue_rows(target: SqlTarget, state: str = PENDING) -> list[dict[str, Any]]:
    """List the exports in ``state`` (default: pending), newest first."""
    if state not in STATES:
        raise ExportError(422, "unknown state")
    sql = (
        "SELECT e.export_id, e.report_id, e.export_format, e.state, "  # noqa: S608
        "e.requested_at, e.approved_at, e.approved_role, e.expires_at, "
        "r.report_type, r.view_id, r.as_of, r.input_count, r.unresolved_count "
        f"FROM {EXPORT_TABLE} e LEFT JOIN {RUN_TABLE} r "
        "ON r.report_id = e.report_id WHERE e.state = %s "
        "ORDER BY e.requested_at DESC"
    )
    try:
        found = target.read_rows(sql, (state,))
    except Exception as exc:  # pylint: disable=broad-except
        LOG.info("reports: export store unreadable (%s)", type(exc).__name__)
        return [
            {
                "export_id": "",
                "report_id": "",
                "title": "Export store unavailable",
                "recipient": "",
                "format": "",
                "requested": "",
                "unresolved": None,
                "approved": "",
                "role": "",
                "expires": "",
                "state": UNAVAILABLE,
            }
        ]
    out = []
    for eid, rid, fmt, st, req, appr, role, exp, rtype, view, as_of, n, bad in found:
        run = {
            "report_id": str(rid),
            "report_type": str(rtype or ""),
            "view": str(view or ""),
            "as_of": str(as_of or "")[:10],
        }
        out.append(
            {
                "export_id": str(eid),
                "report_id": str(rid),
                "title": title(run) if rtype else "Report run missing",
                "recipient": recipient(str(rtype or "")),
                "format": str(fmt),
                "requested": str(req)[:19],
                "unresolved": None if n is None else int(bad),
                "approved": str(appr or "")[:19],
                "role": str(role or ""),
                "expires": str(exp or "")[:19],
                "state": str(st),
            }
        )
    return out


def _export_row(target: SqlTarget, export_id: str) -> tuple | None:
    if not EXPORT_ID_RE.match(export_id or ""):
        raise ExportError(422, "invalid export id")
    found = target.read_rows(
        "SELECT report_id, export_format, state, file_sha256, "  # noqa: S608
        f"expires_at FROM {EXPORT_TABLE} WHERE export_id = %s",
        (export_id,),
    )
    return found[0] if found else None


def _update(target: SqlTarget, sql: str, params: tuple) -> int:
    conn = target.connect()
    try:
        cur = target.cursor(conn)
        cur.execute(sql, params)
        count = int(cur.rowcount)
        conn.commit()
        return count
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def approve_export(  # pylint: disable=too-many-arguments,too-many-positional-arguments
    store: EvidenceStore,
    target: SqlTarget,
    export_id: str,
    role: str,
    catalog: dict[str, dict[str, Any]],
    fetch: Fetch,
    approved_lineage: str = "",
) -> dict[str, Any]:
    """Approve ``export_id`` once (role and time) and write its file once.

    The sections are read BEFORE the one-time claim, and ``approved_lineage``
    must equal their :func:`lineage_id` (shown in the preview; ``""`` when no
    section carries canonical lineage). Any difference is 409 and the export
    stays pending: a value, a generation or a section's status changed after
    the preview, the preview was never seen, or an id is supplied for an
    export that has no lineage (or the canonical sections are now
    unavailable). The file is rendered from exactly the sections that were
    checked (#1624).
    """
    if role not in ROLES:
        raise ExportError(422, "role must be owner or advisor")
    row = _export_row(target, export_id)
    if row is None:
        raise ExportError(404, "unknown export")
    report_id, fmt = str(row[0]), str(row[1])
    if str(row[2]) != PENDING:
        raise ExportError(409, "export already decided: approval is one-time")
    run = run_info(target, report_id)
    if run is None:
        raise ExportError(404, "the report run of this export no longer exists")
    secs = sections(run, catalog, fetch)
    current = lineage_id(secs)
    if approved_lineage.strip() != current:
        LOG.info("reports: export %s lineage not approved", export_id)
        raise ExportError(
            409,
            "the canonical data differs from the approved preview: preview the "
            "report again and approve its lineage id",
        )
    now = _now()
    claimed = _update(
        target,
        f"UPDATE {EXPORT_TABLE} SET state = %s, approved_at = %s, "  # noqa: S608
        "approved_role = %s WHERE export_id = %s AND state = %s",
        (APPROVED, _stamp(now), role, export_id, PENDING),
    )
    if claimed != 1:
        raise ExportError(409, "export already decided: approval is one-time")
    expires = now + timedelta(days=RETENTION_DAYS)
    try:
        meta = {
            "title": title(run),
            "export_id": export_id,
            "report_id": report_id,
            "report_type": run["report_type"],
            "recipient": recipient(run["report_type"]),
            "as_of": run["as_of"],
            "approved_at": _stamp(now) + " UTC",
            "approved_role": role,
            "delete_after": _stamp(expires) + " UTC",
        }
        if current:
            meta["lineage_id"] = current
        sha = _write_once(store, fmt, render(fmt, meta, secs))
        _update(
            target,
            f"UPDATE {EXPORT_TABLE} SET file_sha256 = %s, expires_at = %s "  # noqa: S608
            "WHERE export_id = %s",
            (sha, _stamp(expires), export_id),
        )
    except Exception as exc:
        LOG.warning("reports: export %s failed (%s)", export_id, type(exc).__name__)
        _update(
            target,
            f"UPDATE {EXPORT_TABLE} SET state = %s WHERE export_id = %s",  # noqa: S608
            (FAILED, export_id),
        )
        raise ExportError(500, "export could not be written") from exc
    LOG.info("reports: export approved %s %s", export_id, sha)
    out: dict[str, Any] = {
        "export_id": export_id,
        "state": APPROVED,
        "role": role,
        "approved_at": _stamp(now),
        "expires_at": _stamp(expires),
        "sha256": sha,
    }
    if current:
        # what was approved: generation ids, as-of, coverage (no amounts)
        out["lineage_id"] = current
        out["lineage"] = {
            s["widget_id"]: s["lineage"] for s in secs if s.get("lineage")
        }
    return out


def download(
    store: EvidenceStore, target: SqlTarget, export_id: str
) -> tuple[bytes, str, str]:
    """Return ``(data, sha256, format)`` of an approved, unexpired export."""
    row = _export_row(target, export_id)
    if row is None:
        raise ExportError(404, "unknown export")
    _rid, fmt, state, sha, expires_at = (str(v or "") for v in row)
    if state == EXPIRED:
        raise ExportError(410, "export expired")
    if state != APPROVED or not sha:
        raise ExportError(409, "export is not approved")
    expires = _parse(expires_at)
    if expires is None or _now() >= expires:
        raise ExportError(410, "export expired")
    path = export_path(store, sha, fmt)
    try:
        data = path.read_bytes()
    except OSError as exc:
        raise ExportError(410, "export file is not available") from exc
    if hashlib.sha256(data).hexdigest() != sha:
        raise ExportError(410, "export file is not available")
    try:
        _update(
            target,
            f"INSERT INTO {DOWNLOAD_TABLE} (export_id, file_sha256, "  # noqa: S608
            "downloaded_at) VALUES (%s, %s, %s)",
            (export_id, sha, _stamp(_now())),
        )
    except Exception as exc:  # pylint: disable=broad-except
        LOG.warning("reports: download log unwritable (%s)", type(exc).__name__)
    LOG.info("reports: export download %s %s", export_id, sha)
    return data, sha, fmt


# -- retention ------------------------------------------------------------------------
def prune(
    store: EvidenceStore,
    target: SqlTarget | None = None,
    *,
    days: int = RETENTION_DAYS,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Delete export files older than ``days``; mark their exports expired.

    Only ``<sha256>.<format>`` files and stale temporary files directly in
    ``exports/`` are touched; anything else is counted as skipped.
    """
    counts: dict[str, Any] = {"deleted": 0, "kept": 0, "skipped": 0, "expired_rows": 0}
    folder = Path(store.root) / EXPORTS_SUBDIR
    if not folder.is_dir():
        return counts
    cutoff = time.time() - days * 86400
    gone: list[str] = []
    for path in sorted(folder.iterdir()):
        name = path.name
        if path.is_symlink() or not path.is_file():
            counts["skipped"] += 1
            continue
        if not (_EXPORT_FILE.match(name) or _TEMP_FILE.match(name)):
            counts["skipped"] += 1
            continue
        if path.stat().st_mtime >= cutoff:
            counts["kept"] += 1
            continue
        counts["deleted"] += 1
        if _EXPORT_FILE.match(name):
            gone.append(name.split(".", 1)[0])
        if not dry_run:
            os.chmod(path, 0o600)
            path.unlink()
    if target is not None and not dry_run:
        try:
            counts["expired_rows"] = _update(
                target,
                f"UPDATE {EXPORT_TABLE} SET state = %s "  # noqa: S608
                "WHERE state = %s AND expires_at <= %s",
                (EXPIRED, APPROVED, _stamp(_now())),
            )
            for sha in gone:
                counts["expired_rows"] += _update(
                    target,
                    f"UPDATE {EXPORT_TABLE} SET state = %s "  # noqa: S608
                    "WHERE state = %s AND file_sha256 = %s",
                    (EXPIRED, APPROVED, sha),
                )
        except Exception as exc:  # pylint: disable=broad-except
            LOG.warning("reports: export store unwritable (%s)", type(exc).__name__)
            counts["db"] = UNAVAILABLE
    LOG.info(
        "reports: prune %s %d export files, kept %d, skipped %d",
        "would delete" if dry_run else "deleted",
        counts["deleted"],
        counts["kept"],
        counts["skipped"],
    )
    return counts
