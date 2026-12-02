# SRE hardening review

The hourly `SRE hardening review` workflow handles same-repository `sre-agent/*`
and `sre/*` PRs. Drafts and PRs without successful CI are not newly assigned.
The reviewer roster in `sre-review.js` mirrors CODEOWNERS'
`Azure/prometheus-collector-devs` (check with
`gh api orgs/Azure/teams/prometheus-collector-devs/members --jq '.[].login'`);
update it when team membership changes.
GitHub's native round robin was not enabled because it affects all team reviews.

One reviewer is requested in round-robin order after the last individual request
on an agent PR, excluding the PR author. Existing SME requests are preserved.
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
