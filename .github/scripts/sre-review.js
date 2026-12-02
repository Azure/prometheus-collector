const {execFileSync} = require('node:child_process');

// Rotation order. The next reviewer follows the roster member last requested on any agent PR
// (non-roster requests like Copilot are ignored),
// so the Action and the SRE agent (via --assign) share one rotation without stored state.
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

// The build pipeline run must succeed on the exact head SHA; neutral/skipped runs (e.g. [skip ci],
// release pipelines) never count. sre-agent/* CI builds also deploy and run TestKube, which PR
// builds skip; once that job exists it must succeed, otherwise the PR build is the fallback.
async function ciPassed(api, sha) {
  const checks = await api('GET', `/commits/${sha}/check-runs?per_page=100`);
  const status = await api('GET', `/commits/${sha}/status`);
  const pipeline = name => checks.filter(check => check.name === name
    && check.app?.slug === 'azure-pipelines');
  const testkube = pipeline('Azure.prometheus-collector (Deploy Test: AKS testkube tests)');
  return pipeline('Azure.prometheus-collector').some(check => check.conclusion === 'success')
    && (!testkube.length || testkube.some(check => check.conclusion === 'success'))
    && checks.every(check => ['success', 'neutral', 'skipped'].includes(check.conclusion))
    && (!status.statuses.length || status.state === 'success');
}

// Agent entry point: request the next reviewer on one agent PR unless an SME is already requested.
async function assign({api, number, dryRun, log = console.log}) {
  const {prs, history} = await load(api);
  const pr = prs.find(pr => pr.number === number);
  if (!pr) throw new Error(`#${number} is not a same-repo sre-agent/* or sre/* PR`);
  const existing = pr.requested_reviewers.find(user => reviewers.includes(user.login));
  if (existing) return log(`#${number}: already assigned @${existing.login}`), existing.login;
  if (!await ciPassed(api, pr.head.sha)) {
    throw new Error(`#${number}: waiting for successful build and test checks on ${pr.head.sha}`);
  }
  const reviewer = chooseReviewer(history, pr.user.login);
  log(`#${number}: ${dryRun ? 'would request' : 'requesting'} review from @${reviewer}`);
  if (!dryRun) await api('POST', `/pulls/${number}/requested_reviewers`, {reviewers: [reviewer]});
  return reviewer;
}

async function run({api, notify, dryRun, now = Date.now(), log = console.log}) {
  // ponytail: serialize the hourly sweep; GitHub review requests are the rotation state.
  const {prs, history, timelines} = await load(api);
  for (const pr of prs.filter(pr => pr.state === 'open' && !pr.draft)
    .sort((a, b) => a.number - b.number)) {
    const reviews = await api('GET', `/pulls/${pr.number}/reviews?per_page=100`);
    if (reviews.some(review => humanReview(review) && review.user.login !== pr.user.login)) {
      log(`#${pr.number}: already reviewed`);
      continue;
    }
    if (!pr.requested_reviewers.some(user => reviewers.includes(user.login))) {
      if (!await ciPassed(api, pr.head.sha)) {
        log(`#${pr.number}: waiting for successful build and test checks`);
        continue;
      }
      const reviewer = chooseReviewer(history, pr.user.login);
      log(`#${pr.number}: ${dryRun ? 'would request' : 'requesting'} review from @${reviewer}`);
      if (!dryRun) await api('POST', `/pulls/${pr.number}/requested_reviewers`, {reviewers: [reviewer]});
      history.push({event: 'review_requested', created_at: new Date(now).toISOString(),
        requested_reviewer: {login: reviewer}});
      continue;
    }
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

async function main() {
  const repo = process.env.GITHUB_REPOSITORY;
  if (!/^[\w.-]+\/[\w.-]+$/.test(repo || '')) throw new Error('GITHUB_REPOSITORY is required');
  const api = async (method, path, body) => {
    const args = ['api', '--method', method, `repos/${repo}${path}`];
    if (body) args.push('--input', '-');
    else if (path.startsWith('/pulls?')) args.push('--paginate', '--jq',
      '[.[] | select(.head.ref | test("^(sre-agent|sre)/"))] | @json');
    else args.push('--paginate', '--slurp');
    const output = execFileSync('gh', args, {
      input: body ? JSON.stringify(body) : undefined, encoding: 'utf8',
    });
    if (path.startsWith('/pulls?')) return output.trim().split('\n').flatMap(line => JSON.parse(line));
    const result = JSON.parse(output);
    if (body) return result;
    if (path.includes('/check-runs?')) return result.flatMap(page => page.check_runs);
    return Array.isArray(result[0]) ? result.flat() : result[0];
  };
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

module.exports = {reviewers, chooseReviewer, overdue, message, run, assign};
if (require.main === module) main().catch(error => {
  console.error(error.message);
  process.exitCode = 1;
});
