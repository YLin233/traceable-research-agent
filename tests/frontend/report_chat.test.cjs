// Exercise the real legacy frontend with an in-memory DOM and WebSocket.
// Run: node --test tests/frontend/report_chat.test.cjs
const assert = require('node:assert/strict');
const { readFileSync } = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');
const { test } = require('node:test');

function frontend(reportType = 'research_report', apiBaseUrl = '', pageUrl = 'http://localhost:8000/', state = {}) {
  const store = state.store || new Map();
  const storage = state.storage || new Map();
  const requests = [];
  const elements = new Map();
  class Element {
    constructor() {
      this.style = {};
      this.dataset = {};
      this.listeners = {};
      this.children = [];
      this.value = '';
      this.textContent = '';
      this.className = '';
      this.classList = { add() {}, remove() {}, contains() { return false; } };
    }
    set innerHTML(value) { this.html = value; this.textContent = value; this.children = []; }
    get innerHTML() { return this.html || ''; }
    addEventListener(type, listener) { (this.listeners[type] ||= new Set()).add(listener); }
    dispatch(type, event) { return Promise.all([...this.listeners[type] || []].map(fn => fn(event))); }
    appendChild(child) { this.children.push(child); child.parent = this; }
    remove() { if (this.parent) this.parent.children = this.parent.children.filter(c => c !== this); }
    querySelectorAll(selector) {
      if (selector !== 'img[src], a[href]') return [];
      // Minimal DOM adapter for output-image/attachment URL integration tests.
      return [...this.innerHTML.matchAll(/<(img|a)\b[^>]*?\b(src|href)="([^"]*)"[^>]*>/gi)].map(match => ({
        tagName: match[1].toUpperCase(),
        getAttribute: () => match[3],
        setAttribute: (name, value) => {
          this.html = this.html.replace(match[0], match[0].replace(`${name}="${match[3]}"`, `${name}="${value}"`));
        },
      }));
    }
    querySelector() { return new Element(); }
    setAttribute(name, value) { this[name] = value; }
    removeAttribute() {}
    scrollIntoView() {}
  }
  const get = id => {
    if (id === 'voiceInputBtn') return null;
    if (!elements.has(id)) elements.set(id, new Element());
    return elements.get(id);
  };
  const selectors = new Map([
    ['select[name="report_type"]', { value: reportType }],
    ['select[name="report_source"]', { value: 'web' }],
    ['select[name="tone"]', { value: 'Objective' }],
    ['input[name="agent"]:checked', { value: 'Auto Agent' }],
    ['input[name="query_domains"]', { value: '' }],
  ]);
  const timers = [];
  class Socket {
    static OPEN = 1;
    static CLOSED = 3;
    static CLOSING = 2;
    static instances = [];
    constructor(url) { this.url = url; this.readyState = 0; this.sent = []; Socket.instances.push(this); }
    open() { this.readyState = Socket.OPEN; this.onopen?.({}); }
    close() { this.readyState = Socket.CLOSED; this.onclose?.({}); }
    send(message) { this.sent.push(message); }
    receive(data) { return this.onmessage?.({ data: JSON.stringify(data) }); }
  }
  const document = {
    getElementById: get,
    querySelector: selector => selectors.get(selector) || get(selector),
    querySelectorAll: () => [],
    createElement: () => new Element(),
    cookie: state.cookie || '',
  };
  const context = vm.createContext({
    document,
    window: { location: new URL(pageUrl), GPTR_CONFIG: { apiBaseUrl }, addEventListener() {} },
    URL,
    WebSocket: Socket,
    DOMPurify: { sanitize: html => html },
    showdown: { Converter: class { setOption() {} makeHtml(markdown) { return markdown; } } },
    console: { log() {}, warn() {}, error() {}, debug() {}, info() {} },
    localStorage: { getItem: key => storage.get(key) || null, setItem: (key, value) => storage.set(key, value) },
    fetch: async (url, options = {}) => {
      requests.push({ url, ...options });
      const parsed = new URL(url);
      const pathname = parsed.pathname;
      const id = decodeURIComponent(pathname.split('/').at(-1));
      let body;
      let status = 200;
      if (options.method === 'POST' && pathname.endsWith('/api/reports')) {
        if (state.failSave) return { ok: false, status: 500 };
        body = JSON.parse(options.body);
        store.set(body.id, body);
        body = { success: true, id: body.id };
      } else if (pathname.endsWith('/api/reports')) {
        body = { reports: [...store.values()] };
      } else if (pathname.includes('/api/reports/')) {
        status = store.has(id) ? 200 : 404;
        body = { report: store.get(id) };
      } else if (pathname.startsWith('/outputs/')) {
        body = state.artifacts?.get(pathname);
        status = body === undefined ? 404 : 200;
      } else { status = 404; }
      return { ok: status === 200, status, json: async () => body, text: async () => body };
    },
    setTimeout: (fn, delay) => { const timer = { fn, delay }; timers.push(timer); return timer; },
    clearTimeout: timer => { if (timer) timer.cancelled = true; },
  });
  const source = readFileSync(path.join(__dirname, '../../frontend/scripts.js'), 'utf8');
  vm.runInContext(source, context);
  const app = vm.runInContext('GPTResearcher', context);
  get('task').value = 'Battery research';
  const start = () => { app.startResearch(); const socket = Socket.instances.at(-1); socket.open(); return socket; };
  const finish = async (socket, chunks) => {
    for (const output of chunks) await socket.receive({ type: 'report', output });
    await socket.receive({ type: 'path', output: { md: '/outputs/report.md' } });
  };
  const ask = question => { get('chatInput').value = question; return app.sendChatMessage(); };
  const chats = socket => socket.sent.filter(x => x.startsWith('chat ')).map(x => JSON.parse(x.slice(5)));
  const openHistory = index => get('historyEntries').children[index].dispatch('click', {});
  return { app, get, start, finish, ask, chats, timers, Socket, store, storage, requests, openHistory };
}

for (const type of ['research_report', 'detailed_report']) {
  test(`${type}: completed report and earlier turns reach the next chat request`, async () => {
    const ui = frontend(type);
    const socket = ui.start();
    const report = '## Findings\nThe price is $400. [Source](https://example.com)\n';
    await ui.finish(socket, [report.slice(0, 18), report.slice(18)]);
    await ui.ask('What is the price?');
    assert.equal(ui.chats(socket)[0].report, report);
    assert.deepEqual(ui.chats(socket)[0].messages.map(({role, content}) => ({role, content})), [{ role: 'user', content: 'What is the price?' }]);
    await socket.receive({ type: 'chat', content: 'The report says $400.' });
    await ui.ask('Convert that to cents.');
    assert.deepEqual(ui.chats(socket)[1].messages.map(({role, content}) => ({role, content})), [
      { role: 'user', content: 'What is the price?' },
      { role: 'assistant', content: 'The report says $400.' },
      { role: 'user', content: 'Convert that to cents.' },
    ]);
    assert.equal(ui.chats(socket)[1].report, report);
  });
}

test('a second research starts normally and isolates report and conversation', async () => {
  const ui = frontend();
  const first = ui.start();
  await ui.finish(first, ['First private report.']);
  await ui.ask('First question');
  await first.receive({ type: 'chat', content: 'First answer' });
  const second = ui.start();
  assert.equal(second.sent.filter(x => x.startsWith('start ')).length, 1);
  first.receive({ type: 'report', output: 'Stale report chunk.' });
  await ui.finish(second, ['Second report.']);
  // initChat has now run twice. Enter must still send only once.
  ui.get('chatInput').value = 'Second question';
  await ui.get('chatInput').dispatch('keydown', { key: 'Enter', preventDefault() {} });
  assert.equal(ui.chats(second).length, 1);
  assert.equal(ui.chats(second)[0].report, 'Second report.');
  assert.deepEqual(ui.chats(second)[0].messages.map(({role, content}) => ({role, content})), [{ role: 'user', content: 'Second question' }]);
});

test('chat reconnection preserves context without starting another research', async () => {
  const ui = frontend();
  const first = ui.start();
  await ui.finish(first, ['Existing report.']);
  first.close();
  await ui.ask('Summarize this report.');
  ui.timers.find(t => !t.cancelled && t.delay === 2000).fn();
  const second = ui.Socket.instances.at(-1);
  second.open();
  ui.timers.find(t => !t.cancelled && t.delay === 1000).fn();
  assert.equal(second.sent.some(x => x.startsWith('start ')), false);
  assert.equal(ui.chats(second)[0].report, 'Existing report.');
  assert.equal(ui.chats(second)[0].messages[0].content, 'Summarize this report.');
});

test('empty report does not silently start context-free chat', () => {
  const ui = frontend();
  ui.ask('What did the report say?');
  assert.equal(ui.Socket.instances.length, 0);
  assert.equal(ui.get('chatInput').value, 'What did the report say?');
});

test('IME confirmation Enter does not send a partial Chinese question', async () => {
  const ui = frontend();
  const socket = ui.start();
  await ui.finish(socket, ['Report.']);
  ui.get('chatInput').value = '研究结论';
  ui.get('chatInput').dispatch('keydown', { key: 'Enter', isComposing: true, preventDefault() {} });
  assert.equal(ui.chats(socket).length, 0);
});

test('separate frontend sends research/chat to the configured backend and downloads from it', async () => {
  const ui = frontend('research_report', 'http://127.0.0.1:8000', 'http://127.0.0.1:3000/');
  const socket = ui.start();
  assert.equal(socket.url, 'ws://127.0.0.1:8000/ws');
  await ui.finish(socket, ['A report with context.']);
  assert.equal(ui.get('downloadLinkMd').href, 'http://127.0.0.1:8000/outputs/report.md');
  await ui.ask('Summarize the findings.');
  assert.equal(ui.chats(socket)[0].report, 'A report with context.');
});

test('HTTPS backend with a path prefix uses WSS and keeps the prefix on download links', async () => {
  const ui = frontend('research_report', 'https://api.example.com/research/', 'https://ui.example.com/index.html');
  const socket = ui.start();
  assert.equal(socket.url, 'wss://api.example.com/research/ws');
  await ui.finish(socket, ['Report.']);
  assert.equal(ui.get('downloadLinkMd').href, 'https://api.example.com/research/outputs/report.md');
});

test('same-origin mode works when index.html is opened by its filename', () => {
  const ui = frontend('research_report', '', 'http://localhost:8000/site/index.html');
  assert.equal(ui.start().url, 'ws://localhost:8000/ws');
});

test('report images and attachments use the API service while external sources stay unchanged', async () => {
  const ui = frontend('research_report', 'http://127.0.0.1:8000', 'http://127.0.0.1:3000/');
  const socket = ui.start();
  await ui.finish(socket, ['<img src="/outputs/figure.png"><a href="outputs/data.csv">Data</a><a href="https://example.com/source">Source</a>']);
  const rendered = ui.get('reportContainer').innerHTML;
  assert.ok(rendered.includes('src="http://127.0.0.1:8000/outputs/figure.png"'));
  assert.ok(rendered.includes('href="http://127.0.0.1:8000/outputs/data.csv"'));
  assert.ok(rendered.includes('href="https://example.com/source"'));
});

test('refresh restores server report, progress and chat, then follow-up uses that session', async () => {
  const ui = frontend();
  const socket = ui.start();
  await socket.receive({ type: 'logs', output: 'Found three sources.' });
  await ui.finish(socket, ['## Persisted report\nResult is 42.']);
  await ui.ask('What was the result?');
  const id = ui.chats(socket)[0].research_id;
  const history = [
    { role: 'user', content: 'What was the result?' },
    { role: 'assistant', content: '42.' },
  ];
  ui.store.get(id).chatMessages = history;
  await socket.receive({ type: 'chat', content: '42.', research_id: id, chatMessages: history });
  // Empty browser storage: proves the backend alone can restore the session.
  const fresh = frontend('research_report', '', 'http://localhost:8000/', { store: ui.store });
  await fresh.app.refreshHistory();
  await fresh.openHistory(0);
  assert.ok(fresh.get('reportContainer').innerHTML.includes('Result is 42.'));
  assert.ok(fresh.get('output').children.some(element => element.innerHTML.includes('Found three sources.')));
  assert.equal(fresh.get('chatMessages').children.length, 2);
  assert.equal(fresh.Socket.instances.length, 0); // History replay is read-only, no model call.
  await fresh.ask('Why that result?');
  fresh.timers.find(t => !t.cancelled && t.delay === 2000).fn();
  const chatSocket = fresh.Socket.instances.at(-1);
  chatSocket.open();
  fresh.timers.find(t => !t.cancelled && t.delay === 1000).fn();
  assert.equal(fresh.chats(chatSocket)[0].research_id, id);
  assert.equal(fresh.chats(chatSocket)[0].messages.length, 3);
  assert.equal(chatSocket.sent.some(x => x.startsWith('start ')), false);
});

test('legacy history recovers existing Markdown and progress without generating a report', async () => {
  const legacy = [{ prompt: 'Old research', links: { md: 'outputs/old.md', json: 'outputs/old.json' }, timestamp: '2026-10-29T10:00:00Z' }];
  const ui = frontend('research_report', '', 'http://localhost:8000/', {
    cookie: 'conversationHistory=' + encodeURIComponent(JSON.stringify(legacy)),
    artifacts: new Map([
      ['/outputs/old.md', '## Existing report\nRecovered result.'],
      ['/outputs/old.json', { events: [{ data: { type: 'logs', output: 'Original progress.' } }] }],
    ]),
  });
  await ui.app.refreshHistory();
  await ui.openHistory(0);
  assert.ok(ui.get('reportContainer').innerHTML.includes('Recovered result.'));
  assert.equal(ui.store.size, 1);
  assert.equal([...ui.store.values()][0].chatMessages.length, 0);
  assert.equal([...ui.store.values()][0].progressEvents.length, 1);
  assert.equal(ui.Socket.instances.length, 0);
});

test('server save failure retains browser report and prevents an unpersisted chat request', async () => {
  const ui = frontend('research_report', '', 'http://localhost:8000/', { failSave: true });
  const socket = ui.start();
  await ui.finish(socket, ['Keep this report even when the server save fails.']);
  await ui.ask('Explain this.');
  assert.equal(ui.chats(socket).length, 0);
  assert.ok([...ui.storage.values()].some(value => value.includes('Keep this report')));
  assert.equal(ui.get('chatInput').value, 'Explain this.');
});
