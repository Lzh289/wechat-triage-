/* Run with node --test tests/test_web.cjs. No browser or third-party packages required. */
const { test } = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');
const web = path.join(__dirname, '..', 'wechat_triage', 'web');
const common = fs.readFileSync(path.join(web, 'common.js'), 'utf8');
const setup = fs.readFileSync(path.join(web, 'setup.html'), 'utf8').match(/<script>([\s\S]*?)<\/script>/)[1];

function fixture() {
  const elements = new Map();
  let labelInputs = [];
  let assignmentInputs = [];
  function element(id) {
    if (!elements.has(id)) elements.set(id, {
      value: '', checked: false, dataset: {}, handlers: {},
      addEventListener(type, fn) { this.handlers[type] = fn; },
      set innerHTML(html) { this.html = html; },
      get innerHTML() { return this.html || ''; },
    });
    return elements.get(id);
  }
  const context = vm.createContext({
    document: {
      getElementById: element,
      querySelectorAll: selector => selector === '[data-lb]' ? labelInputs : assignmentInputs,
    },
    location: { search: '' }, URLSearchParams,
    setTimeout: () => 1, clearTimeout: () => {},
    // Leave boot pending; tests provide state and exercise the actual event handlers.
    fetch: () => new Promise(() => {}),
  });
  vm.runInContext(common + '\nplayIntro = () => {};\n' + setup, context);
  vm.runInContext(`
    state = {config: {default_label: '同事', sensitivity: 'balanced', labels: {},
      tiers: {p0: 80, p1: 60, p2: 40}}, known_sessions: [{username: 'a', name: '张三'}]};
    labelRows = [
      {name: '同事', base: 55, sla: 480, muted: false, spec: {notify: 'silent'}},
      {name: '朋友', base: 65, sla: 240, muted: false, spec: {notify: 'normal'}}
    ];
    assignments = {a: '同事'};
    wire();
  `, context);
  element('f-default-label').value = '同事';
  element('f-sensitivity').value = 'balanced';
  assignmentInputs = [{ value: '朋友', dataset: { assign: 'a' } }];
  return {
    context, element, run: code => vm.runInContext(code, context),
    assignments: assignmentInputs,
    setLabels: inputs => { labelInputs = inputs; },
    input: target => element('form').handlers.input({ target }),
    click: target => element('form').handlers.click({ target }),
  };
}

test('all served scripts parse', () => {
  new vm.Script(common);
  for (const file of ['index.html', 'setup.html']) {
    const html = fs.readFileSync(path.join(web, file), 'utf8');
    for (const script of html.matchAll(/<script>([\s\S]*?)<\/script>/g)) new vm.Script(script[1]);
  }
});

test('adding a label preserves newly selected assignments', () => {
  const f = fixture();
  f.input(f.assignments[0]);
  f.click({ id: 'btn-add-label', closest: () => null });
  assert.equal(f.run('assignments.a'), '朋友');
  assert.match(f.element('assign-rows').innerHTML, /<option selected>朋友<\/option>/);
});

test('renaming a label follows current assignment and default', () => {
  const f = fixture();
  f.assignments[0].value = '同事';
  const input = { value: '工作', dataset: { lb: 'name', i: '0' } };
  f.setLabels([input]);
  f.input(input);
  assert.equal(f.run('assignments.a'), '工作');
  assert.match(f.element('assign-rows').innerHTML, /<option selected>工作<\/option>/);
  assert.match(f.element('f-default-label').innerHTML, /<option selected>工作<\/option>/);
});

test('cleared assignments stay cleared and label metadata survives form collection', () => {
  const f = fixture();
  f.assignments[0].value = '';
  f.input(f.assignments[0]);
  f.click({ id: 'btn-add-label', closest: () => null });
  const cfg = JSON.parse(f.run('JSON.stringify(collectConfig())'));
  assert.deepEqual(cfg.assignments, {});
  assert.equal(cfg.labels['同事'].notify, 'silent');
  assert.equal(cfg.labels['朋友'].notify, 'normal');
  assert.equal(cfg.default_label, '同事');
});

test('preview submits complete replacement semantics', async () => {
  const f = fixture();
  f.run(`api = async (url, body) => { globalThis.sent = {url, body}; return {sessions: []}; };
         renderColumns = () => {};`);
  await f.run('doPreview()');
  assert.equal(f.run('sent.url'), '/api/preview');
  assert.equal(f.run('sent.body.replace'), true);
});

test('save submits complete replacement semantics', async () => {
  const f = fixture();
  f.run(`api = async (url, body) => { globalThis.sent = {url, body}; return state; };
         buildForm = () => {}; renderColumns = () => {}; toast = () => {};`);
  await f.element('btn-save').handlers.click();
  assert.equal(f.run('sent.url'), '/api/config');
  assert.equal(f.run('sent.body.replace'), true);
});

test('deleting a label keeps unrelated unsaved assignments', () => {
  const f = fixture();
  f.click({ closest: () => ({dataset: {delLabel: '0'}}) });
  assert.equal(f.run('assignments.a'), '朋友');
  const labels = JSON.parse(f.run('JSON.stringify(readLabels())'));
  assert.deepEqual(Object.keys(labels), ['朋友']);
  assert.match(f.element('assign-rows').innerHTML, /<option selected>朋友<\/option>/);
});

test('mutations fetch one shared token and attach it to every JSON request', async () => {
  const calls = [];
  const context = vm.createContext({ fetch: async (url, options) => {
    calls.push({url, options});
    return {ok: true, json: async () => url === '/api/token' ? {token: 'session-token'} : {ok: true}};
  }});
  vm.runInContext(common, context);
  await vm.runInContext(`Promise.all([api('/api/handle', {username:'a'}), api('/api/quit', {})])`, context);
  assert.equal(calls.filter(c => c.url === '/api/token').length, 1);
  for (const call of calls.filter(c => c.url !== '/api/token')) {
    assert.equal(call.options.headers['X-Triage-Token'], 'session-token');
    assert.equal(call.options.headers['Content-Type'], 'application/json');
    assert.equal(call.options.method, 'POST');
  }
});
