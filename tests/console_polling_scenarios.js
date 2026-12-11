const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');

const html = fs.readFileSync(process.argv[2], 'utf8');
const script = html.match(/<script>([\s\S]*?)<\/script>/)[1];
const events = new Map();
const timers = new Map();
const elements = new Map();
const requests = [];
let timerNumber = 0;
let status = {running: false, external: false, version: '1.3.5'};
let log = {revision: 'revision-1', file: 'run_old.log', lines: ['previous run\n'], console: []};
let pendingStatus;

function element() {
  return {
    style: {}, classList: {add() {}, toggle() {}},
    children: [], scrollHeight: 0, scrollTop: 0, clientHeight: 0,
    appendChild(child) { this.children.push(child); },
    replaceChildren(fragment) { this.children = fragment.children; },
  };
}

const document = {
  hidden: false,
  querySelectorAll() { return []; },
  getElementById(id) {
    if (!elements.has(id)) elements.set(id, element());
    return elements.get(id);
  },
  createElement: element,
  createDocumentFragment: element,
  addEventListener(name, callback) { events.set(name, callback); },
};

const browser = {
  document, AbortController,
  setTimeout(callback, delay) {
    timers.set(++timerNumber, {callback, delay});
    return timerNumber;
  },
  clearTimeout(id) { timers.delete(id); },
  async fetch(path) {
    requests.push(path);
    if (path === '/api/status' && pendingStatus) await pendingStatus;
    const unchanged = path.includes('after=' + log.revision);
    const response = path === '/api/status' ? status :
      (unchanged ? {revision: log.revision, unchanged: true} : log);
    return {async json() { return response; }};
  },
};

const settle = () => new Promise(resolve => setImmediate(resolve));

function onlyTimer(delay) {
  assert.equal(timers.size, 1);
  const [id, timer] = timers.entries().next().value;
  assert.equal(timer.delay, delay);
  return () => {
    timers.delete(id);
    return timer.callback();
  };
}

async function testConsole() {
  vm.runInNewContext(script, browser);
  await settle();
  assert.deepEqual(requests, ['/api/status', '/api/logs?n=260']);
  assert.equal(elements.get('logName').textContent, 'run_old.log');

  status = {...status, running: true};
  await onlyTimer(5000)();
  assert.equal(requests.at(-1), '/api/logs?n=260&after=revision-1');
  assert.equal(elements.get('logName').textContent, 'run_old.log');
  onlyTimer(1500);

  document.hidden = true;
  events.get('visibilitychange')();
  onlyTimer(15000);

  status = {...status, running: false, last_rc: 1};
  log = {...log, revision: 'revision-2', console: ['error: invalid configuration\n']};
  document.hidden = false;
  const count = requests.length;
  events.get('visibilitychange')();
  assert.equal(requests.length, count + 2);
  await settle();
  assert.equal(elements.get('logName').textContent, '启动输出');
  assert.equal(elements.get('logBody').children[0].children[1].textContent,
               'error: invalid configuration');
  onlyTimer(5000);

  let releaseStatus;
  pendingStatus = new Promise(resolve => { releaseStatus = resolve; });
  const pending = onlyTimer(5000)();
  await settle();
  document.hidden = true;
  events.get('visibilitychange')();
  document.hidden = false;
  const pendingCount = requests.length;
  events.get('visibilitychange')();
  assert.equal(requests.length, pendingCount);
  releaseStatus();
  pendingStatus = null;
  await pending;
  await onlyTimer(0)();
  assert.equal(requests.length, pendingCount + 2);
  onlyTimer(5000);
}

testConsole().catch(error => {
  console.error(error);
  process.exitCode = 1;
});
