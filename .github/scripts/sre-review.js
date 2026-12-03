const {execFileSync} = require('node:child_process');

// Rotation order. The SRE agent runs --assign once exact-head CI passes; the next reviewer follows
// the roster member last requested on any agent PR (non-roster requests like Copilot are ignored),
// so GitHub review requests are the only rotation state.
const reviewers = ['gracewehner', 'bragi92', 'rashmichandrashekar', 'suyadav1', 'zanejohnson-azure'];
const notifiedLabel = 'sre-review-sla-notified';
const isAgent = pr => /^(sre-agent|sre)\//.test(pr.head.ref)
  && pr.head.repo?.full_name === pr.base.repo.full_name;
const humanReview = review => review.user.type !== 'Bot'
  && ['APPROVED', 'CHANGES_REQUESTED', 'COMMENTED'].includes(review.state);

function chooseReviewer(history, author) {
  const last = history.filter(event => reviewers.includes(event.requested_reviewer?.login))
    .sort((a, b) => Date.parse(a.created_at) - Date.parse(b.created_at) || a.id - b.id).at(-1);
  const start = (reviewers.indexOf(last?.requested_reviewer.login) + 1) % reviewers.length;
  return [...reviewers.slice(start), ...reviewers.slice(0, start)].find(name => name !== author);
}

function overdue(pr, events, reviews, now) {
  if (pr.draft || pr.labels.some(label => label.name === notifiedLabel)) return [];
  return pr.requested_reviewers.filter(user => reviewers.includes(user.login)).flatMap(user => {
    const request = events.filter(event => event.event === 'review_requested'
      && event.requested_reviewer?.login === user.login).at(-1);
    if (!request || now - Date.parse(request.created_at) < 24 * 60 * 60 * 1000
      || reviews.some(review => humanReview(review) && review.user.login !== pr.user.login
        && Date.parse(review.submitted_at) >= Date.parse(request.created_at))) return [];
    return [user.login];
  });
}

function message(pr, names) {
  return `Hardening PR #${pr.number} is awaiting review more than 24 hours after assignment.\n`
    + `Reviewers: ${names.map(name => `@${name}`).join(', ')}\n${pr.html_url}`;
}

async function load(api) {
  const prs = (await api('GET', '/pulls?state=all&per_page=100')).filter(isAgent);
  const history = [];
  const timelines = new Map();
  for (const pr of prs) {
    const events = await api('GET', `/issues/${pr.number}/timeline?per_page=100`);
    timelines.set(pr.number, events);
    history.push(...events.filter(event => event.event === 'review_requested'));
  }
  return {prs, history, timelines};
}

// The sre-agent/* CI build must build, deploy to AKS and pass TestKube on the exact head SHA; PR
// builds skip deploy/TestKube so never qualify. Neutral/skipped runs (e.g. [skip ci], release
// pipelines) don't count as these required checks.
const requiredChecks = ['Azure.prometheus-collector',
  'Azure.prometheus-collector (Deploy Deploy/Validate: AKS tests cluster)',
  'Azure.prometheus-collector (Deploy Test: AKS testkube tests)'];
async function passed(api, sha, checks, names = requiredChecks) {
  const status = await api('GET', `/commits/${sha}/status`);
  return names.every(name => checks.some(check => check.name === name
    && check.app?.slug === 'azure-pipelines' && check.conclusion === 'success'))
    && checks.every(check => ['success', 'neutral', 'skipped'].includes(check.conclusion))
    && (!status.statuses.length || status.state === 'success');
}
const checkRuns = (api, sha) => api('GET', `/commits/${sha}/check-runs?per_page=100`);

// A TEMP commit may only make the skill's trigger/condition/test-pinning edits (see fcf67bb04).
// Anything else in X^..X could have changed what was tested and then been reverted, so refuse it.
const pipeline = '.pipelines/azure-pipeline-build.yml';
const crs = 'otelcollector/test/testkube/testkube-test-crs.yaml';
const note = /^\s*# TEMP-E2E-VALIDATION: REVERT BEFORE MERGE\b/;
const noteSuffix = String.raw`(?:\s+# TEMP-E2E-VALIDATION: REVERT BEFORE MERGE.*)?$`;
const gatedJobs = ['Deploy_AKS_Chart', 'Deploy_AKS_Chart_Test_Cluster', 'Testkube'];
function changeBlocks(patch) {
  const blocks = [];
  let old = 0, block = null;
  for (const line of patch.split('\n')) {
    const hunk = line.match(/^@@ -(\d+)/);
    if (hunk || line[0] === ' ') {
      block = null;
      old = hunk ? Number(hunk[1]) : old + 1;
    } else if (line[0] === '-' || line[0] === '+') {
      if (!block) blocks.push(block = {at: old, removed: [], added: []});
      line[0] === '-' ? (block.removed.push(line.slice(1)), old++) : block.added.push(line.slice(1));
    }
  }
  return blocks;
}
function tempEdit(file, {at, removed, added: raw}, oldLines, branch) {
  const added = raw.filter(line => !note.test(line));
  // A note after a `\` line would be joined into the shell command and cut it short.
  if (added.length < raw.length && /\\\s*$/.test(oldLines[at - 2] ?? '')) return false;
  if (!removed.length && !added.length) return true;
  if (file === crs) {
    return removed.length === added.length && removed.every((line, i) => {
      const indent = line.match(/^(\s*)revision: main$/)?.[1];
      return indent !== undefined && new RegExp(`^${indent}revision: \\$BRANCH_NAME${noteSuffix}`)
        .test(added[i]);
    });
  }
  const above = oldLines.slice(0, at - 1).reverse();
  if (!removed.length) {
    const end = above.findIndex(line => !/^\s*- /.test(line));
    return added.every(line => new RegExp(String.raw`^\s*- [\w./*-]+${noteSuffix}`).test(line))
      && /^\s*include:\s*$/.test(above[end]) && /^\s*branches:\s*$/.test(above[end + 1])
      && /^trigger:\s*$/.test(above[end + 2]);
  }
  const indent = removed[0].match(/^(\s*)/)[1];
  if (removed.length === 1 && added.length === 1 && removed[0].startsWith(`${indent}condition: `)) {
    const job = above.map(line => line.match(/^(\s*)- (?:deployment|job): (\S+)\s*$/)).find(Boolean);
    return Boolean(job) && gatedJobs.includes(job[2]) && indent.length === job[1].length + 2
      && added[0].startsWith(`${indent}condition: `);
  }
  return removed.length === 1 && added.length === 2 && removed[0] === `${indent}"AKS"`
    && added[0] === `${indent}"AKS" \\` && added[1] === `${indent}"${branch}"`
    && above.slice(0, 8).some(line => line.trim().startsWith('./testkube/run-testkube-workflow.sh'));
}
async function tempOnly(api, base, x, branch) {
  const {files} = await api('GET', `/compare/${base}...${x}`);
  if (!files.length) return false;
  for (const file of files) {
    if (![pipeline, crs].includes(file.filename) || file.status !== 'modified' || !file.patch) return false;
    const source = await api('GET', `/contents/${file.filename}?ref=${base}`);
    if (source.encoding !== 'base64') return false;
    const oldLines = Buffer.from(source.content, 'base64').toString('utf8').split(/\r?\n/);
    if (!changeBlocks(file.patch).every(block => tempEdit(file.filename, block, oldLines, branch))) {
      return false;
    }
  }
  return true;
}

async function ciPassed(api, sha, branch) {
  const checks = await checkRuns(api, sha);
  if (requiredChecks.slice(1).some(name => checks.some(check => check.name === name))) {
    return passed(api, sha, checks);
  }
  // The agent tests on a TEMP pipeline commit X, then reverts it. Head must still build cleanly;
  // X's deploy/TestKube count only when head reverts X and restores X^'s tree exactly.
  const head = await api('GET', `/git/commits/${sha}`);
  const x = head.parents[0]?.sha;
  if (head.parents.length !== 1 || !head.message.includes(`This reverts commit ${x}.`)) return false;
  const tested = await api('GET', `/git/commits/${x}`);
  if (tested.parents.length !== 1) return false;
  const base = await api('GET', `/git/commits/${tested.parents[0].sha}`);
  return base.tree.sha === head.tree.sha && await tempOnly(api, base.sha, x, branch)
    && await passed(api, sha, checks, requiredChecks.slice(0, 1))
    && passed(api, x, await checkRuns(api, x));
}

// Agent entry point: request the next reviewer on one agent PR unless an SME is already requested.
async function assign({api, number, dryRun, log = console.log}) {
  const {prs, history} = await load(api);
  const pr = prs.find(pr => pr.number === number);
  if (!pr) throw new Error(`#${number} is not a same-repo sre-agent/* or sre/* PR`);
  const existing = pr.requested_reviewers.find(user => reviewers.includes(user.login));
  if (existing) return log(`#${number}: already assigned @${existing.login}`), existing.login;
  if (!await ciPassed(api, pr.head.sha, pr.head.ref)) {
    throw new Error(`#${number}: waiting for successful build and test checks on ${pr.head.sha}`);
  }
  const reviewer = chooseReviewer(history, pr.user.login);
  log(`#${number}: ${dryRun ? 'would request' : 'requesting'} review from @${reviewer}`);
  if (!dryRun) await api('POST', `/pulls/${number}/requested_reviewers`, {reviewers: [reviewer]});
  return reviewer;
}

async function run({api, notify, dryRun, now = Date.now(), log = console.log}) {
  // SLA sweep only; the SRE agent assigns reviewers via --assign.
  const {prs, timelines} = await load(api);
  for (const pr of prs.filter(pr => pr.state === 'open' && !pr.draft)
    .sort((a, b) => a.number - b.number)) {
    const reviews = await api('GET', `/pulls/${pr.number}/reviews?per_page=100`);
    const names = overdue(pr, timelines.get(pr.number), reviews, now);
    if (!names.length) {
      log(`#${pr.number}: no overdue review`);
      continue;
    }
    const text = message(pr, names);
    log(`${dryRun ? 'Would ping' : 'Overdue'}: ${text}`);
    if (!dryRun && await notify(text)) {
      await api('POST', `/issues/${pr.number}/labels`, {labels: [notifiedLabel]});
    }
  }
}

// Pages by repo-name URL with &page=N: gh --paginate follows Link headers pointing at
// repositories/<id>/... URLs, which the SRE agent's proxy rejects with 401.
function ghApi(repo, exec = execFileSync) {
  return async (method, path, body) => {
    const call = (url, jq) => JSON.parse(exec('gh', ['api', '--method', method, `repos/${repo}${url}`,
      ...(body ? ['--input', '-'] : []), ...(jq ? ['--jq', jq] : [])],
    {input: body ? JSON.stringify(body) : undefined, encoding: 'utf8', maxBuffer: 1 << 28}));
    if (body || !path.includes('per_page=')) return call(path);
    const items = [];
    for (let page = 1; ; page++) {
      const data = call(`${path}&page=${page}`, path.startsWith('/pulls?')
        ? '{n: length, items: [.[] | select(.head.ref | test("^(sre-agent|sre)/"))]}' : undefined);
      const list = data.items ?? data.check_runs ?? data;
      items.push(...list);
      if ((data.n ?? list.length) < 100) return items;
    }
  };
}

async function main() {
  const repo = process.env.GITHUB_REPOSITORY;
  if (!/^[\w.-]+\/[\w.-]+$/.test(repo || '')) throw new Error('GITHUB_REPOSITORY is required');
  const api = ghApi(repo);
  const dryRun = !process.argv.includes('--apply');
  const assignIndex = process.argv.indexOf('--assign');
  if (assignIndex > -1) {
    const number = Number(process.argv[assignIndex + 1]);
    if (!Number.isInteger(number) || number < 1) throw new Error('--assign requires a PR number');
    return assign({api, number, dryRun});
  }
  await run({api, dryRun, notify: async text => {
    const webhook = process.env.SRE_REVIEW_TEAMS_WEBHOOK;
    if (!webhook) {
      console.log('Teams webhook not configured; skipping notification.');
      return false;
    }
    const labels = await api('GET', '/labels?per_page=100');
    if (!labels.some(label => label.name === notifiedLabel)) {
      await api('POST', '/labels', {name: notifiedLabel, color: 'fbca04',
        description: 'Initial hardening review SLA reminder delivered to Teams'});
    }
    let response;
    try {
      response = await fetch(webhook, {
        method: 'POST', headers: {'Content-Type': 'application/json'},
        body: JSON.stringify({type: 'message', attachments: [{
          contentType: 'application/vnd.microsoft.card.adaptive', contentUrl: null,
          content: {type: 'AdaptiveCard', version: '1.2',
            $schema: 'http://adaptivecards.io/schemas/adaptive-card.json',
            body: [{type: 'TextBlock', text, wrap: true}]},
        }]}),
        signal: AbortSignal.timeout(30000),
      });
    } catch {
      throw new Error('Teams webhook request failed; URL omitted to protect the secret');
    }
    if (!response.ok) throw new Error(`Teams webhook returned HTTP ${response.status}`);
    return true;
  }});
}

module.exports = {reviewers, chooseReviewer, overdue, message, run, assign, ghApi};
if (require.main === module) main().catch(error => {
  console.error(error.message);
  process.exitCode = 1;
});
