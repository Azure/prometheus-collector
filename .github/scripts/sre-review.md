# SRE hardening review

The SRE agent assigns one SME reviewer per same-repository `sre-agent/*` or `sre/*`
PR once its tests pass:

```bash
GITHUB_REPOSITORY=Azure/prometheus-collector node .github/scripts/sre-review.js --assign <pr> --apply
```

It prints the chosen reviewer (omit `--apply` to preview) and refuses until one Azure
Pipelines build for the PR's head commit has successful checks `Azure.prometheus-collector`,
`Azure.prometheus-collector (Deploy Deploy/Validate: AKS dev cluster)` (the deploy
TestKube depends on) and `Azure.prometheus-collector (Deploy Test: AKS testkube tests)`.
Only `sre-agent/*` CI builds produce all three (PR builds skip TestKube and only validate
the deploy, so they never qualify). Skipped, neutral, pending or missing runs don't count.
If head has no TestKube check, its parent X's checks are used only when head's message says
`This reverts commit X.` and head's tree equals X^'s tree, i.e. head undoes the agent's TEMP
pipeline commit. Head's own build and other checks must still pass. X may modify only
`.pipelines/azure-pipeline-build.yml` and `otelcollector/test/testkube/testkube-test-crs.yaml`.
Undoing these TEMP edits on X's files must give X^'s files back:
- a `# TEMP-E2E-VALIDATION: REVERT BEFORE MERGE` note line directly above a TEMP-edited line
  (trigger entry, `condition:`, `revision: $BRANCH_NAME` or `./testkube/run-testkube-workflow.sh \`);
- the PR branch added to the top-level `trigger:`;
- `"AKS"` → `"AKS" \` plus the PR branch (optionally with a trailing TEMP note);
- `revision: main` → `revision: $BRANCH_NAME` in the CRs file.
The `Deploy_AKS_Chart` and `Testkube` job `condition:` lines may differ only by adding
`eq(variables['Build.SourceBranchName'], '<branch>')`: off that branch, the new condition must
match the old one for every input. Any other change refuses.
API pages are requested as `repos/<owner>/<repo>/...&page=N`; the script doesn't follow
GitHub's `repositories/<id>` Link headers, which the agent's proxy rejects.
GitHub's native round robin was not enabled because it affects all team reviews.

The rotation order is the `reviewers` list in `sre-review.js`. Each PR gets the
roster entry after the roster member most recently requested on any agent PR
(wrapping, skipping the PR author). Requests to anyone outside the roster
(e.g. Copilot, teams) don't move the rotation. GitHub's review requests are the
only rotation state. Existing SME requests are preserved.

The hourly `SRE hardening review` workflow only sends the 24-hour review SLA ping.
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

Use `--apply` only when assignment or Teams posting is intended.
The script uses the authenticated `gh` CLI and Node's built-in APIs.
