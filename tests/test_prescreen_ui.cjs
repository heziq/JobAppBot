const assert = require('node:assert/strict');
const {readFileSync} = require('node:fs');
const {test} = require('node:test');
const vm = require('node:vm');

// The toolbar's two buttons, loaded the same way test_scan_ui.cjs loads the
// scan button: the section of app.js between its markers, in a VM with stubs.
function frontend({costPerJob = null, confirmAnswer = true} = {}) {
  const elements = new Map(), calls = [], timers = [], confirms = [];
  const $ = selector => {
    if (!elements.has(selector)) elements.set(selector, {disabled:false, hidden:true, textContent:'', title:'',
      classList:{toggle() {}}, addEventListener() {}});
    return elements.get(selector);
  };
  const context = vm.createContext({$, response:{running:false}, lastShown:[], prescreenRunning:false,
    screeningCostPerJob: costPerJob,
    AI_BATCH: 10,
    unscreenedIn: list => list.filter(r => !r.screening && !r.screening_running),
    nextForAI: list => list.filter(r => !r.screening && !r.screening_running)
      .slice().sort((a, b) => (b.ranking?.score || 0) - (a.ranking?.score || 0)).slice(0, 10),
    renderScreenNow() {},
    confirm: message => {confirms.push(message); return confirmAnswer;},
    setTimeout: (fn, ms) => {timers.push({fn, ms}); return timers.length;}, clearTimeout() {},
    api: async (path, body) => {calls.push({path, body}); return context.response;},
    load: async () => calls.push('jobs')});
  vm.runInContext(readFileSync('jobFilter/static/app.js', 'utf8')
    .split('// ---------------- pre-screen ----------------')[1]
    .split('function showTab(')[0]
    .replace(/\$\('#\w+'\)\.addEventListener[^\n]*\n/g, ''), context);
  return {context, calls, timers, confirms, $, run: code => vm.runInContext(code, context)};
}

test('pre-screen starts once, shows progress, and reloads the list when it finishes', async () => {
  const ui = frontend();
  ui.context.response = {running:true, total:12, done:0, message:'Reading 12 postings…'};
  await Promise.all([ui.run('startPrescreen()'), ui.run('startPrescreen()')]);
  assert.equal(ui.calls.filter(c => c.path === '/api/prescreen').length, 1);
  assert.equal(ui.$('#prescreenNow').disabled, true);
  assert.equal(ui.$('#prescreenSpinner').hidden, false);
  assert.equal(ui.$('#prescreenLabel').textContent, 'Reading postings…');
  assert.match(ui.$('#prescreenStatus').textContent, /12 postings/);

  ui.context.response = {running:false, counts:{blocked:3, clear:8, no_description:1, failed:0},
    blocked:[{company:'RTX', title:'Full Stack Software Engineer I', tag:'citizenship'}],
    message:'Pre-screen complete · 3 rejected from the posting text · 8 need screening · 1 unreadable'};
  await ui.run('refreshPrescreen()');
  assert.equal(ui.$('#prescreenNow').disabled, false);
  assert.equal(ui.$('#prescreenLabel').textContent, 'Pre-screen (free)');
  assert.match(ui.$('#prescreenStatus').textContent, /3 rejected/);
  assert.match(ui.$('#prescreenStatus').title, /RTX: Full Stack Software Engineer I — citizenship/);
  assert.ok(ui.calls.includes('jobs'), 'the jobs list is reloaded so the rejections show');
});

test('a failed start is reported instead of leaving the button spinning', async () => {
  const ui = frontend();
  ui.context.api = async () => { throw new Error('connection refused'); };
  await ui.run('startPrescreen()');
  assert.equal(ui.$('#prescreenNow').disabled, false);
  assert.equal(ui.$('#prescreenSpinner').hidden, true);
  assert.match(ui.$('#prescreenStatus').textContent, /connection refused/);
});

const scored = (id, score, extra = {}) => ({id, ranking: {score}, job: {company: 'Co ' + id, title: 'Engineer ' + id}, ...extra});

test('the AI button takes the ten highest-scoring unscreened jobs, best first', async () => {
  const ui = frontend({costPerJob: 0.16});
  // Twelve candidates in no particular order, plus two that must not be resent.
  ui.context.lastShown = [scored('low', 31), ...Array.from({length: 11}, (_, i) => scored('j' + i, 40 + i)),
                          scored('done', 99, {screening: {verdict: 'likely'}}),
                          scored('busy', 98, {screening_running: true})];
  ui.context.response = {started: 10};
  await ui.run('screenShown()');
  const call = ui.calls.find(c => c.path === '/api/screen-batch');
  assert.equal(call.body.job_ids.length, 10, 'one screenful, not the whole list');
  assert.equal(call.body.job_ids[0], 'j10', 'highest score first');
  assert.ok(!call.body.job_ids.includes('low'), 'the weakest is left for a later click');
  assert.ok(!call.body.job_ids.includes('done') && !call.body.job_ids.includes('busy'));
  assert.match(ui.confirms[0], /Send these 10 to AI screening/);
  assert.match(ui.confirms[0], /\$1\.60/, 'the paid button prices itself before spending');
  assert.match(ui.confirms[0], /50\s+Co j10/, 'each job is named with its score');
  assert.match(ui.confirms[0], /next 10/);
  assert.match(ui.$('#prescreenStatus').textContent, /Screening 10 jobs/);
});

test('a short list sends only what is there', async () => {
  const ui = frontend();
  ui.context.lastShown = [scored('a', 70), scored('b', 60)];
  ui.context.response = {started: 2};
  await ui.run('screenShown()');
  assert.deepEqual(ui.calls.find(c => c.path === '/api/screen-batch').body.job_ids, ['a', 'b']);
});

test('declining the confirmation spends nothing', async () => {
  const ui = frontend({confirmAnswer: false});
  ui.context.lastShown = [scored('a', 70)];
  await ui.run('screenShown()');
  assert.equal(ui.calls.length, 0);
});
