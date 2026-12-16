"""Reuse an app's dashboard instead of adding copies (Gitea openbb-feedback#2).

python -m pytest deploy/docker/tests/test_app_reuse.py -q
"""

# ruff: noqa: S101, D103
# pylint: disable=missing-function-docstring
from __future__ import annotations

import json
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

DOCKER_DIR = Path(__file__).resolve().parent.parent
PATCHES = DOCKER_DIR / "workspace-patches"
SUITE = PATCHES / "tests" / "appReuse.test.mjs"


def _node_strips_types() -> bool:
    node = shutil.which("node")
    if node is None:
        return False
    out = subprocess.run(  # noqa: S603
        [node, "--version"], capture_output=True, text=True, check=False
    ).stdout
    match = re.match(r"v(\d+)\.(\d+)", out.strip())
    return bool(match) and (int(match[1]), int(match[2])) >= (22, 18)


@pytest.mark.skipif(not _node_strips_types(), reason="needs node >= 22.18")
def test_app_reuse_node_suite():
    result = subprocess.run(  # noqa: S603
        ["node", "--test", "--test-timeout=30000", str(SUITE)],  # noqa: S607
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stdout[-3000:]
    assert "# fail 0" in result.stdout or "fail 0" in result.stdout


@pytest.mark.skipif(not _node_strips_types(), reason="needs node >= 22.18")
def test_overlay_fingerprint_matches_apps_py(tmp_path):
    """#1533: appReuse.ts and apps.py fingerprint the live templates alike."""
    sys.path.insert(0, str(DOCKER_DIR / "advisor-demo"))
    from advisor_demo import apps  # pylint: disable=import-outside-toplevel

    templates = tmp_path / "apps.json"
    templates.write_text(json.dumps(apps.build_apps()), encoding="utf-8")
    reuse = (PATCHES / "overlay" / "src" / "advisor" / "appReuse.ts").as_uri()
    manifest = PATCHES / "overlay" / "src" / "advisor" / "layoutManifest.json"
    script = (
        f"import {{ templateFingerprint }} from {json.dumps(reuse)};"
        "import { readFileSync } from 'node:fs';"
        "const [t, m] = process.argv.slice(1).map((p) => JSON.parse(readFileSync(p, 'utf8')));"
        "console.log(JSON.stringify(Object.fromEntries("
        "t.map((a) => [a.name, templateFingerprint(a, m)]))));"
    )
    argv = ["node", "--input-type=module", "-e", script, str(templates), str(manifest)]
    result = subprocess.run(  # noqa: S603
        argv,
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr[-2000:]
    assert json.loads(result.stdout) == apps.layout_manifest()["fingerprints"]


def test_apps_page_open_reuses_current_layout_dashboard():
    patch = (PATCHES / "0004-reuse-app-dashboard.patch").read_text(encoding="utf-8")
    assert '+import { reusableTemplateDashboard } from "~/advisor/appReuse";' in patch
    assert '+  if (dashboardBehavior === "auto") {' in patch
    assert (
        "+    const reuse = reusableTemplateDashboard(items as any, templateId, template);"
        in patch
    )
    apply_sh = (PATCHES / "apply.sh").read_text(encoding="utf-8")
    assert (
        'grep -q "reusableTemplateDashboard(items as any, templateId, template)"'
        " src/lib/utils/createTemplates.ts" in apply_sh
    )


def test_switcher_uses_reuse_rules_and_guards_double_clicks():
    switcher = (PATCHES / "overlay" / "src" / "advisor" / "AppSwitcher.tsx").read_text(
        encoding="utf-8"
    )
    compact = re.sub(r"\s+", "", switcher)
    assert (
        "switchTarget(items,name,found?.template,creating.current.has(name),manifest,)"
        in compact
    )
    # #1533: the widget-level status drives the migrate offer, behind a confirm.
    assert (
        "layoutStatus(items?.[dashboardId],currentFound.template,manifest)" in compact
    )
    # Review: only this deployment's origins, and rebound widgets join the
    # template's parameter groups.
    assert "{...MANIFEST,origins}" in compact
    assert "applyMigration(item.data.widgets,plan,build,context)" in compact
    assert "groups:item.data.groups" in compact
    assert "createSourceWidget(" in switcher
    assert "window.confirm(" in switcher
    assert 'import layoutManifest from "./layoutManifest.json";' in switcher
    assert ".finally(() => creating.current.delete(name))" in switcher
    # The helpers stay import-free so node can test them directly.
    reuse = (PATCHES / "overlay" / "src" / "advisor" / "appReuse.ts").read_text(
        encoding="utf-8"
    )
    assert not re.search(r"^import ", reuse, re.MULTILINE)


def test_seed_never_creates_dashboards():
    seed = (DOCKER_DIR / "seed_workspace.py").read_text(encoding="utf-8")
    # The only dashboard writes update existing dashboards: the URL migration,
    # and the widget-header refresh (PR #1491 F1); both post only `items`
    # built from the GET of owned dashboards. Widget migration (#1533) is
    # done only in the browser; the seed reports it.
    assert seed.count('_request("POST", url, api') == 2
    assert (
        seed.count('if items:\n        _request("POST", url, api, {"items": items})')
        == 2
    )
