'use strict';
/**
 * Drives the real vscode-extension/extension.js outside VS Code.
 *
 * A stand-in `vscode` module supplies just the API surface the extension
 * touches, plus one scripted debug session whose adapter misbehaves on
 * demand (never answers, throws NotImplementedException, throws
 * synchronously, ...). The extension is activated exactly as VS Code would,
 * then each case from the JSON file named on the command line is sent to its
 * HTTP endpoint and the outcome printed as one JSON document on stdout.
 *
 * Usage: node extension_harness.js cases.json
 * HOME / USERPROFILE must point at a scratch directory: the extension writes
 * its discovery file under the home directory.
 */

const fs = require('fs');
const http = require('http');
const os = require('os');
const path = require('path');
const Module = require('module');

const REPO = path.resolve(__dirname, '..', '..');

// -- the scripted debug adapter ------------------------------------------------

const adapter = {
  calls: [],
  customRequest(command, args) {
    adapter.calls.push(command);
    switch (command) {
      case 'threads':
        return Promise.resolve({ threads: [{ id: 1, name: 'main' }] });
      case 'echo':
        return Promise.resolve({ args });
      case 'hang':
        return new Promise(() => {});
      case 'notImplemented':
        return Promise.reject(
          new Error('System.NotImplementedException: The method or operation is not implemented.')
        );
      case 'throwSync':
        throw new Error('adapter threw synchronously');
      case 'rejectNonError':
        return Promise.reject('a bare string rejection');
      case 'undefinedResult':
        return Promise.resolve(undefined);
      case 'circular': {
        const loop = {};
        loop.self = loop;
        return Promise.resolve(loop);
      }
      case 'continue':
      case 'next':
      case 'stepIn':
      case 'stepOut':
        if (adapter.refuseResume) return Promise.reject(new Error('Unable to resume: not stopped'));
        return Promise.resolve({ allThreadsContinued: true });
      default:
        return Promise.resolve({ command });
    }
  },
};

// Everything VS Code sends the adapter -- customRequest and its own UI
// commands alike -- passes through the debug adapter tracker, as it does in
// VS Code; `wire` does the same here.
const wire = {
  tracker: null,
  seq: 1000,
  send(command, args) {
    const requestSeq = ++wire.seq;
    if (wire.tracker && wire.tracker.onWillReceiveMessage) {
      wire.tracker.onWillReceiveMessage({ type: 'request', seq: requestSeq, command, arguments: args });
    }
    const answer = (success, body, message) => {
      if (wire.tracker) {
        wire.tracker.onDidSendMessage({
          type: 'response', request_seq: requestSeq, command, success, body, message,
        });
      }
    };
    let result;
    try {
      result = Promise.resolve(adapter.customRequest(command, args));
    } catch (err) {
      answer(false, undefined, String(err && err.message || err));
      throw err;
    }
    return result.then(
      (body) => { answer(true, body); return body; },
      (err) => { answer(false, undefined, String(err && err.message || err)); throw err; }
    );
  },
};

const session = {
  id: 'session-1',
  name: 'Debug',
  type: 'cppdbg',
  workspaceFolder: null,
  customRequest: (command, args) => wire.send(command, args),
};

// VS Code's own Continue / Step buttons, as commands. `ui.mode` scripts them:
// 'normal' sends the request like VS Code does, 'inert' does nothing (no
// focused stopped thread), 'throws' fails outright.
const UI_COMMANDS = {
  'workbench.action.debug.continue': 'continue',
  'workbench.action.debug.stepOver': 'next',
  'workbench.action.debug.stepInto': 'stepIn',
  'workbench.action.debug.stepOut': 'stepOut',
};
const ui = { mode: 'normal', executed: [], focusedThread: 1 };

// -- the stand-in vscode module -------------------------------------------------

const handlers = { trackerFactory: null, started: [], terminated: [] };
const disposable = { dispose() {} };

class Position { constructor(line, character) { this.line = line; this.character = character; } }
class Location { constructor(uri, position) { this.uri = uri; this.range = { start: position }; } }
class Breakpoint { constructor(enabled, condition, hitCondition, logMessage) {
  this.id = Math.random().toString(16).slice(2);
  Object.assign(this, { enabled, condition, hitCondition, logMessage });
} }
class SourceBreakpoint extends Breakpoint {
  constructor(location, ...rest) { super(...rest); this.location = location; }
}
class FunctionBreakpoint extends Breakpoint {
  constructor(functionName, ...rest) { super(...rest); this.functionName = functionName; }
}

const vscode = {
  window: {
    createOutputChannel: () => ({ appendLine() {}, show() {}, dispose() {} }),
    createStatusBarItem: () => ({ show() {}, hide() {}, dispose() {} }),
    showInformationMessage: () => Promise.resolve(),
    showErrorMessage: () => Promise.resolve(),
  },
  StatusBarAlignment: { Left: 1, Right: 2 },
  debug: {
    activeDebugSession: session,
    breakpoints: [],
    registerDebugAdapterTrackerFactory(_type, factory) {
      handlers.trackerFactory = factory;
      return disposable;
    },
    onDidStartDebugSession(cb) { handlers.started.push(cb); return disposable; },
    onDidTerminateDebugSession(cb) { handlers.terminated.push(cb); return disposable; },
    addBreakpoints(list) { vscode.debug.breakpoints.push(...list); },
    removeBreakpoints(list) {
      vscode.debug.breakpoints = vscode.debug.breakpoints.filter((b) => !list.includes(b));
    },
    startDebugging: () => Promise.resolve(false),
    stopDebugging: () => Promise.resolve(),
  },
  commands: {
    registerCommand: () => disposable,
    executeCommand(command) {
      ui.executed.push(command);
      if (ui.mode === 'throws') return Promise.reject(new Error('command failed'));
      if (ui.mode === 'inert') return Promise.resolve();
      const dap = UI_COMMANDS[command];
      if (!dap) return Promise.resolve();
      return wire.send(dap, { threadId: ui.focusedThread }).catch(() => undefined);
    },
  },
  workspace: {
    name: 'harness',
    workspaceFolders: [],
    getConfiguration: () => ({ get: (_key, fallback) => fallback }),
  },
  env: { clipboard: { writeText: () => Promise.resolve() } },
  Uri: { file: (p) => ({ fsPath: p }) },
  Position,
  Location,
  SourceBreakpoint,
  FunctionBreakpoint,
};

const originalLoad = Module._load;
Module._load = function load(request, parent, isMain) {
  if (request === 'vscode') return vscode;
  return originalLoad.call(this, request, parent, isMain);
};

// -- HTTP -----------------------------------------------------------------------

function send(endpoint, testCase) {
  return new Promise((resolve) => {
    const started = Date.now();
    const headers = {};
    if (testCase.auth !== false) {
      headers.Authorization = `Bearer ${testCase.token || endpoint.token}`;
    }
    let payload = null;
    if (testCase.rawBody !== undefined) {
      payload = Buffer.from(testCase.rawBody, 'utf8');
    } else if (testCase.body !== undefined) {
      payload = Buffer.from(JSON.stringify(testCase.body), 'utf8');
    } else if (testCase.bodyBytes !== undefined) {
      payload = Buffer.alloc(testCase.bodyBytes, 0x61);
    }
    if (payload) {
      headers['Content-Type'] = 'application/json';
      headers['Content-Length'] = payload.length;
    }
    const options = { method: testCase.method || 'POST', path: testCase.path, headers };
    if (endpoint.socketPath) options.socketPath = endpoint.socketPath;
    else Object.assign(options, { host: '127.0.0.1', port: endpoint.port });

    const req = http.request(options, (res) => {
      const chunks = [];
      res.on('data', (c) => chunks.push(c));
      res.on('end', () => {
        const text = Buffer.concat(chunks).toString('utf8');
        let json = null;
        try { json = JSON.parse(text); } catch (_) { /* not JSON */ }
        resolve({ status: res.statusCode, json, text: json ? undefined : text.slice(0, 500),
                  ms: Date.now() - started });
      });
    });
    req.setTimeout(15000, () => req.destroy(new Error('harness timeout')));
    req.on('error', (err) => resolve({ status: 0, error: String(err.message || err),
                                       ms: Date.now() - started }));
    if (payload) req.write(payload);
    req.end();
  });
}

async function waitForDiscovery() {
  const dir = path.join(os.homedir(), '.buddy-debugger', 'bridges');
  for (let i = 0; i < 200; i++) {
    try {
      const files = fs.readdirSync(dir).filter((f) => f.endsWith('.json'));
      if (files.length) return JSON.parse(fs.readFileSync(path.join(dir, files[0]), 'utf8'));
    } catch (_) { /* not yet */ }
    await new Promise((r) => setTimeout(r, 25));
  }
  throw new Error('the extension never wrote its discovery file');
}

async function main() {
  const cases = JSON.parse(fs.readFileSync(process.argv[2], 'utf8'));
  let unhandled = [];
  process.on('unhandledRejection', (reason) => unhandled.push(String(reason)));
  process.on('uncaughtException', (err) => unhandled.push(String(err && err.stack || err)));

  const extension = require(path.join(REPO, 'vscode-extension', 'extension.js'));
  extension.activate({ subscriptions: [] });
  const endpoint = await waitForDiscovery();

  // A session starts, and its adapter answers `initialize` as cppdbg might.
  for (const cb of handlers.started) cb(session);
  const tracker = handlers.trackerFactory.createDebugAdapterTracker(session);
  wire.tracker = tracker;

  const results = {};
  for (const testCase of cases) {
    for (const message of testCase.adapterMessages || []) tracker.onDidSendMessage(message);
    // Raw tracker traffic, in order: {will: msg} goes to the adapter, {did: msg} comes back.
    for (const step of testCase.trackerTraffic || []) {
      if (step.will && tracker.onWillReceiveMessage) tracker.onWillReceiveMessage(step.will);
      if (step.did) tracker.onDidSendMessage(step.did);
    }
    ui.mode = testCase.uiMode || 'normal';
    ui.executed = [];
    adapter.refuseResume = !!testCase.refuseResume;
    vscode.debug.activeStackItem = testCase.focusedThread
      ? { session, threadId: testCase.focusedThread }
      : undefined;
    // "$first" in a breakpoint id stands for the first breakpoint VS Code holds.
    const specs = testCase.body && Array.isArray(testCase.body.breakpoints) ? testCase.body.breakpoints : [];
    for (const spec of specs) {
      if (spec && spec.id === '$first') {
        spec.id = vscode.debug.breakpoints.length ? vscode.debug.breakpoints[0].id : 'none';
      }
    }
    adapter.calls = [];
    const outcome = await send(endpoint, testCase);
    outcome.adapterCalls = adapter.calls.slice();
    outcome.uiCommands = ui.executed.slice();
    if (testCase.then) outcome.then = await send(endpoint, testCase.then);
    results[testCase.name] = outcome;
  }
  // After everything: is the bridge still serving?
  results.__final_status = await send(endpoint, { method: 'GET', path: '/status' });
  results.__unhandled = unhandled;

  await extension.deactivate();
  process.stdout.write(JSON.stringify(results));
  process.exit(0);
}

main().catch((err) => {
  process.stderr.write(String(err && err.stack || err));
  process.exit(1);
});
