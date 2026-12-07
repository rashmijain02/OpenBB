# Archived agent instructions

Moved here on 2026-11-20 by Dev Strategy v4 (decision D10, #1277). These files predate the
current workflow: they describe the `openbb_learning` branch era, beads, and older Copilot
instructions. Agents must not treat them as live rules.

| Path | Was |
|---|---|
| `rules/COLLABORATION_RULES.md` | `rules/COLLABORATION_RULES.md` |
| `rules/DOCUMENTATION_RULES.md` | `rules/DOCUMENTATION_RULES.md` (specs/designs split; superseded by `specs/gh-<NN>-<slug>/`) |
| `context/` | `context/` |
| `github-copilot/` | `.github/copilot/` |

Still live and not archived: `rules/DEVELOPMENT_RULES.md` and `rules/FINANCETOOLKIT_RULES.md`.
The current process is `docs/dev-strategy.md`; binding rules are in `CLAUDE.md`.

## Closed and abandoned programs (2026-12-06, #1530)

Moved here with `git mv` by the #1530 cleanup. They are history, not live guidance.

| Path | Was |
|---|---|
| `windows-service/` | `docs/operations/openbb-windows-service.md` and the `docs/superpowers/{specs,plans}/2026-09-06-openbb-windows-service-host-*` design (service scrapped 2026-11-27) |
| `beads/` | `docs/BD_MIGRATION_PLAN.md`, `docs/BEADS_HYGIENE.md` (Beads retired; GitHub Issues only) |
| `specs/gh-NNNN-*` | `specs/gh-{1267..1274,1291,1292}-*` (issues closed) |
| `planning/` | `docs/planning/{NEXT_STEPS,SPRINT_1_SPEC,PROGRESS}.md` (Sprint-1 era) |
| `handoff/` | `docs/handoff/2026-10-2{6,7}-*` (the October portfolio pause has ended) |
| `release-notes/` | `docs/release-notes/PORTFOLIO-INTEL-pi-rc-1.md` |
| `reports/` | one-off July 2026 audit outputs from `docs/reports/` |
| `design/` | `docs/design/1028-wave0-inventory-harness.md` |
| `pine/` | `docs/prompts/create-pine-script-project.md` (Pine abandoned 2026-11-28) |

## Retired tool specs (#1530)

| Path | Was |
|---|---|
| `portfolio_utils/portfolio_stats.md` | `openbb_platform/tools/portfolio_utils/docs_orig/specs/portfolio_stats.md` (script deleted; superseded by `pm/performance.py` and `pm/risk.py`) |
| `portfolio_utils/make_venv_portable.md` | `openbb_platform/tools/portfolio_utils/docs_orig/specs/make_venv_portable.md` (script deleted) |
