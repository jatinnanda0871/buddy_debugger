'use strict';
/**
 * Buddy Debugger Bridge.
 *
 * Publishes this window's VS Code debug sessions -- all of them, not only the
 * one selected in the debug toolbar -- over a local HTTP server so an
 * out-of-process AI agent can inspect and drive them via DAP.  This exists
 * because Linux permits exactly one ptrace tracer per process: once VS Code's
 * debug adapter owns the debuggee, a second `gdb attach` cannot join it.  The
 * only way in is through the adapter that is already attached.
 *
 * The extension stays deliberately thin.  It forwards DAP requests, records
 * events, and exposes launch control; all interpretation happens on the Python
 * side.  Zero dependencies and no build step -- plain CommonJS.
 *
 * Transport is a Unix domain socket (mode 0600) on Linux/macOS, so access is
 * scoped by filesystem permissions rather than being reachable by every user on
 * the box.  A bearer token is required regardless.
 */

const vscode = require('vscode');
const http = require('http');
const fs = require('fs');
const os = require('os');
const path = require('path');
const crypto = require('crypto');
const { version: VERSION } = require('./package.json');

const MAX_EVENTS = 2000;
const MAX_OUTPUT = 256 * 1024;
const MAX_BODY = 4 * 1024 * 1024;
/** Default and ceiling for one forwarded DAP request, in milliseconds. */
const DEFAULT_REQUEST_TIMEOUT_MS = 30 * 1000;
const MAX_REQUEST_TIMEOUT_MS = 60 * 60 * 1000;

/**
 * Optional DAP requests and the capability that advertises each. Sending one
 * the adapter never advertised is undefined behaviour: cppdbg's OpenDebugAD7
 * and vsdbg (both .NET) answer with NotImplementedException and can take the
 * whole debug session down. Anything not listed is mandatory DAP.
 */
const OPTIONAL_REQUESTS = {
  breakpointLocations: 'supportsBreakpointLocationsRequest',
  cancel: 'supportsCancelRequest',
  completions: 'supportsCompletionsRequest',
  configurationDone: 'supportsConfigurationDoneRequest',
  dataBreakpointInfo: 'supportsDataBreakpoints',
  disassemble: 'supportsDisassembleRequest',
  exceptionInfo: 'supportsExceptionInfoRequest',
  goto: 'supportsGotoTargetsRequest',
  gotoTargets: 'supportsGotoTargetsRequest',
  loadedSources: 'supportsLoadedSourcesRequest',
  modules: 'supportsModulesRequest',
  readMemory: 'supportsReadMemoryRequest',
  restart: 'supportsRestartRequest',
  restartFrame: 'supportsRestartFrame',
  reverseContinue: 'supportsStepBack',
  setDataBreakpoints: 'supportsDataBreakpoints',
  setExpression: 'supportsSetExpression',
  setFunctionBreakpoints: 'supportsFunctionBreakpoints',
  setInstructionBreakpoints: 'supportsInstructionBreakpoints',
  setVariable: 'supportsSetVariable',
  stepBack: 'supportsStepBack',
  stepInTargets: 'supportsStepInTargetsRequest',
  terminate: 'supportsTerminateRequest',
  terminateThreads: 'supportsTerminateThreadsRequest',
  writeMemory: 'supportsWriteMemoryRequest',
};

/**
 * DAP requests that set the program running. When VS Code itself sends one it
 * marks the session running in its UI (a simulated `continued` event), but it
 * does not for requests sent with customRequest -- and adapters such as
 * cppdbg send no `continued` event of their own. Without help, a continue
 * from the agent leaves VS Code's UI showing a paused program that is running.
 */
const RESUME_REQUESTS = new Set([
  'continue',
  'next',
  'stepIn',
  'stepOut',
  'stepBack',
  'reverseContinue',
  'goto',
  'restartFrame',
]);

/** The VS Code command that sends each resume request through VS Code's own debug UI. */
const UI_RESUME_COMMANDS = {
  continue: 'workbench.action.debug.continue',
  next: 'workbench.action.debug.stepOver',
  stepIn: 'workbench.action.debug.stepInto',
  stepOut: 'workbench.action.debug.stepOut',
  stepBack: 'workbench.action.debug.stepBack',
  reverseContinue: 'workbench.action.debug.reverseContinue',
};

/** How long a VS Code command gets to put its request on the wire. */
const UI_DISPATCH_MS = 1500;

/** What this bridge does, so the Python side can tell it from older ones. */
const FEATURES = [
  'resumeTracking',
  'uiResume',
  'breakpointIds',
  'multiSession',
  'logpointOutput',
  'editorContext',
];

/** Ceilings on what one /editor or /problems answer carries. */
const MAX_EDITOR_LINES = 200;
const MAX_LINE_TEXT = 500;
const MAX_SELECTION = 20 * 1024;
const MAX_OPEN_FILES = 20;
const MAX_PROBLEMS = 200;
const MAX_PROBLEM_TEXT = 1000;

/** Finished tasks to remember. */
const MAX_TASKS = 50;

/**
 * How long a launch whose build failed may stay undecided before it is
 * reported. VS Code asks the user whether to debug anyway, and startDebugging
 * does not settle until they answer.
 */
const BUILD_FAILED_GRACE_MS = 3000;

/** vscode.DiagnosticSeverity, by value. */
const SEVERITIES = ['error', 'warning', 'info', 'hint'];

/** @type {http.Server | null} */
let server = null;
let token = '';
let transport = 'unix';
/** @type {string | number} */
let address = '';
let discoveryFile = '';
let statusBar = null;
let output = null;

let seq = 0;
/** @type {Array<Record<string, any>>} */
const events = [];
/** @type {Array<() => void>} */
let waiters = [];

/** @type {Array<{sessionId: string, text: string}>} */
let programOutput = [];
let programOutputLen = 0;

/** Per-session state the DAP tracker keeps up to date. */
/** @type {Map<string, {session: any, stopped: boolean, lastStop: any, threadId: number|null}>} */
const sessions = new Map();

/**
 * Adapter capabilities by session id, from the `initialize` response and any
 * later `capabilities` event. Kept apart from `sessions` because the
 * initialize response arrives before onDidStartDebugSession fires.
 * @type {Map<string, Record<string, any>>}
 */
const capabilities = new Map();

/**
 * Resume requests on their way to each session's adapter, by request seq:
 * session id -> Map(seq -> {command, epoch}). `epoch` is the session's stop
 * count when the request went out; a stop that lands before the response
 * means the program has already halted again.
 * @type {Map<string, Map<number, {command: string, epoch: number}>>}
 */
const inflight = new Map();

/** Resume requests sent through VS Code's UI, waiting to see them go out and be answered. */
let uiWaiters = [];

/**
 * Threads VS Code itself has listed since each session's last stop. Its
 * Continue / Step commands can be aimed at a thread that is not focused, but
 * act on the focused one -- maybe another process -- if they do not know it.
 * @type {Map<string, {ids: Set<number>, asked: Set<number>, ours: number}>}
 */
const uiThreads = new Map();

/** The debuggee's name and pid per session, from the DAP `process` event. */
const processes = new Map();

/**
 * Ids of sessions that are over. VS Code can keep one as the active session
 * for a moment longer, and it must not get back on the list.
 * @type {Set<string>}
 */
const ended = new Set();

/** Stops seen per session, kept apart from `sessions` like `capabilities`. */
const stopEpochs = new Map();

// ---------------------------------------------------------------------------
// events
// ---------------------------------------------------------------------------

function log(message) {
  if (output) output.appendLine(`[${new Date().toISOString()}] ${message}`);
}

function pushEvent(type, body) {
  const event = Object.assign({ seq: ++seq, time: Date.now(), type }, body || {});
  events.push(event);
  if (events.length > MAX_EVENTS) events.splice(0, events.length - MAX_EVENTS);
  const pending = waiters;
  waiters = [];
  for (const resolve of pending) {
    try {
      resolve();
    } catch (_) {
      /* ignore */
    }
  }
  return event;
}

function appendProgramOutput(sessionId, text) {
  programOutput.push({ sessionId, text });
  programOutputLen += text.length;
  while (programOutputLen > MAX_OUTPUT && programOutput.length > 1) {
    programOutputLen -= programOutput.shift().text.length;
  }
}

/**
 * A pattern for what a logpoint message prints: its fixed text, with anything
 * where an {expression} stands. Null if it has no fixed text to go by.
 */
function logpointPattern(message) {
  const fixed = message
    .split(/(?<!\\)\{[^{}]*\}/)
    .map((part) => part.replace(/\\([{}])/g, '$1'));
  if (!fixed.some((part) => part.trim())) return null;
  return new RegExp(fixed.map((part) => part.replace(/[.*+?^${}()|[\]\\]/g, '\\$&')).join('.*'));
}

/**
 * The lines of debug-console text that logpoints printed. Adapters send those
 * as 'console' output, mixed with their own chatter (module loads, command
 * echoes), so they are told apart by the logpoints now set.
 */
function logpointLines(text) {
  const patterns = vscode.debug.breakpoints
    .filter((bp) => bp.enabled && bp.logMessage)
    .map((bp) => logpointPattern(bp.logMessage))
    .filter(Boolean);
  if (!patterns.length) return '';
  return text
    .split(/\r?\n/)
    .filter((line) => patterns.some((pattern) => pattern.test(line)))
    .map((line) => `${line}\n`)
    .join('');
}

/** Take the pending output of one session, or of all of them without an id. */
function drainProgramOutput(sessionId) {
  const taken = programOutput.filter((o) => !sessionId || o.sessionId === sessionId);
  programOutput = programOutput.filter((o) => sessionId && o.sessionId !== sessionId);
  const text = taken.map((o) => o.text).join('');
  programOutputLen -= text.length;
  return text;
}

// ---------------------------------------------------------------------------
// DAP tracker
// ---------------------------------------------------------------------------

function trackerFactory() {
  return {
    createDebugAdapterTracker(session) {
      ended.delete(session.id); // a restart reuses the id
      return {
        onWillReceiveMessage(message) {
          if (!message || typeof message !== 'object') return;
          if (message.type === 'request' && message.command === 'threads') {
            const known = uiThreadsOf(session.id);
            if (known.ours > 0) known.ours--;
            else known.asked.add(message.seq);
            return;
          }
          if (message.type !== 'request' || !RESUME_REQUESTS.has(message.command)) return;
          let pending = inflight.get(session.id);
          if (!pending) {
            pending = new Map();
            inflight.set(session.id, pending);
          }
          pending.set(message.seq, {
            command: message.command,
            epoch: stopEpochs.get(session.id) || 0,
          });
          if (pending.size > 256) pending.delete(pending.keys().next().value);
          for (const waiter of uiWaiters) {
            if (waiter.seq === null && waiter.sessionId === session.id && waiter.command === message.command) {
              waiter.seq = message.seq;
              waiter.dispatched();
              break;
            }
          }
        },

        onDidSendMessage(message) {
          if (!message || typeof message !== 'object') return;
          if (message.type === 'response' && message.command === 'initialize') {
            if (message.success && message.body && typeof message.body === 'object') {
              capabilities.set(session.id, { ...message.body });
            }
            return;
          }
          if (message.type === 'response' && message.command === 'threads') {
            const known = uiThreadsOf(session.id);
            const listed = message.body && message.body.threads;
            if (known.asked.delete(message.request_seq) && message.success && Array.isArray(listed)) {
              known.ids = new Set(listed.map((t) => t && t.id));
            }
            return;
          }
          if (message.type === 'response') {
            resumeAnswered(session, message);
            return;
          }
          if (message.type !== 'event') return;
          const body = message.body || {};
          // VS Code announces a session only once its launch request is
          // answered; a breakpoint can be hit before that.
          const state = message.event === 'stopped' ? stateOf(session) : sessions.get(session.id);

          switch (message.event) {
            case 'stopped':
              stopEpochs.set(session.id, (stopEpochs.get(session.id) || 0) + 1);
              // Stale until VS Code lists the threads again for this stop.
              Object.assign(uiThreadsOf(session.id), { ids: new Set(), asked: new Set() });
              if (state) {
                state.stopped = true;
                state.lastStop = body;
                if (typeof body.threadId === 'number') state.threadId = body.threadId;
              }
              pushEvent('stopped', {
                sessionId: session.id,
                sessionName: session.name,
                reason: body.reason,
                description: body.description,
                text: body.text,
                threadId: body.threadId,
                allThreadsStopped: body.allThreadsStopped,
                hitBreakpointIds: body.hitBreakpointIds,
              });
              break;

            case 'continued':
              if (state) state.stopped = false;
              pushEvent('continued', {
                sessionId: session.id,
                threadId: body.threadId,
                allThreadsContinued: body.allThreadsContinued,
              });
              break;

            case 'output':
              if (typeof body.output === 'string') {
                const category = body.category || 'console';
                if (category === 'stdout' || category === 'stderr') {
                  appendProgramOutput(session.id, body.output);
                } else if (category !== 'telemetry') {
                  const logged = logpointLines(body.output);
                  if (logged) appendProgramOutput(session.id, logged);
                }
                pushEvent('output', {
                  sessionId: session.id,
                  category,
                  output: body.output,
                });
              }
              break;

            case 'exited':
              pushEvent('exited', { sessionId: session.id, exitCode: body.exitCode });
              break;

            case 'terminated':
              if (state) state.stopped = false;
              pushEvent('terminated', { sessionId: session.id });
              break;

            case 'process':
              processes.set(session.id, { name: body.name, pid: body.systemProcessId });
              break;

            case 'thread':
              pushEvent('thread', {
                sessionId: session.id,
                reason: body.reason,
                threadId: body.threadId,
              });
              break;

            case 'capabilities':
              if (body.capabilities && typeof body.capabilities === 'object') {
                capabilities.set(session.id, {
                  ...(capabilities.get(session.id) || {}),
                  ...body.capabilities,
                });
              }
              break;

            case 'breakpoint':
              pushEvent('breakpoint', {
                sessionId: session.id,
                reason: body.reason,
                breakpoint: body.breakpoint,
              });
              break;

            default:
              break;
          }
        },

        onError(error) {
          pushEvent('adapterError', {
            sessionId: session.id,
            message: String((error && error.message) || error),
          });
        },

        onExit(code, signal) {
          pushEvent('adapterExit', { sessionId: session.id, code, signal });
        },
      };
    },
  };
}

/**
 * A response from the adapter: if it answers a resume request, the program is
 * now running -- record that, and tell anyone waiting on it.
 */
function resumeAnswered(session, message) {
  const pending = inflight.get(session.id);
  const info = pending && pending.get(message.request_seq);
  if (!info) return;
  pending.delete(message.request_seq);
  const epoch = stopEpochs.get(session.id) || 0;
  if (message.success && epoch === info.epoch) {
    const state = sessions.get(session.id);
    if (state) state.stopped = false;
    const body = message.body && typeof message.body === 'object' ? message.body : {};
    pushEvent('continued', {
      sessionId: session.id,
      command: info.command,
      allThreadsContinued: body.allThreadsContinued,
      synthetic: true,
    });
  }
  for (const waiter of uiWaiters) {
    if (waiter.sessionId === session.id && waiter.seq === message.request_seq) {
      waiter.answer({ success: !!message.success, message: message.message, body: message.body });
    }
  }
}

// ---------------------------------------------------------------------------
// session helpers
// ---------------------------------------------------------------------------

function uiThreadsOf(sessionId) {
  let known = uiThreads.get(sessionId);
  if (!known) {
    known = { ids: new Set(), asked: new Set(), ours: 0 };
    uiThreads.set(sessionId, known);
  }
  return known;
}

/** The state kept for a session, created if its start was never seen. */
function stateOf(session) {
  let state = sessions.get(session.id);
  if (!state) {
    state = { session, stopped: false, lastStop: null, threadId: null };
    if (!ended.has(session.id)) sessions.set(session.id, state);
  }
  return state;
}

function resolveSession(sessionId) {
  if (sessionId) {
    const state = sessions.get(sessionId);
    if (!state) throw new Error(`No debug session with id ${sessionId}`);
    return state;
  }
  const active = vscode.debug.activeDebugSession;
  if (!active) {
    throw new Error(
      'No active debug session. Start one with F5, or call /launch with a ' +
        'launch.json configuration name.'
    );
  }
  return stateOf(active);
}

function describeSession(state) {
  const config = state.session.configuration || {};
  const proc = processes.get(state.session.id) || {};
  const attached = Number(config.processId);
  return {
    id: state.session.id,
    name: state.session.name,
    type: state.session.type,
    // What tells two sessions of the same configuration apart.
    program: typeof config.program === 'string' ? config.program : proc.name || null,
    pid: proc.pid || (Number.isInteger(attached) && attached > 0 ? attached : null),
    parentId: state.session.parentSession ? state.session.parentSession.id : null,
    workspaceFolder: state.session.workspaceFolder
      ? state.session.workspaceFolder.uri.fsPath
      : null,
    stopped: state.stopped,
    lastStop: state.lastStop,
    threadId: state.threadId,
    capabilities: capabilities.get(state.session.id) || null,
  };
}

// ---------------------------------------------------------------------------
// route handlers
// ---------------------------------------------------------------------------

async function routeStatus() {
  const active = vscode.debug.activeDebugSession;
  if (active) stateOf(active);
  const all = [];
  for (const state of sessions.values()) all.push(describeSession(state));
  return {
    ok: true,
    lastSeq: seq,
    version: VERSION,
    features: FEATURES,
    activeSessionId: active ? active.id : null,
    sessions: all,
    workspaceFolders: (vscode.workspace.workspaceFolders || []).map((f) => ({
      name: f.name,
      path: f.uri.fsPath,
    })),
  };
}

async function routeRequest(body) {
  if (!body || typeof body !== 'object' || Array.isArray(body)) {
    throw new Error('/request needs a JSON object body');
  }
  const command = body.command;
  if (typeof command !== 'string' || !command.trim()) {
    throw new Error('/request needs a "command" field holding a DAP request name');
  }
  const args = body.args === undefined || body.args === null ? {} : body.args;
  if (typeof args !== 'object' || Array.isArray(args)) {
    throw new Error('/request "args" must be a JSON object');
  }
  if (body.sessionId !== undefined && body.sessionId !== null && typeof body.sessionId !== 'string') {
    throw new Error('/request "sessionId" must be a string');
  }
  const state = resolveSession(body.sessionId);

  const flag = OPTIONAL_REQUESTS[command];
  const caps = capabilities.get(state.session.id);
  if (flag && caps && !caps[flag]) {
    throw Object.assign(
      new Error(
        `the '${state.session.type}' debug adapter does not support the ` +
          `'${command}' request (it did not advertise ${flag}), so it was ` +
          'not sent. The debug session is unaffected.'
      ),
      { status: 501 }
    );
  }

  let timeoutMs = Number(body.timeoutMs);
  if (!Number.isFinite(timeoutMs) || timeoutMs <= 0) timeoutMs = DEFAULT_REQUEST_TIMEOUT_MS;
  timeoutMs = Math.min(timeoutMs, MAX_REQUEST_TIMEOUT_MS);

  if (UI_RESUME_COMMANDS[command]) {
    const viaUi = await resumeThroughUi(state, command, args, timeoutMs);
    if (viaUi) return viaUi;
    log(`'${command}' sent directly; VS Code's UI may keep showing '${state.session.name}' paused`);
  }

  if (command === 'threads') uiThreadsOf(state.session.id).ours++;

  // A wedged adapter never settles customRequest; without the race this HTTP
  // request -- and the agent waiting on it -- would hang with it.
  const response = await withTimeout(
    Promise.resolve(state.session.customRequest(command, args)),
    timeoutMs,
    command
  );
  return { ok: true, command, body: response === undefined ? null : response };
}

function withTimeout(promise, timeoutMs, command) {
  let timer = null;
  const timeout = new Promise((_, reject) => {
    timer = setTimeout(
      () =>
        reject(
          Object.assign(
            new Error(
              `the debug adapter did not answer '${command}' within ` +
                `${Math.round(timeoutMs / 1000)}s`
            ),
            { status: 504 }
          )
        ),
      timeoutMs
    );
  });
  return Promise.race([promise, timeout]).finally(() => clearTimeout(timer));
}

/** Whether VS Code's plain Continue / Step commands would act on this thread. */
function uiFocusIsOn(sessionId, threadId) {
  const active = vscode.debug.activeDebugSession;
  if (!active || active.id !== sessionId) return false;
  const focused = vscode.debug.activeStackItem;
  if (!focused) return true;
  if (focused.session && focused.session.id !== sessionId) return false;
  return (
    typeof focused.threadId !== 'number' ||
    typeof threadId !== 'number' ||
    focused.threadId === threadId
  );
}

/**
 * Send a resume request the way VS Code's own Continue / Step buttons do, so
 * VS Code's UI shows the program running. A session or thread without the
 * UI's focus is named explicitly. Returns null when that route does not apply
 * -- VS Code does not know the thread yet, or did not act -- and the caller
 * falls back to customRequest.
 */
async function resumeThroughUi(state, command, args, timeoutMs) {
  const uiCommand = UI_RESUME_COMMANDS[command];
  if (!uiCommand || !vscode.commands || typeof vscode.commands.executeCommand !== 'function') {
    return null;
  }
  if (!state.stopped) return null;
  const id = state.session.id;
  const uiArgs = [];
  if (!uiFocusIsOn(id, args.threadId)) {
    // VS Code lists the threads right after a stop; a quick caller gets here first.
    for (let waited = 0; !uiThreadsOf(id).ids.has(args.threadId); waited += 50) {
      if (waited >= UI_DISPATCH_MS) return null;
      await new Promise((resolve) => setTimeout(resolve, 50));
    }
    // What the Call Stack view's own buttons pass. The first argument is unused.
    uiArgs.push(undefined, { sessionId: id, threadId: `thread:${id}:${args.threadId}` });
  }

  const waiter = { sessionId: state.session.id, command, seq: null };
  let timer = null;
  // Settles true once the request is seen going to the adapter, false if
  // VS Code did not send one in time (or the command failed first).
  const sent = new Promise((resolve) => {
    waiter.dispatched = () => resolve(true);
    timer = setTimeout(() => resolve(false), UI_DISPATCH_MS);
    waiter.failed = () => resolve(false);
  });
  const answered = new Promise((resolve) => {
    waiter.answer = resolve;
  });
  uiWaiters.push(waiter);
  try {
    // Not awaited: the command settles only once the adapter answers, and a
    // wedged adapter never does -- the timeout below bounds that wait instead.
    Promise.resolve()
      .then(() => vscode.commands.executeCommand(uiCommand, ...uiArgs))
      .catch((err) => {
        log(`${uiCommand} failed: ${err}`);
        if (waiter.seq === null) waiter.failed();
      });
    if (!(await sent)) return null;
    const result = await withTimeout(answered, timeoutMs, command);
    if (!result.success) {
      throw Object.assign(new Error(result.message || `the debug adapter refused '${command}'`), {
        status: 400,
      });
    }
    return {
      ok: true,
      command,
      via: 'vscode',
      body: result.body === undefined ? null : result.body,
    };
  } finally {
    clearTimeout(timer);
    uiWaiters = uiWaiters.filter((w) => w !== waiter);
  }
}

async function routeEvents(query) {
  const since = Number(query.get('since') || 0) || 0;
  let wait = Number(query.get('wait') || 0) || 0;
  wait = Math.max(0, Math.min(wait, 60));

  let matching = events.filter((e) => e.seq > since);
  if (matching.length === 0 && wait > 0) {
    await new Promise((resolve) => {
      let done = false;
      const finish = () => {
        if (done) return;
        done = true;
        waiters = waiters.filter((w) => w !== finish);
        clearTimeout(timer);
        resolve();
      };
      const timer = setTimeout(finish, wait * 1000);
      waiters.push(finish);
    });
    matching = events.filter((e) => e.seq > since);
  }
  return { ok: true, events: matching, lastSeq: seq };
}

async function routeOutput(query) {
  return { ok: true, output: drainProgramOutput(query.get('sessionId')) };
}

async function routeConfigs() {
  const workspaces = [];
  for (const folder of vscode.workspace.workspaceFolders || []) {
    const launch = vscode.workspace.getConfiguration('launch', folder.uri);
    const list = launch.get('configurations') || [];
    workspaces.push({
      folder: folder.name,
      path: folder.uri.fsPath,
      configurations: list.map((c) => ({
        name: c.name,
        type: c.type,
        request: c.request,
        program: c.program,
        preLaunchTask: c.preLaunchTask,
      })),
    });
  }
  return { ok: true, workspaces };
}

// -- tasks --------------------------------------------------------------------

/** Finished tasks, oldest first: {startedAt, name, source, exitCode}. */
let finishedTasks = [];
/** Running task executions, each with the number of the event that marked its start. */
const runningTasks = new Map();

function taskStarted(event) {
  const { name } = event.execution.task || {};
  runningTasks.set(event.execution, pushEvent('taskStarted', { name }).seq);
}

function taskEnded(event) {
  const startedAt = runningTasks.get(event.execution);
  runningTasks.delete(event.execution);
  const task = event.execution.task || {};
  const exitCode = typeof event.exitCode === 'number' ? event.exitCode : null;
  pushEvent('taskEnded', { name: task.name, exitCode });
  finishedTasks.push({ startedAt, name: task.name, source: task.source, exitCode });
  if (finishedTasks.length > MAX_TASKS) finishedTasks.shift();
}

/** Tasks that both started and failed after event number `since`. */
function failedTasksSince(since) {
  return finishedTasks.filter((t) => t.startedAt > since && t.exitCode);
}

/**
 * startDebugging, but a failed build is reported while VS Code's "debug
 * anyway?" dialog is still open instead of when someone answers it.
 */
async function startDebugging(folder, target) {
  const since = seq;
  const before = new Set(sessions.keys());
  const starting = Promise.resolve(vscode.debug.startDebugging(folder, target)).then((started) => ({
    started,
  }));
  // With this setting VS Code starts the program regardless and asks nothing.
  const asks =
    vscode.workspace.getConfiguration('debug').get('onTaskErrors', 'prompt') !== 'debugAnyway';
  let failedAt = null;
  for (;;) {
    const outcome = await Promise.race([
      starting,
      new Promise((resolve) => setTimeout(() => resolve(null), 200)),
    ]);
    if (outcome) return outcome.started;
    const undecided =
      asks &&
      failedTasksSince(since).length > 0 &&
      ![...runningTasks.values()].some((startedAt) => startedAt > since) &&
      ![...sessions.keys()].some((id) => !before.has(id));
    if (!undecided) {
      failedAt = null;
      continue;
    }
    if (failedAt === null) failedAt = Date.now();
    if (Date.now() - failedAt < BUILD_FAILED_GRACE_MS) continue;
    starting.catch((err) => log(`launch failed after its build did: ${err}`));
    throw new Error(
      'the build failed, so the program has not been started. VS Code may be ' +
        'asking the user in a dialog whether to debug anyway'
    );
  }
}

// -- editor and problems --------------------------------------------------------

function clip(text, limit) {
  return text.length > limit ? `${text.slice(0, limit)}... (${text.length - limit} more)` : text;
}

/** A document's path, or its URI if it isn't a file (an unsaved buffer, a diff). */
function nameOf(uri) {
  return uri.scheme === 'untitled' || uri.scheme === 'git' ? uri.toString() : uri.fsPath;
}

/** The editor in use. Output panes count as editors to VS Code, but not here. */
function currentEditor() {
  const real = (editor) => editor && editor.document.uri.scheme !== 'output';
  if (real(vscode.window.activeTextEditor)) return vscode.window.activeTextEditor;
  return vscode.window.visibleTextEditors.find(real) || null;
}

async function routeEditor(query) {
  const asked = Number(query.get('context'));
  const around = query.has('context') && asked >= 0 ? Math.floor(asked) : 10;
  const openFiles = vscode.workspace.textDocuments
    .filter((doc) => !doc.isClosed && ['file', 'untitled', 'vscode-remote'].includes(doc.uri.scheme))
    .slice(0, MAX_OPEN_FILES)
    .map((doc) => ({ file: nameOf(doc.uri), unsaved: doc.isDirty }));
  const editor = currentEditor();
  if (!editor) return { ok: true, editor: null, openFiles };

  const doc = editor.document;
  const cursor = editor.selection.active;
  const half = Math.min(around, MAX_EDITOR_LINES / 2);
  const last = Math.min(doc.lineCount - 1, cursor.line + half);
  const source = [];
  // From the editor, not the disk: unsaved edits are what the user sees.
  for (let i = Math.max(0, cursor.line - half); i <= last; i++) {
    source.push({
      line: i + 1,
      current: i === cursor.line,
      text: clip(doc.lineAt(i).text, MAX_LINE_TEXT),
    });
  }
  const described = {
    file: nameOf(doc.uri),
    language: doc.languageId,
    unsaved: doc.isDirty,
    line: cursor.line + 1,
    column: cursor.character + 1,
    source,
  };
  if (!editor.selection.isEmpty) {
    described.selection = {
      startLine: editor.selection.start.line + 1,
      endLine: editor.selection.end.line + 1,
      text: clip(doc.getText(editor.selection), MAX_SELECTION),
    };
  }
  return { ok: true, editor: described, openFiles };
}

/** True if `file` (absolute, workspace-relative, or just the end of a path) names `fsPath`. */
function namesFile(fsPath, file) {
  if (sameFile(fsPath, resolveFile(file))) return true;
  const tail = path.sep + path.normalize(file);
  return !path.isAbsolute(file) && fsPath.length > tail.length && sameFile(fsPath.slice(-tail.length), tail);
}

/** What the Problems panel lists: compiler errors a task's problemMatcher found, and the editor's own. */
async function routeProblems(query) {
  const wanted = query.get('severity') || 'error';
  const worst = SEVERITIES.indexOf(wanted);
  if (worst < 0) throw new Error(`severity must be one of ${SEVERITIES.join(', ')}`);
  const file = query.get('file');

  const counts = { error: 0, warning: 0, info: 0, hint: 0 };
  const found = [];
  for (const [uri, diagnostics] of vscode.languages.getDiagnostics()) {
    if (file && !namesFile(uri.fsPath, file)) continue;
    for (const d of diagnostics) {
      counts[SEVERITIES[d.severity]] += 1;
      if (d.severity <= worst) found.push({ uri, d });
    }
  }
  found.sort((a, b) => a.d.severity - b.d.severity);
  return {
    ok: true,
    counts,
    matching: found.length,
    problems: found.slice(0, MAX_PROBLEMS).map(({ uri, d }) => ({
      file: nameOf(uri),
      line: d.range.start.line + 1,
      column: d.range.start.character + 1,
      severity: SEVERITIES[d.severity],
      message: clip(d.message, MAX_PROBLEM_TEXT),
      source: d.source,
      code: d.code && typeof d.code === 'object' ? d.code.value : d.code,
    })),
    tasks: finishedTasks,
  };
}

async function routeLaunch(body) {
  const folders = vscode.workspace.workspaceFolders || [];
  if (folders.length === 0) throw new Error('No workspace folder is open');
  let folder = folders[0];
  if (body && body.folder) {
    const found = folders.find(
      (f) => f.name === body.folder || f.uri.fsPath === body.folder
    );
    if (found) folder = found;
  }
  const target = (body && (body.config || body.name)) || null;
  if (!target) {
    throw new Error(
      '/launch needs "name" (a launch.json configuration name) or "config" ' +
        '(an inline configuration object)'
    );
  }

  const before = new Set(sessions.keys());
  const since = seq;
  const started = await startDebugging(folder, target);
  if (!started) {
    throw new Error(
      `VS Code refused to start ${JSON.stringify(target)}. Check the ` +
        'configuration name and that its preLaunchTask succeeds.'
    );
  }

  // startDebugging resolves before onDidStartDebugSession always fires.
  let created = null;
  for (let i = 0; i < 100 && !created; i++) {
    for (const [id, state] of sessions) {
      if (!before.has(id)) {
        created = state;
        break;
      }
    }
    if (!created) await new Promise((r) => setTimeout(r, 50));
  }

  return {
    ok: true,
    started: true,
    lastSeq: seq,
    session: created ? describeSession(created) : null,
    failedTasks: failedTasksSince(since),
  };
}

async function routeStop(body) {
  let target;
  try {
    target = resolveSession(body && body.sessionId).session;
  } catch (_) {
    return { ok: true, stopped: false, note: 'No active debug session' };
  }
  await vscode.debug.stopDebugging(target);
  return { ok: true, stopped: true };
}

async function routeBreakpoints(method, body) {
  if (method === 'GET') {
    return {
      ok: true,
      breakpoints: vscode.debug.breakpoints.map(describeBreakpoint),
    };
  }

  const action = (body && body.action) || 'add';
  if (action === 'clear') {
    vscode.debug.removeBreakpoints(vscode.debug.breakpoints);
    return { ok: true, cleared: true };
  }
  if (action !== 'add' && action !== 'remove') {
    throw new Error(`unknown breakpoints action ${JSON.stringify(action)}; use add, remove or clear`);
  }

  const specs = body && body.breakpoints !== undefined ? body.breakpoints : [];
  if (!Array.isArray(specs)) throw new Error('"breakpoints" must be a list');
  specs.forEach((spec, i) => checkBreakpointSpec(spec, i, action));

  if (action === 'remove') {
    // VS Code removes breakpoints by identity: the objects it already holds,
    // not new ones built from the same file and line (those match nothing).
    const existing = vscode.debug.breakpoints;
    const doomed = new Set();
    const notFound = [];
    for (const spec of specs) {
      const matches = existing.filter((bp) => matchesSpec(bp, spec));
      if (matches.length === 0) notFound.push(spec);
      for (const bp of matches) doomed.add(bp);
    }
    if (doomed.size) vscode.debug.removeBreakpoints([...doomed]);
    return {
      ok: true,
      removed: doomed.size,
      notFound,
      breakpoints: vscode.debug.breakpoints.map(describeBreakpoint),
    };
  }

  const created = specs.map(makeBreakpoint);
  // Setting a breakpoint where one already is replaces it (a new condition,
  // say) instead of stacking a second one on the same line.
  const replaced = vscode.debug.breakpoints.filter((bp) => specs.some((spec) => matchesSpec(bp, spec)));
  if (replaced.length) vscode.debug.removeBreakpoints(replaced);
  vscode.debug.addBreakpoints(created);
  return {
    ok: true,
    replaced: replaced.length,
    breakpoints: vscode.debug.breakpoints.map(describeBreakpoint),
  };
}

function checkBreakpointSpec(spec, i, action) {
  if (!spec || typeof spec !== 'object' || Array.isArray(spec)) {
    throw new Error(`breakpoints[${i}] must be an object`);
  }
  if (action === 'remove' && spec.id !== undefined && spec.id !== null) {
    if (typeof spec.id !== 'string' && typeof spec.id !== 'number') {
      throw new Error(`breakpoints[${i}].id must be a string`);
    }
    return;
  }
  if (spec.functionName !== undefined && spec.functionName !== null) {
    if (typeof spec.functionName !== 'string' || !spec.functionName.trim()) {
      throw new Error(`breakpoints[${i}].functionName must be a non-empty string`);
    }
    return;
  }
  if (typeof spec.file !== 'string' || !spec.file.trim() || !Number.isInteger(spec.line) || spec.line < 1) {
    throw new Error(
      `breakpoints[${i}] needs either "functionName", or "file" plus a "line" of 1 or more` +
        (action === 'remove' ? ', or an "id" from the breakpoint list' : '')
    );
  }
}

/** An absolute path for a breakpoint's file; relative ones are taken from the first workspace folder. */
function resolveFile(file) {
  if (path.isAbsolute(file)) return file;
  const folders = vscode.workspace.workspaceFolders || [];
  return folders.length ? path.join(folders[0].uri.fsPath, file) : path.resolve(file);
}

function sameFile(a, b) {
  const left = path.normalize(a);
  const right = path.normalize(b);
  // Windows and macOS file systems are case-insensitive by default.
  if (process.platform === 'win32' || process.platform === 'darwin') {
    return left.toLowerCase() === right.toLowerCase();
  }
  return left === right;
}

function matchesSpec(bp, spec) {
  if (spec.id !== undefined && spec.id !== null) return String(bp.id) === String(spec.id);
  if (spec.functionName) {
    return bp instanceof vscode.FunctionBreakpoint && bp.functionName === spec.functionName;
  }
  if (!(bp instanceof vscode.SourceBreakpoint)) return false;
  return (
    bp.location.range.start.line + 1 === spec.line &&
    sameFile(bp.location.uri.fsPath, vscode.Uri.file(resolveFile(spec.file)).fsPath)
  );
}

function makeBreakpoint(spec) {
  if (spec.functionName) {
    return new vscode.FunctionBreakpoint(
      spec.functionName,
      spec.enabled !== false,
      spec.condition,
      spec.hitCondition,
      spec.logMessage
    );
  }
  const uri = vscode.Uri.file(resolveFile(spec.file));
  const position = new vscode.Position(spec.line - 1, 0);
  return new vscode.SourceBreakpoint(
    new vscode.Location(uri, position),
    spec.enabled !== false,
    spec.condition,
    spec.hitCondition,
    spec.logMessage
  );
}

function describeBreakpoint(bp) {
  const base = {
    id: bp.id,
    enabled: bp.enabled,
    condition: bp.condition,
    hitCondition: bp.hitCondition,
    logMessage: bp.logMessage,
  };
  if (bp instanceof vscode.SourceBreakpoint) {
    base.kind = 'source';
    base.file = bp.location.uri.fsPath;
    base.line = bp.location.range.start.line + 1;
  } else if (bp instanceof vscode.FunctionBreakpoint) {
    base.kind = 'function';
    base.functionName = bp.functionName;
  } else {
    base.kind = 'other';
  }
  return base;
}

// ---------------------------------------------------------------------------
// HTTP plumbing
// ---------------------------------------------------------------------------

function sendJson(res, status, payload) {
  const text = JSON.stringify(payload);
  res.writeHead(status, {
    'Content-Type': 'application/json',
    'Content-Length': Buffer.byteLength(text),
    'Cache-Control': 'no-store',
  });
  res.end(text);
}

function readBody(req) {
  return new Promise((resolve, reject) => {
    const chunks = [];
    let total = 0;
    req.on('data', (chunk) => {
      total += chunk.length;
      if (total > MAX_BODY) {
        reject(new Error('request body too large'));
        req.destroy();
        return;
      }
      chunks.push(chunk);
    });
    req.on('end', () => {
      const raw = Buffer.concat(chunks).toString('utf8');
      if (!raw) return resolve({});
      try {
        resolve(JSON.parse(raw));
      } catch (err) {
        reject(new Error(`invalid JSON body: ${err.message}`));
      }
    });
    req.on('error', reject);
  });
}

function authorized(req) {
  const header = req.headers['authorization'] || '';
  const provided = header.startsWith('Bearer ') ? header.slice(7) : '';
  const a = Buffer.from(provided);
  const b = Buffer.from(token);
  return a.length === b.length && crypto.timingSafeEqual(a, b);
}

async function dispatch(req, url, body) {
  const route = url.pathname;
  switch (route) {
    case '/status':
      return routeStatus();
    case '/request':
      return routeRequest(body);
    case '/events':
      return routeEvents(url.searchParams);
    case '/output':
      return routeOutput(url.searchParams);
    case '/configs':
      return routeConfigs();
    case '/editor':
      return routeEditor(url.searchParams);
    case '/problems':
      return routeProblems(url.searchParams);
    case '/launch':
      return routeLaunch(body);
    case '/stop':
      return routeStop(body);
    case '/breakpoints':
      return routeBreakpoints(req.method, body);
    default:
      throw Object.assign(new Error(`unknown route ${route}`), { status: 404 });
  }
}

async function handleRequest(req, res) {
  try {
    if (!authorized(req)) {
      return sendJson(res, 401, { ok: false, error: 'bad or missing bearer token' });
    }
    const url = new URL(req.url, 'http://localhost');
    let body = {};
    if (req.method === 'POST') body = await readBody(req);
    const payload = await dispatch(req, url, body);
    sendJson(res, 200, payload);
  } catch (err) {
    const status = (err && err.status) || 400;
    log(`error: ${(err && err.stack) || err}`);
    sendJson(res, status, {
      ok: false,
      error: String((err && err.message) || err),
    });
  }
}

// ---------------------------------------------------------------------------
// server lifecycle
// ---------------------------------------------------------------------------

function bridgeDir() {
  return path.join(os.homedir(), '.buddy-debugger', 'bridges');
}

function socketPathFor() {
  const key = crypto
    .createHash('sha1')
    .update(String(process.pid) + (vscode.workspace.name || ''))
    .digest('hex')
    .slice(0, 12);
  // Socket paths are limited to ~104 bytes; keep this short and in /tmp.
  return path.join(os.tmpdir(), `buddy-debugger-${key}.sock`);
}

function writeDiscovery() {
  const dir = bridgeDir();
  fs.mkdirSync(dir, { recursive: true, mode: 0o700 });
  discoveryFile = path.join(dir, `${process.pid}.json`);
  const info = {
    pid: process.pid,
    token,
    transport,
    startedAt: Date.now(),
    workspaceName: vscode.workspace.name || null,
    workspaceFolders: (vscode.workspace.workspaceFolders || []).map(
      (f) => f.uri.fsPath
    ),
  };
  if (transport === 'unix') info.socketPath = address;
  else {
    info.host = '127.0.0.1';
    info.port = address;
  }
  fs.writeFileSync(discoveryFile, JSON.stringify(info, null, 2), { mode: 0o600 });
  log(`discovery file: ${discoveryFile}`);
}

function removeDiscovery() {
  if (!discoveryFile) return;
  try {
    fs.unlinkSync(discoveryFile);
  } catch (_) {
    /* already gone */
  }
  discoveryFile = '';
}

async function startServer() {
  const config = vscode.workspace.getConfiguration('buddyDebuggerBridge');
  if (!config.get('enabled', true)) {
    log('bridge disabled by setting');
    return;
  }

  token = crypto.randomBytes(32).toString('hex');
  const preference = config.get('transport', 'auto');
  const useUnix =
    preference === 'unix' || (preference === 'auto' && process.platform !== 'win32');

  server = http.createServer(handleRequest);
  // Long-poll /events holds connections open; don't let Node time them out.
  server.timeout = 0;
  server.keepAliveTimeout = 75 * 1000;
  server.headersTimeout = 80 * 1000;

  await new Promise((resolve, reject) => {
    server.once('error', reject);
    if (useUnix) {
      transport = 'unix';
      const socketPath = socketPathFor();
      try {
        fs.unlinkSync(socketPath);
      } catch (_) {
        /* no stale socket */
      }
      server.listen(socketPath, () => {
        try {
          fs.chmodSync(socketPath, 0o600);
        } catch (err) {
          log(`could not chmod socket: ${err}`);
        }
        address = socketPath;
        resolve();
      });
    } else {
      transport = 'tcp';
      server.listen(config.get('port', 0) || 0, '127.0.0.1', () => {
        address = server.address().port;
        resolve();
      });
    }
  });

  writeDiscovery();
  log(`bridge listening on ${transport}:${address}`);
  updateStatusBar();
}

async function stopServer() {
  removeDiscovery();
  if (server) {
    await new Promise((resolve) => server.close(resolve));
    if (transport === 'unix' && typeof address === 'string') {
      try {
        fs.unlinkSync(address);
      } catch (_) {
        /* already gone */
      }
    }
    server = null;
  }
  // Release anyone blocked in a long poll.
  const pending = waiters;
  waiters = [];
  for (const resolve of pending) resolve();
}

function updateStatusBar() {
  if (!statusBar) return;
  if (server) {
    statusBar.text = '$(debug-alt) Buddy Debugger';
    statusBar.tooltip = `Buddy Debugger Bridge listening on ${transport}:${address}`;
    statusBar.show();
  } else {
    statusBar.hide();
  }
}

// ---------------------------------------------------------------------------
// activation
// ---------------------------------------------------------------------------

function activate(context) {
  output = vscode.window.createOutputChannel('Buddy Debugger Bridge');
  context.subscriptions.push(output);

  statusBar = vscode.window.createStatusBarItem(
    vscode.StatusBarAlignment.Right,
    100
  );
  context.subscriptions.push(statusBar);

  context.subscriptions.push(
    vscode.debug.registerDebugAdapterTrackerFactory('*', trackerFactory())
  );

  context.subscriptions.push(vscode.tasks.onDidStartTaskProcess(taskStarted));
  context.subscriptions.push(vscode.tasks.onDidEndTaskProcess(taskEnded));

  context.subscriptions.push(
    vscode.debug.onDidStartDebugSession((session) => {
      ended.delete(session.id);
      stateOf(session);
      pushEvent('sessionStarted', {
        sessionId: session.id,
        name: session.name,
        type: session.type,
      });
    })
  );

  context.subscriptions.push(
    vscode.debug.onDidTerminateDebugSession((session) => {
      ended.add(session.id);
      sessions.delete(session.id);
      capabilities.delete(session.id);
      inflight.delete(session.id);
      stopEpochs.delete(session.id);
      uiThreads.delete(session.id);
      processes.delete(session.id);
      pushEvent('sessionTerminated', { sessionId: session.id, name: session.name });
    })
  );

  context.subscriptions.push(
    vscode.commands.registerCommand('buddyDebuggerBridge.showStatus', () => {
      const where = server ? `${transport}:${address}` : 'not running';
      vscode.window.showInformationMessage(
        `Buddy Debugger Bridge ${VERSION}: ${where} | sessions: ${sessions.size}`
      );
      if (output) output.show();
    })
  );

  context.subscriptions.push(
    vscode.commands.registerCommand('buddyDebuggerBridge.copyEndpoint', async () => {
      await vscode.env.clipboard.writeText(
        JSON.stringify({ transport, address, token, discoveryFile }, null, 2)
      );
      vscode.window.showInformationMessage('Buddy Debugger Bridge endpoint copied.');
    })
  );

  context.subscriptions.push(
    vscode.commands.registerCommand('buddyDebuggerBridge.restart', async () => {
      await stopServer();
      await startServer();
      vscode.window.showInformationMessage('Buddy Debugger Bridge restarted.');
    })
  );

  startServer().catch((err) => {
    log(`failed to start: ${(err && err.stack) || err}`);
    vscode.window.showErrorMessage(`Buddy Debugger Bridge failed to start: ${err}`);
  });
}

function deactivate() {
  return stopServer();
}

module.exports = { activate, deactivate };
