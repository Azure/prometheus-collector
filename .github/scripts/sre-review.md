# SRE hardening review

The hourly `SRE hardening review` workflow handles same-repository `sre-agent/*`
and `sre/*` PRs. Drafts aren't assigned, and neither are PRs until the
`Azure.prometheus-collector` Azure Pipelines run (build plus deploy/validate tests)
succeeds on the head commit. Skipped, neutral, pending or missing runs don't count.
`sre-agent/*` CI builds also deploy and run TestKube; when the
`Azure.prometheus-collector (Deploy Test: AKS testkube tests)` check exists on the
head commit it must succeed, otherwise the PR build (build plus Helm dry run) decides.
The rotation order is the `reviewers` list in `sre-review.js`.
GitHub's native round robin was not enabled because it affects all team reviews.

Each agent PR gets one reviewer: the roster entry after the roster member most
recently requested on any agent PR (wrapping, skipping the PR author). Requests to
anyone outside the roster (e.g. Copilot, teams) don't move the rotation. GitHub's review
requests are the only rotation state, so any assigner that follows this rule
advances the same rotation. Existing SME requests are preserved.

The SRE agent should assign after its tests pass with:

```bash
GITHUB_REPOSITORY=Azure/prometheus-collector node .github/scripts/sre-review.js --assign <pr> --apply
```

It prints the chosen reviewer (omit `--apply` to preview). If the agent does not
call it, the hourly sweep assigns once CI succeeds.
The first human submitted review (including comments or requested changes)
satisfies the initial-review SLA; this automation does not approve or merge.

Set repository Actions secret `SRE_REVIEW_TEAMS_WEBHOOK` to a Teams Workflows
webhook accepting an Adaptive Card message. The notification names GitHub logins,
not Teams @mentions; no GitHub-to-Entra identity mapping is configured.
Without the secret, overdue messages are logged but not posted.
Webhook failures fail the run without logging the secret URL.

After 24 hours from the individual review request, the next hourly sweep sends
one reminder and adds `sre-review-sla-notified` only after a successful post.
The workflow creates that label if absent. Removing it allows another
reminder. Posting and labeling are not atomic; if labeling fails,
a later run can repeat the reminder. GitHub schedule delays can delay reminders.

Manual workflow dispatch defaults to dry run. Local read-only preview:

```powershell
$env:GITHUB_REPOSITORY = 'Azure/prometheus-collector'
node .github\scripts\sre-review.js
node --test .github\scripts\sre-review.test.js
```

Use `--apply` only when assignment and Teams posting are intended.
The script uses the authenticated `gh` CLI and Node's built-in APIs.
