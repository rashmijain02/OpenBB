# Session log — 2026-11-03: workspace mapping and GitHub Project takeover

Handoff for resuming on another machine. Written by Claude Code at the end of a session. Nothing here
has been committed or pushed; commit this file (and push) if you want it on the other machine.

## State in one paragraph

The GitHub Project "Portfolio Intelligence Engine" was copied from `prajoria` (project #4) to
`rashmijain02` (project #1) with identical fields and views, linked to `rashmijain02/OpenBB`, and
populated with the **29 open items**. The **1,019 closed (Done) items are not yet migrated**. The choice
of how to migrate them is the one open decision.

## Work done

### 1. Folder-level `CLAUDE.md` files
- Created `CLAUDE.md` in the parent container folder (`git/`, not a git repo). It maps ~20 sibling repos
  (forks of vllm, llama.cpp, ollama, litellm, langchain, deepagents, hermes-agent, openclaw, OpenBB,
  claude-code source mirror; plus CLM, openjev, multi-lora and personal learning repos).
- **Now stale:** it lists `OpenBB` as a direct child. `OpenBB` moved into `OpenBBWorkspace/`
  (itself a non-repo container of ~28 repos with its own `CLAUDE.md`). Update that row.
- Notes recorded there: `multi-lora/external/` vendors `CLM`, `hermes-agent`, `hermes-webui` as
  submodules; `litellm` has untracked files that run Claude Code through a GitHub Copilot login
  (`claude-copilot`, proxy on loopback port 4000; credential files must never be printed or committed).

### 2. Status line
- Added `~/.claude/statusline-command.sh` and a `statusLine` entry in `~/.claude/settings.json`.
  Shows `<folder> (<branch>)`, branch omitted outside a git repo. No jq needed.
- Verified with correctly escaped JSON input. Not visually confirmed in the live UI. This is
  per-machine; repeat on the new machine (or copy the script and the settings entry).

### 3. GitHub Project takeover
- Source: `prajoria` user project #4, private, 1,048 items (1,019 Done, 27 Todo, 2 In Progress), all
  issues from `prajoria/OpenBB`. Readable with the `rashmijain02` login (access was granted mid-session;
  an earlier `gh project view` failed, GraphQL worked afterwards).
- Created: `rashmijain02` project **#1**, private, via `gh project copy 4 --source-owner prajoria
  --target-owner rashmijain02 --title "Portfolio Intelligence Engine"`.
  Board / Table / Roadmap views, fields (Status, Phase, Lane, Type, Start, End) and the 6 workflows match.
- Linked: `gh project link 1 --owner rashmijain02 --repo rashmijain02/OpenBB`.
- Populated: the 29 open items, each mapped old → new issue number with `docs/migration/prajoria-issue-map.json`
  (`open_old_to_new`), with Status / Phase / Lane / Type / Start / End copied. Examples: old #2195 → #210,
  old #2334 → #238. Old #2334 has no Phase in the source either.
- Verified: new project has 29 items, linked repo is `rashmijain02/OpenBB`; source project still has
  1,048 items (untouched; nothing was written to `prajoria/*`).
- Method: a throwaway Node script (no jq/python on the machine) read the source items through GraphQL,
  added each new issue with `addProjectV2ItemById`, and set fields with `updateProjectV2ItemFieldValue`.
  The scripts lived in the OS temp folder and are not saved; redo them from this description if needed.

## Open decision: the 1,019 closed items

They are closed issues in `prajoria/OpenBB` and were never re-created in the fork (the migration doc
says only open issues were). Options that were put to the user (no answer yet):
1. **Draft items** (recommended): one draft item per closed issue with title and Status/Phase/Lane/Type/dates.
   Keeps history and board counts, no link to any `prajoria` repo. About 1,000 API calls.
2. **Skip**: board holds only the 29 open items. The closed epic and phase items (M0, P0–P3, M4) are lost.
3. **Archived drafts**: like option 1 but archived so views show only open work.

Do not add `prajoria/OpenBB` issues directly as items. That ties the project to their repo and goes
against the independence rule in `OpenBBWorkspace/CLAUDE.md`.

## Constraints to remember
- Independence rule (`OpenBBWorkspace/CLAUDE.md`): never push, open a PR, or merge to `prajoria/*` or the
  upstream projects. Remote `upstream` is fetch-only in every clone. Pass `--repo rashmijain02/<repo>` to `gh`.
- `OpenBB`: live work is on branch `portfolio`; the current checkout is `chore/repoint-to-rashmijain02`.
  `portfolio` has a `CLAUDE.md` rule requiring a specific agent model; check it before delegating.
- GitHub Project #4 on `prajoria` is read-only for us. Do not modify it.
- Issue numbers in old docs, commits and `gh-NNNN` branch names are `prajoria/OpenBB` numbers.

## Resume checklist on the new machine
1. `gh auth status` should show `rashmijain02` with the `project` scope (`gh auth refresh -s project` if not).
2. Check the new project: `gh project view 1 --owner rashmijain02`, and `gh project item-list 1 --owner rashmijain02 --limit 100`.
3. Pull this file (commit and push it first from the old machine), then answer the closed-items decision.
4. Update the stale `OpenBB` row in the parent `CLAUDE.md`.
5. Reinstall the status line script if you want it there.
