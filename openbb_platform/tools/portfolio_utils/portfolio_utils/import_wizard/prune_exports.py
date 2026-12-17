"""Delete advisor report exports older than 30 days (#1516, AC-25 part b).

Exported files live under ``${IMPORT_WIZARD_EVIDENCE_DIR}/exports`` (on the
Docker host ``/mnt/data2/openbb-evidence/exports``) and are deleted 30 days
after approval; their export rows become ``expired`` so they can no longer be
downloaded. Run inside the import-wizard container (``remote.sh
prune-exports`` does that, and ``remote.sh`` installs a daily cron entry)::

    python -m portfolio_utils.import_wizard.prune_exports            # delete
    python -m portfolio_utils.import_wizard.prune_exports --dry-run  # count only

Prints counts only (deleted, kept, skipped, expired rows): never file
contents, names, accounts or credentials.
"""

# CLI: the printed counts are its output.
# ruff: noqa: T201

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

from ..snaptrade_cache.retention import is_brokerage_schema
from .app import build_target
from .report_exports import prune
from .store import EvidenceStore


def main(argv: list[str] | None = None) -> int:
    """CLI entry point: prune the exports of the configured evidence store."""
    parser = argparse.ArgumentParser(
        description="Delete report exports older than 30 days."
    )
    parser.add_argument("--dry-run", action="store_true", help="count, delete nothing")
    parser.add_argument(
        "--no-db", action="store_true", help="files only; leave export rows as they are"
    )
    args = parser.parse_args(argv)
    root = os.environ.get("IMPORT_WIZARD_EVIDENCE_DIR", "").strip()
    if not root:
        print("IMPORT_WIZARD_EVIDENCE_DIR is not set", file=sys.stderr)
        return 2
    target = None
    if not args.no_db:
        kind = os.environ.get("IMPORT_WIZARD_PUBLISH_TARGET", "").strip().lower()
        database = os.environ.get("IMPORT_WIZARD_MYSQL_DATABASE", "")
        if kind == "mysql" and is_brokerage_schema(database):
            # PRD 15.4 (#1554): durable brokerage schemas are never a prune
            # target. Refuse before any file or row is touched.
            print(
                "refusing: export pruning never targets a brokerage schema",
                file=sys.stderr,
            )
            return 2
        try:
            target = build_target(Path(root))
        except Exception as exc:  # pylint: disable=broad-except
            print(f"export store unavailable ({type(exc).__name__})", file=sys.stderr)
    counts = prune(EvidenceStore(root), target, dry_run=args.dry_run)
    print(json.dumps(counts, sort_keys=True))
    return 0


if __name__ == "__main__":
    sys.exit(main())
