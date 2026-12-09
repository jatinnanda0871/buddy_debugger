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
      default:
        return Promise.resolve({ command });
    }
  },
};

const session = {
  id: 'session-1',
  name: 'Debug',
  type: 'cppdbg',
  workspaceFolder: null,
  customRequest: (command, args) => adapter.customRequest(command, args),
};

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
  commands: { registerCommand: () => disposable },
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

  const results = {};
  for (const testCase of cases) {
    for (const message of testCase.adapterMessages || []) tracker.onDidSendMessage(message);
    adapter.calls = [];
    const outcome = await send(endpoint, testCase);
    outcome.adapterCalls = adapter.calls.slice();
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
