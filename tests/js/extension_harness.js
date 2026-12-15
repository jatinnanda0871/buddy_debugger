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
  sessions: [],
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
  trackers: {},
  seq: 1000,
  send(sessionId, command, args) {
    const requestSeq = ++wire.seq;
    const tracker = wire.trackers[sessionId];
    adapter.sessions.push(sessionId);
    if (tracker && tracker.onWillReceiveMessage) {
      tracker.onWillReceiveMessage({ type: 'request', seq: requestSeq, command, arguments: args });
    }
    const answer = (success, body, message) => {
      if (tracker) {
        tracker.onDidSendMessage({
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
  customRequest: (command, args) => wire.send('session-1', command, args),
};

// A second process, started by the first case with `startSecond`. It is never
// the one selected in VS Code's debug toolbar.
const second = {
  id: 'session-2',
  name: 'Server',
  type: 'cppdbg',
  workspaceFolder: null,
  configuration: { program: '/bin/server', env: { SECRET: 'x' } },
  customRequest: (command, args) => wire.send('session-2', command, args),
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
const ui = { mode: 'normal', executed: [], args: [], focusedThread: 1 };

// -- the stand-in vscode module -------------------------------------------------

const handlers = { trackerFactory: null, started: [], terminated: [], taskStarted: [], taskEnded: [] };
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

// An open document and an editor on it, scripted by a case's `editor`:
// {file, scheme, text, dirty, start: [line, char], end: [line, char]}.
function makeEditor(spec) {
  const lines = spec.text.split('\n');
  const at = ([line, character]) => ({ line, character });
  const [start, end] = [at(spec.start), at(spec.end || spec.start)];
  return {
    document: {
      uri: { scheme: spec.scheme || 'file', fsPath: spec.file, toString: () => `${spec.scheme}:${spec.file}` },
      languageId: 'cpp',
      isDirty: !!spec.dirty,
      isClosed: false,
      lineCount: lines.length,
      lineAt: (i) => ({ text: lines[i] }),
      getText: () => {
        const picked = lines.slice(start.line, end.line + 1);
        picked[picked.length - 1] = picked[picked.length - 1].slice(0, end.character);
        picked[0] = picked[0].slice(start.character);
        return picked.join('\n');
      },
    },
    selection: { start, end, active: end, isEmpty: !spec.end },
  };
}

/** Run a scripted task: VS Code announces its process, then how it ended. */
function runTask({ name, exitCode, neverEnds }) {
  const execution = { task: { name, source: 'Workspace' } };
  for (const cb of handlers.taskStarted) cb({ execution, processId: 1 });
  if (!neverEnds) for (const cb of handlers.taskEnded) cb({ execution, exitCode });
}

let diagnostics = [];

const vscode = {
  tasks: {
    onDidStartTaskProcess(cb) { handlers.taskStarted.push(cb); return disposable; },
    onDidEndTaskProcess(cb) { handlers.taskEnded.push(cb); return disposable; },
  },
  languages: { getDiagnostics: () => diagnostics },
  window: {
    activeTextEditor: undefined,
    visibleTextEditors: [],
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
    executeCommand(command, ...args) {
      ui.executed.push(command);
      ui.args.push(args);
      if (ui.mode === 'throws') return Promise.reject(new Error('command failed'));
      if (ui.mode === 'inert') return Promise.resolve();
      const dap = UI_COMMANDS[command];
      if (!dap) return Promise.resolve();
      // Like VS Code: the second argument names a session and thread; without
      // one the command acts on what is focused.
      const target = args[1];
      const sessionId = target ? target.sessionId : session.id;
      const threadId = target ? Number(target.threadId.split(':').pop()) : ui.focusedThread;
      return wire.send(sessionId, dap, { threadId }).catch(() => undefined);
    },
  },
  workspace: {
    name: 'harness',
    workspaceFolders: [],
    textDocuments: [],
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
  wire.trackers[session.id] = tracker;

  const results = {};
  for (const testCase of cases) {
    if (testCase.startSecond) {
      for (const cb of handlers.started) cb(second);
      wire.trackers[second.id] = handlers.trackerFactory.createDebugAdapterTracker(second);
    }
    if (testCase.restartSecondStopping) {
      // Restart reuses the session id, and VS Code announces a session only
      // once its launch is answered -- here, after the first breakpoint hit.
      for (const cb of handlers.terminated) cb(second);
      wire.trackers[second.id] = handlers.trackerFactory.createDebugAdapterTracker(second);
      wire.trackers[second.id].onDidSendMessage({
        type: 'event', event: 'stopped', body: { reason: 'breakpoint', threadId: 1 },
      });
      for (const cb of handlers.started) cb(second);
    }
    if (testCase.uiListsThreadsLater) {
      setTimeout(() => wire.send(testCase.uiListsThreadsLater, 'threads', {}), 300);
    }
    vscode.debug.activeDebugSession = testCase.secondStillActive ? second : session;
    if (testCase.endSecond) for (const cb of handlers.terminated) cb(second);
    for (const message of testCase.secondMessages || []) wire.trackers[second.id].onDidSendMessage(message);
    // VS Code listing a session's threads, as it does after every stop.
    if (testCase.uiListsThreadsOf) await wire.send(testCase.uiListsThreadsOf, 'threads', {});
    for (const message of testCase.adapterMessages || []) tracker.onDidSendMessage(message);
    // Raw tracker traffic, in order: {will: msg} goes to the adapter, {did: msg} comes back.
    for (const step of testCase.trackerTraffic || []) {
      if (step.will && tracker.onWillReceiveMessage) tracker.onWillReceiveMessage(step.will);
      if (step.did) tracker.onDidSendMessage(step.did);
    }
    if (testCase.workspaceFolder !== undefined) {
      const at = testCase.workspaceFolder;
      vscode.workspace.workspaceFolders = at ? [{ name: 'proj', uri: { fsPath: at } }] : [];
    }
    const editors = (testCase.editors || []).map(makeEditor);
    vscode.window.activeTextEditor = editors[0];
    vscode.window.visibleTextEditors = editors;
    vscode.workspace.textDocuments = editors.map((e) => e.document);
    if (testCase.diagnostics) {
      diagnostics = testCase.diagnostics.map(([file, list]) => [
        { scheme: 'file', fsPath: file },
        list.map(([line, severity, message, source, code]) => ({
          range: { start: { line, character: 4 } }, severity, message, source, code,
        })),
      ]);
    }
    for (const task of testCase.tasksBefore || []) runTask(task);
    // `launch`: the tasks it runs, then 'refused', 'started' or 'asking' (a
    // dialog nobody answers, so startDebugging never settles).
    vscode.debug.startDebugging = async () => {
      const { tasks = [], outcome = 'refused' } = testCase.launch || {};
      tasks.forEach(runTask);
      if (outcome === 'asking') return new Promise(() => {});
      if (outcome === 'started') for (const cb of handlers.started) cb(second);
      return outcome === 'started';
    };
    ui.mode = testCase.uiMode || 'normal';
    ui.executed = [];
    ui.args = [];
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
    adapter.sessions = [];
    const outcome = await send(endpoint, testCase);
    outcome.adapterCalls = adapter.calls.slice();
    outcome.adapterSessions = adapter.sessions.slice();
    outcome.uiCommands = ui.executed.slice();
    outcome.uiArgs = ui.args.slice();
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
