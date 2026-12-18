# Project issue grouping and remaining-work insights

Applies to Claude Code, Copilot in VS Code, Copilot CLI, and other agents
creating, splitting, updating, or closing issues in `rashmijain02/OpenBB`.
Current tracking project: [Project 1](https://github.com/users/rashmijain02/projects/1).
This project reference overrides historical `prajoria` Project 4 references
for these operations; never modify the previous owner's project.

## Group by deliverable, not phase or ownership

- Every issue added to Project 1 must have exactly one primary
  `program:<kebab-case-workstream>` label. Reuse the existing program for
  the same deliverable; do not create a program for each task, phase,
  assignee, or small feature.
- Read the issue, its parent chain, and existing labels before assignment.
  Inherit the parent's program when splitting work, and apply it to all
  descendants, including completed issues. If ownership is genuinely
  ambiguous, ask the owner; do not guess or silently leave it ungrouped.
- Keep `area:*`, Phase, Lane, priority, and type metadata as complementary
  information. They do not replace the program label.
- Create a new program only for a distinct initiative with its own
  deliverable. A one-issue initiative stays in the small-work backlog;
  give it a separate chart when it becomes a meaningful multi-issue scope.

| Program label | Deliverable |
|---|---|
| `program:notebook-mcp-agent` | Notebook-equivalent MCP companion and qualification |
| `program:portfolio-workspace-ux` | Native Portfolio and TechTrade Workspace experience |
| `program:workspace-local-dev` | Local Workspace setup, developer tooling, and agent workflow |
| `program:kite-cached-provider` | Cached Indian-market Kite provider |

Other existing programs remain valid. Inspect the repository's label list
before creating a label; do not rename or merge unrelated programs.

## Avoid counting parents and children twice

- Add `tracking:container` to umbrella/program trackers, Epic containers,
  and any issue whose remaining delivery is represented by child issues.
  Apply it when the first child is created, including to Feature or Task
  parents. Keep the parent's program label.
- Execution issues without child scope are counted. An issue's type alone
  does not determine whether it is an execution issue.
- If a parent still has independent implementation work, represent that
  work as a child execution issue rather than counting both levels.
- Re-evaluate container metadata when restructuring an issue hierarchy.
  Do not remove it merely because children were closed.

## Maintain and verify Insights

- Each main workstream chart uses
  `is:issue label:program:<slug> -label:tracking:container`, historical
  Time on the X-axis, and count of Open issues on the Y-axis.
- Do not put `is:open`, `status:Todo`, or `status:"In Progress"` in a
  historical scope filter: current-state filtering drops completed work
  from the cohort and distorts past progress.
- Use a companion Open + Completed chart for scope changes when needed.
  Count charts measure issues, not effort or estimated completion dates.
  Do not call a native burn-up chart a burndown or invent an ideal line.
- Backfill completed members of the same workstream, not just open issues.
  Historical data starts when GitHub began tracking the project; issue
  migration or new labels cannot reconstruct missing prior history.
- After writes, read back labels, project membership, and chart settings.
  Check that each open item has one program and no execution chart counts
  a container. Report failed writes or ambiguous grouping explicitly.

```powershell
gh label list --repo rashmijain02/OpenBB --limit 250
gh issue create --repo rashmijain02/OpenBB --title "<title>" --body "<scope>" --label "program:<slug>"
gh project item-add 1 --owner rashmijain02 --url "<issue-url>"
gh issue edit <child-number> --repo rashmijain02/OpenBB --add-label "program:<slug>"
gh issue edit <parent-number> --repo rashmijain02/OpenBB --add-label "tracking:container"
gh issue view <number> --repo rashmijain02/OpenBB --json labels,state,url
```

This rule is guidance, not an automatic enforcement hook. Apply it before
declaring issue creation, splitting, or project bookkeeping complete.
