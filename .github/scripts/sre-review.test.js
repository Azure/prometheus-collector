const assert = require('node:assert/strict');
const {test} = require('node:test');
const {reviewers, chooseReviewer, overdue, message, run, assign, ghApi} = require('./sre-review');

const now = Date.parse('2026-12-02T20:00:00Z');
const request = {
  event: 'review_requested', created_at: '2026-12-01T20:00:00Z',
  requested_reviewer: {login: reviewers[0]},
};
const pr = {
  number: 42, state: 'open', draft: false, labels: [],
  user: {login: 'agent'}, requested_reviewers: [{login: reviewers[0]}],
  head: {ref: 'sre-agent/hardening', sha: 'abc', repo: {full_name: 'Azure/prometheus-collector'}},
  base: {repo: {full_name: 'Azure/prometheus-collector'}},
  html_url: 'https://github.com/Azure/prometheus-collector/pull/42',
};
const review = {
  state: 'COMMENTED', user: {login: reviewers[0], type: 'User'},
  submitted_at: '2026-12-02T19:00:00Z',
};
const ci = {name: 'Azure.prometheus-collector', app: {slug: 'azure-pipelines'}, conclusion: 'success'};
const testkube = {...ci, name: 'Azure.prometheus-collector (Deploy Test: AKS testkube tests)'};
const deploy = {...ci, name: 'Azure.prometheus-collector (Deploy Deploy/Validate: AKS tests cluster)'};
const release = {name: 'prometheus-collector-release', app: {slug: 'azure-pipelines'},
  conclusion: 'neutral'};

test('round robin wraps, uses latest request, and excludes the author', () => {
  assert.equal(chooseReviewer([], reviewers[0]), reviewers[1]);
  assert.equal(chooseReviewer([request], 'agent'), reviewers[1]);
  assert.equal(chooseReviewer([{...request, requested_reviewer: {login: reviewers.at(-1)}}],
    'agent'), reviewers[0]);
  assert.equal(chooseReviewer([{...request, created_at: '2026-11-30T00:00:00Z',
    requested_reviewer: {login: reviewers[3]}}, request], 'agent'), reviewers[1]);
  assert.equal(chooseReviewer([{...request, id: 1},
    {...request, id: 2, requested_reviewer: {login: reviewers[3]}}], 'agent'), reviewers[4]);
  assert.equal(chooseReviewer([request, {...request, created_at: '2026-12-02T00:00:00Z',
    requested_reviewer: {login: 'Copilot'}}], 'agent'), reviewers[1]);
});

test('SLA uses assignment time and ignores drafts, prior reviews, bots, and authors', () => {
  assert.deepEqual(overdue(pr, [request], [], now - 1), []);
  assert.deepEqual(overdue(pr, [request], [], now), [reviewers[0]]);
  assert.deepEqual(overdue(pr, [], [], now), []);
  assert.deepEqual(overdue({...pr, draft: true}, [request], [], now), []);
  assert.deepEqual(overdue({...pr, labels: [{name: 'sre-review-sla-notified'}]},
    [request], [], now), []);
  assert.deepEqual(overdue(pr, [request], [review], now), []);
  assert.deepEqual(overdue(pr, [request], [{...review,
    submitted_at: '2026-12-01T19:00:00Z'}], now), [reviewers[0]]);
  assert.deepEqual(overdue(pr, [request], [{...review,
    user: {login: 'copilot', type: 'Bot'}}], now), [reviewers[0]]);
  assert.deepEqual(overdue(pr, [request], [{...review,
    user: {login: 'agent', type: 'User'}}], now), [reviewers[0]]);
  assert.match(message(pr, [reviewers[0]]), /Hardening PR #42.*24 hours/);
  assert.ok(message(pr, [reviewers[0]]).includes(pr.html_url));
});

test('agent assign shares the rotation, keeps an existing SME, and waits for CI', async () => {
  const writes = [];
  let checks = [ci, deploy, testkube, release];
  const prs = [pr, {...pr, number: 43, requested_reviewers: []}];
  const api = async (method, path, body) => method !== 'GET' ? (writes.push(body), {})
    : path.startsWith('/pulls?') ? prs : path.includes('/issues/42/') ? [request]
      : path.includes('/check-runs?') ? checks : path.endsWith('/status') ? {statuses: []}
        : path.startsWith('/git/commits/') ? {message: 'fix', parents: [{sha: 'p'}], tree: {sha: 't'}} : [];
  const log = () => {};
  assert.equal(await assign({api, number: 43, dryRun: false, log}), reviewers[1]);
  assert.deepEqual(writes, [{reviewers: [reviewers[1]]}]);
  checks = [{...ci, conclusion: 'skipped'}, release];
  await assert.rejects(assign({api, number: 43, dryRun: false, log}),
    /waiting for successful build and test checks/);
  assert.equal(writes.length, 1);
  for (checks of [[], [release], [{conclusion: 'failure'}], [{...ci, conclusion: 'neutral'}],
    [{...ci, conclusion: null}], [ci, {...release, conclusion: null}],
    [{...ci, app: {slug: 'github-actions'}}], [ci, {...testkube, conclusion: 'skipped'}],
    [ci, release], [ci, deploy], [ci, testkube], [ci, deploy, {...testkube, conclusion: 'failure'}]]) {
    await assert.rejects(assign({api, number: 43, dryRun: false, log}), /waiting/,
      JSON.stringify(checks));
  }
  checks = [ci, deploy, testkube, release];
  assert.equal(await assign({api, number: 43, dryRun: false, log}), reviewers[1]);
  assert.equal(writes.length, 2);
  assert.equal(await assign({api, number: 42, dryRun: false, log}), reviewers[0]);
  assert.equal(writes.length, 2);
  await assert.rejects(assign({api, number: 99, dryRun: true, log}), /not a same-repo/);
});

test('assign accepts a pure revert of the tested TEMP commit and refuses anything else', async () => {
  const tempPr = {...pr, number: 43, requested_reviewers: [], head: {...pr.head, sha: 'head'}};
  const revert = {message: 'Revert "TEMP: run TestKube"\n\nThis reverts commit x.',
    parents: [{sha: 'x'}], tree: {sha: 'base-tree'}};
  let commits, checks;
  const reset = () => {
    commits = {head: revert, x: {message: 'TEMP', parents: [{sha: 'base'}], tree: {sha: 'temp-tree'}},
      base: {message: 'fix', parents: [{sha: 'p'}], tree: {sha: 'base-tree'}}};
    checks = {head: [ci], x: [ci, deploy, testkube]};
  };
  const api = async (method, path) => method !== 'GET' ? {}
    : path.startsWith('/pulls?') ? [tempPr] : path.startsWith('/git/commits/') ? commits[path.slice(13)]
      : path.includes('/check-runs?') ? checks[path.split('/')[2]] : path.endsWith('/status')
        ? {statuses: []} : [];
  const log = () => {};
  reset();
  assert.equal(await assign({api, number: 43, dryRun: true, log}), reviewers[0]);
  for (const change of [
    () => { commits.head = {...revert, message: 'Revert "TEMP"\n\nThis reverts commit y.'}; },
    () => { commits.head = {...revert, message: 'Undo TEMP'}; },
    () => { commits.head = {...revert, tree: {sha: 'other-tree'}}; },
    () => { commits.head = {...revert, parents: [{sha: 'x'}, {sha: 'y'}]}; },
    () => { checks.x = [ci, deploy, {...testkube, conclusion: 'failure'}]; },
    () => { checks.x = [ci, deploy]; },
    () => { checks.head = [ci, {...testkube, conclusion: 'failure'}]; },
    () => { checks.head = [{...ci, conclusion: 'failure'}]; },
    () => { checks.head = [ci, {...release, conclusion: null}]; },
    () => { checks.head = []; },
  ]) {
    reset();
    change();
    await assert.rejects(assign({api, number: 43, dryRun: true, log}), /waiting/, change.toString());
  }
});

test('SLA sweep is read-only in dry run, never assigns, and deduplicates notifications', async () => {
  const writes = [], logs = [], notifications = [];
  let reviews = [], prs = [pr], delivered = true;
  const api = async (method, path, body) => {
    if (method !== 'GET') {
      writes.push({path, body});
      return {};
    }
    if (path.startsWith('/pulls?')) return prs;
    if (path.includes('/timeline?')) return [request];
    if (path.includes('/reviews?')) return reviews;
    throw new Error(`Unexpected API request: ${path}`);
  };
  const options = {api, now, log: text => logs.push(text),
    notify: async text => { notifications.push(text); return delivered; }};
  await run({...options, dryRun: true});
  assert.match(logs[0], /Would ping: Hardening PR #42/);
  assert.deepEqual(writes, []);
  assert.deepEqual(notifications, []);
  await run({...options, dryRun: false});
  assert.equal(notifications.length, 1);
  assert.deepEqual(writes.pop(), {path: '/issues/42/labels',
    body: {labels: ['sre-review-sla-notified']}});
  delivered = false;
  await run({...options, dryRun: false});
  assert.deepEqual(writes, []);
  reviews = [review];
  await run({...options, dryRun: false});
  assert.equal(notifications.length, 2);
  reviews = [];
  prs = [{...pr, requested_reviewers: []}, {...pr, head: {...pr.head, ref: 'feature/unrelated'}},
    {...pr, draft: true}, {...pr, head: {...pr.head, repo: {full_name: 'fork/collector'}}}];
  await run({...options, dryRun: false});
  assert.deepEqual(writes, []);
  assert.equal(notifications.length, 2);
});

test('gh wrapper pages by repo-name URL instead of following Link headers', async () => {
  const calls = [];
  const exec = (cmd, args) => {
    calls.push(args);
    const page = Number(args[3].match(/page=(\d+)$/)?.[1]);
    return JSON.stringify(args.includes('--jq') ? {n: page === 1 ? 100 : 1, items: [{page}]}
      : {check_runs: Array(page === 1 ? 100 : 2).fill({page})});
  };
  const api = ghApi('Azure/prometheus-collector', exec);
  assert.deepEqual(await api('GET', '/pulls?state=all&per_page=100'), [{page: 1}, {page: 2}]);
  assert.equal((await api('GET', '/commits/abc/check-runs?per_page=100')).length, 102);
  assert.ok(calls.every(args => !args.includes('--paginate')
    && args[3].startsWith('repos/Azure/prometheus-collector/')));
  assert.equal(calls[1][3], 'repos/Azure/prometheus-collector/pulls?state=all&per_page=100&page=2');
});