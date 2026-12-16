"""Template layout fingerprint and retired-widget table (#1533).

python -m pytest deploy/docker/advisor-demo/tests/test_layout_manifest.py -q
"""

# ruff: noqa: S101, D103
# pylint: disable=missing-function-docstring,import-error
from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from advisor_demo import apps  # noqa: E402
from advisor_demo.widgets import REGISTRY  # noqa: E402

DOCKER_DIR = Path(__file__).resolve().parents[2]
_spec = importlib.util.spec_from_file_location(
    "seed_workspace_for_manifest", DOCKER_DIR / "seed_workspace.py"
)
seed = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(seed)


def test_committed_manifest_matches_the_templates():
    committed = json.loads(apps.LAYOUT_MANIFEST_PATH.read_text(encoding="utf-8"))
    assert committed == apps.layout_manifest(), (
        'regenerate: python -c "from advisor_demo import apps; '
        'apps.write_layout_manifest()" (from deploy/docker/advisor-demo)'
    )


def test_fingerprint_changes_when_a_widget_id_is_replaced_under_the_same_tabs():
    template = apps.build_apps()[1]  # Trading Intelligence
    widgets = apps.layout_manifest()["widgets"]
    before = apps.template_fingerprint(template, widgets)
    stale = json.loads(json.dumps(template))
    market = stale["tabs"]["ti-market"]["layout"]
    for item in market:
        if item["i"] == "fmp_cached_sector_performance_snapshot_fmp_cached_obb":
            item["i"] = "ti_mkt_heat"
    assert sorted(stale["tabs"]) == sorted(template["tabs"])
    assert apps.template_fingerprint(stale, widgets) != before


def test_fingerprint_covers_the_backend_of_each_widget():
    template = apps.build_apps()[0]
    widgets = dict(apps.layout_manifest()["widgets"])
    before = apps.template_fingerprint(template, widgets)
    widgets["adv_ov_kpis"] = apps.OWN_PREFIX  # the old mock backend
    assert apps.template_fingerprint(template, widgets) != before


def test_replaced_ids_are_retired_and_point_at_placed_widgets():
    placed = apps.placed_ids()
    assert apps.REPLACED, "the historical table is kept in the repo"
    for old, new in apps.REPLACED.items():
        assert old not in placed and old not in REGISTRY, old
        assert new is None or new in placed, (old, new)
    # The Market Overview cards observed as `unknown widget` on 2026-12-15.
    for old in ("ti_mkt_heat", "ti_mkt_breadth", "ti_mkt_regime"):
        assert apps.REPLACED[old] in apps.REAL, old


def test_manifest_prefixes_match_the_gateway_backends():
    gateway = {name: prefix for name, _p, _d, _t, prefix in seed.BACKENDS}
    assert gateway[seed.ADVISOR_BACKEND] == apps.OWN_PREFIX
    for backend, prefix in apps.BACKEND_PREFIX.items():
        assert gateway[backend] == prefix, backend
    widgets = apps.layout_manifest()["widgets"]
    assert set(widgets) == apps.placed_ids()
    for wid in apps.placed_mock_ids():
        assert widgets[wid] == apps.OWN_PREFIX, wid


def test_fnv1a_known_vectors():
    # FNV-1a 32-bit reference values; the overlay's appReuse.ts uses the same.
    assert apps.fnv1a32("") == "811c9dc5"
    assert apps.fnv1a32("a") == "e40c292c"
    assert apps.fnv1a32("foobar") == "bf9cf968"
