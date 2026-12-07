const assert = require('node:assert/strict');
const {readFileSync} = require('node:fs');
const {test} = require('node:test');
const vm = require('node:vm');

// The ranked view: it must ask the server for the ranking, keep the server's order
// instead of re-sorting by the day a job was found, and show the score with its
// reasons. Loaded the way test_job_actions_ui.cjs loads the jobs half of app.js.
function frontend(rows) {
  const elements = new Map(), calls = [];
  const element = selector => {
    if (!elements.has(selector)) elements.set(selector, {
      value: '', checked: false, hidden: false, textContent: '', innerHTML: '',
      addEventListener() {}, classList: {toggle() {}},
    });
    return elements.get(selector);
  };
  const context = vm.createContext({
    document: {querySelector: element, querySelectorAll: () => []},
    localStorage: {getItem() {return null;}}, console,
    alert: message => {throw new Error(message);},
    setTimeout: callback => callback && 1, clearTimeout() {},
    fetch: async path => {calls.push(path); return {json: async () => rows};},
  });
  vm.runInContext(readFileSync('jobFilter/static/app.js', 'utf8').split('// ---------------- applications ----------------')[0]
    + "\nlet screeningProvider='claude', screeningEnabled=true, applicationEngine='claude-chrome'; async function loadApps() {}", context);
  return {calls, element, run: code => vm.runInContext(code, context)};
}

const job = (id, score, title, first_seen, {eligible = 75, match = 80, resume = 'sde'} = {}) => ({
  id, first_seen, job: {title, company: 'Example ' + id, location: 'US', via: 'greenhouse'},
  review: {state: 'needs_review', automatic_state: 'needs_review', reasons: [], tags: {}, tag_overrides: {}, custom_tags: []},
  ranking: {score, eligible, match, resume, resume_why: 'Matches your SDE resume best (48 vs 31 for MLE)',
            per_resume: {sde: 48, mle: 31},
            eligible_parts: {visa: {points: 20, why: 'Sponsorship unknown'},
                             level: {points: 30, why: 'Titled for new grads, interns or level I'},
                             requirements: {points: 25, why: 'Nothing in the posting rules out a final-term new graduate'}},
            match_parts: {role: {points: 40, why: 'Software / ML / data role'},
                          stack: {points: 40, why: '48 resume terms in the posting'}},
            fresh: {points: 6, why: 'Posted this week'},
            parts: {'eligible.visa': {points: 20, why: 'Sponsorship unknown'}},
            reasons: ['Software / ML / data role']},
});

test('Top picks asks for the ranked list and keeps the server order', async () => {
  // Deliberately out of "found" order: an older job ranked first must stay first.
  const ui = frontend([job('a', 91, 'Software Engineer, New Grad', '2026-11-01T00:00:00Z'),
                       job('b', 40, 'Engineer I', '2026-11-30T00:00:00Z')]);
  ui.run("mode = 'top'");
  await ui.run('load()');
  assert.ok(ui.calls.some(c => c.includes('/api/jobs?top=1')), ui.calls.join());
  const html = ui.element('#list').innerHTML;
  assert.ok(html.indexOf('data-id="a"') < html.indexOf('data-id="b"'), 'the higher score comes first');
  assert.match(html, /Best matches/, 'one ranked group, not one group per day');
});

test('both scores are on the row, never blended into one', async () => {
  const ui = frontend([job('a', 91, 'Software Engineer, New Grad', '2026-11-01T00:00:00Z',
                           {eligible: 75, match: 95})]);
  await ui.run('load()');
  const html = ui.element('#list').innerHTML;
  assert.match(html, /badge score ok[^>]*>75</, 'eligibility is on the row');
  assert.match(html, /badge score ok[^>]*>95</, 'match is on the row');
  assert.doesNotMatch(html, />91</, 'the combined number orders the list but is not shown as a score');
  assert.match(html, /badge resume[^>]*>SDE</, 'and which resume to send');
  assert.match(html, /Eligible 75\/100/);
  assert.match(html, /Match 95\/100/);
  assert.match(html, /visa 20: Sponsorship unknown/, 'each part is named with its points');
  assert.match(html, /Matches your SDE resume best/);
});

test('a job you can get but would not enjoy is visibly that, not just "medium"', async () => {
  const ui = frontend([job('c', 55, 'Engineer I', '2026-11-30T00:00:00Z', {eligible: 80, match: 30})]);
  await ui.run('load()');
  const html = ui.element('#list').innerHTML;
  assert.match(html, /badge score ok[^>]*>80</, 'high eligibility stays green');
  assert.match(html, /badge score [^>]*>30</, 'low match is not dressed up');
  assert.doesNotMatch(html, /badge score (ok|warn)[^>]*>30</, '30 gets no green or amber');
});

test('the sort selector decides what the server ranks by', async () => {
  const ui = frontend([job('a', 70, 'Software Engineer', '2026-11-01T00:00:00Z')]);
  ui.element('#topSort').value = 'match';
  ui.run("mode = 'top'");
  await ui.run('load()');
  assert.ok(ui.calls.some(c => c.includes('top=1&sort=match')), ui.calls.join());
});
