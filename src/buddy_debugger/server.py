"""MCP stdio server exposing the GDB and VS Code debugger tool surfaces.

This is a thin adapter: it declares the tool schemas and routes calls to
`buddy_debugger.tools.Debugger` (standalone GDB) and `buddy_debugger.vscode_bridge`
(the live VS Code session).

The surface is 8 dispatcher tools -- the same four groups on each backend,
`{gdb,vsc}_{session,exec,breakpoint,inspect}` -- not one tool per operation:
each takes an `operation` enum plus that operation's own fields.
`allOf`/`if`/`then` branches on `operation` still enforce per-operation
`required` fields the same way separate tools would -- see `_dispatch_tool`.
Grouped by what the operations *do* (session lifecycle, execution control,
breakpoint management, read-only inspection), not forced together just to
hit a lower number: those four are different enough in shape and intent that
cramming them into fewer tools would make both the code and the model's job
harder, not easier. Where both backends share an operation they share its
name and field names too (`step`, `finish`, `program_output`, `address`, ...).
"""

from __future__ import annotations

import asyncio
import io
import json
import os
import sys
import traceback
from typing import Any

import anyio

from mcp.server import Server
from mcp.server.stdio import stdio_server
from mcp.types import TextContent, Tool

from .guard import reject_non_finite
from .session import GdbError, GdbStartupError
from .tools import Debugger
from . import __version__
from .vscode_bridge import BridgeError, VSCodeDebugger

# -- configuration (environment variables this server reads) ------------------

ENV_GDB_PATH = "GDB_PATH"  #: gdb binary path/name. Default: "gdb" (must be on PATH).
ENV_WORKSPACE = "BUDDY_DEBUGGER_WORKSPACE"  #: Prefer the vsc bridge whose workspace matches this path. Default: none.
ENV_VSCODE_HEX = "BUDDY_DEBUGGER_VSCODE_HEX"  #: "0" leaves vsc_* sessions in decimal. Default: hex, matching gdb_*.
ENV_TOOLS = "BUDDY_DEBUGGER_TOOLS"  #: "gdb" | "vscode" | "all" -- which tool families to expose. Default: "all".

# -- schema-dispatch machinery --------------------------------------------------

SESSION_PROP = {
    "type": "string",
    "default": "default",
    "description": "Session name. Omit unless you deliberately run several targets at once.",
}


def _dispatch_tool(
    name: str,
    description: str,
    operations: dict[str, dict[str, Any]],
    *,
    with_session: bool = True,
) -> Tool:
    """Build one MCP tool that dispatches on an `operation` enum.

    `operations` maps operation name -> {"description", "properties",
    "required"}. Every operation's fields are declared once in the merged
    top-level `properties` (so nothing is repeated per branch); `allOf` with
    one `if`/`then` per operation is what still enforces that operation's
    `required` fields, exactly as a separate per-operation tool would.
    """
    properties: dict[str, Any] = {"session": SESSION_PROP} if with_session else {}
    properties["operation"] = {
        "type": "string",
        "enum": list(operations),
        "description": "\n".join(
            f"{op}: {spec['description']}" for op, spec in operations.items()
        ),
    }
    for spec in operations.values():
        properties.update(spec.get("properties", {}))

    all_of = [
        {
            "if": {"properties": {"operation": {"const": op}}},
            "then": {"required": ["operation", *spec.get("required", [])]},
        }
        for op, spec in operations.items()
    ]

    return Tool(
        name=name,
        description=description,
        inputSchema={
            "type": "object",
            "properties": properties,
            "required": ["operation"],
            "allOf": all_of,
        },
    )


def _real_cancellation(exc: BaseException) -> bool:
    """True if `exc` is this task being cancelled, not a stray CancelledError.

    A CancelledError can also *escape* from awaited code -- a future that
    something else cancelled, a helper task torn down -- without anyone
    cancelling the tool call itself. Letting that one propagate kills the
    server's task group, i.e. the whole MCP session, for what is really one
    failed request. Python 3.11+ can tell the two apart; on 3.10 there is no
    way to, so treat it as real and let it propagate.
    """
    if not isinstance(exc, asyncio.CancelledError):
        return False
    task = asyncio.current_task()
    cancelling = getattr(task, "cancelling", None)
    return cancelling is None or task is None or cancelling() > 0


#: Longest error message handed back; an exception can carry megabytes.
MAX_ERROR_TEXT = 8_000


def _text(exc: BaseException) -> str:
    """str(exc), even when its __str__ is broken, cut to MAX_ERROR_TEXT."""
    try:
        text = str(exc)
    except Exception:  # noqa: BLE001 -- a message we cannot render is still an error
        text = f"<{type(exc).__name__} with an unprintable message>"
    if len(text) > MAX_ERROR_TEXT:
        text = text[:MAX_ERROR_TEXT] + f"... ({len(text) - MAX_ERROR_TEXT} more characters)"
    return text


def _describe_failure(name: str, exc: BaseException) -> dict[str, Any]:
    """The error payload for an exception no handler anticipated."""
    kind = type(exc).__name__
    detail = _text(exc) or kind
    if isinstance(exc, NotImplementedError):
        message = (
            f"{name} asked for something that is not implemented here: {detail}"
        )
    else:
        message = f"{name} failed unexpectedly ({kind}): {detail}"
    return {
        "error": message,
        "tool": name,
        "type": kind,
        "hint": "Only this call failed; the debugger server is still running.",
    }


_JSON_TYPES: dict[str, tuple[type, ...]] = {
    "string": (str,),
    "integer": (int,),
    "number": (int, float),
    "boolean": (bool,),
    "array": (list,),
    "object": (dict,),
}

#: Session names are dictionary keys echoed back in results; keep them sane.
MAX_SESSION_NAME = 128


def _type_ok(value: Any, spec: dict[str, Any]) -> bool:
    expected = spec.get("type")
    if expected is None:
        return True
    if isinstance(value, bool) and expected != "boolean":
        return False  # bool is an int subclass; true is not a count
    if expected == "integer" and isinstance(value, float):
        return value.is_integer()
    return isinstance(value, _JSON_TYPES.get(expected, (object,)))


def _check_arguments(tool: Tool, args: dict[str, Any]) -> None:
    """Type-check arguments against the tool's own schema, in place.

    mcp>=1.11 validates against inputSchema before calling us; mcp 1.10 does
    not, and there a wrong-typed value used to flow straight through --
    `wait_for_stop: "false"` is truthy, so it would wait. Checking here makes
    both SDK lines behave the same. A null for an optional field means
    "not given", which is how many clients spell an omitted argument.
    """
    properties = tool.inputSchema.get("properties", {})
    for key in [k for k, v in args.items() if v is None and k != "operation"]:
        del args[key]
    for key, value in args.items():
        spec = properties.get(key)
        if spec is None:
            continue  # the operation's own signature rejects it, by name
        if not _type_ok(value, spec):
            raise ValueError(
                f"{key} must be of type {spec.get('type')}, got {type(value).__name__}"
            )
        if "enum" in spec and value not in spec["enum"]:
            choices = ", ".join(repr(c) for c in spec["enum"])
            raise ValueError(f"{key} must be one of {choices}; got {value!r}"[:300])
        items = spec.get("items")
        if isinstance(value, list) and isinstance(items, dict):
            for i, item in enumerate(value):
                if not _type_ok(item, items):
                    raise ValueError(
                        f"{key}[{i}] must be of type {items.get('type')}, "
                        f"got {type(item).__name__}"
                    )


def _session_name(value: Any) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError("session must be a non-empty string")
    if len(value) > MAX_SESSION_NAME or any(ord(c) < 32 or ord(c) == 127 for c in value):
        raise ValueError(
            f"session must be a single-line name of at most {MAX_SESSION_NAME} characters"
        )
    return value


def _pop_operation(name: str, args: dict[str, Any]) -> str:
    """Pull `operation` out of the call args.

    The schema's own `required: ["operation"]` should always catch a missing
    one before this runs; this is only a defensive backstop against a client
    that skips validation, so it fails as a clean ValueError rather than a
    raw KeyError leaking dispatch internals.
    """
    operation = args.pop("operation", None)
    if not operation:
        raise ValueError(f"{name}: 'operation' is required")
    if not isinstance(operation, str):
        raise ValueError(
            f"{name}: 'operation' must be a string, got {type(operation).__name__}"
        )
    return operation


# ==============================================================================
# gdb_* -- the standalone GDB backend
# ==============================================================================

# -- gdb_session ----------------------------------------------------------------

#: Shared by gdb_session start and connect: settings for a non-host CPU.
_CROSS_TARGET_PROPS: dict[str, Any] = {
    "gdb_path": {
        "type": "string",
        "description": (
            "gdb executable for this session, e.g. 'gdb-multiarch' or 'arm-none-eabi-gdb'. "
            "Defaults to GDB_PATH, else 'gdb' -- which usually knows only the host CPU."
        ),
    },
    "architecture": {
        "type": "string",
        "description": (
            "Target CPU when gdb cannot tell from the binary: 'arm', 'armv7e-m', 'aarch64', "
            "'riscv:rv32', 'i386:x86-64', ... ('auto' to reset). Needs a gdb built for it."
        ),
    },
    "endian": {"type": "string", "enum": ["auto", "little", "big"], "description": "Target byte order."},
    "sysroot": {
        "type": "string",
        "description": "Local copy of the target's root filesystem, for its shared libraries.",
    },
}

GDB_SESSION_OPS: dict[str, dict[str, Any]] = {
    "start": {
        "description": "Start a GDB session, optionally loading a binary. Call this before any other gdb_* operation.",
        "properties": {
            "binary": {
                "type": "string",
                "description": (
                    "Path to an executable. Meaning depends on operation: the "
                    "program to run (start), extra symbol source (attach), the "
                    "program on the remote target (connect), or the program "
                    "that produced the core (load_core)."
                ),
            },
            "args": {
                "type": "array",
                "items": {"type": "string"},
                "description": "Command-line arguments for the program.",
            },
            "cwd": {"type": "string", "description": "Working directory for GDB."},
            "use_init_file": {
                "type": "boolean",
                "default": False,
                "description": "Load ~/.gdbinit (pretty printers etc). Off by default for reproducibility.",
            },
            **_CROSS_TARGET_PROPS,
        },
        "required": [],
    },
    "stop": {
        "description": "End the session. Detaches by default, leaving an attached process running; pass kill=true to terminate the inferior.",
        "properties": {
            "kill": {
                "type": "boolean",
                "default": False,
                "description": "Kill the inferior instead of detaching.",
            },
        },
        "required": [],
    },
    "status": {
        "description": "Where is the debuggee now: running or stopped, current frame, source context.",
        "properties": {},
        "required": [],
    },
    "attach": {
        "description": "Attach to a running process by PID. Opens a session if none is running. STOPS the target process until you continue it, and requires ptrace permission.",
        "properties": {
            "pid": {"type": "integer", "description": "PID of the process to attach to."},
        },
        "required": ["pid"],
    },
    "connect": {
        "description": (
            "Connect to a remote target -- gdbserver, OpenOCD, J-Link, pyOCD, QEMU's gdbstub -- "
            "for embedded and cross-architecture debugging (ARM, AArch64, RISC-V, ...). Opens a "
            "session if none is running. The target halts on connect; then use gdb_exec as usual. "
            "Pass the cross gdb as gdb_path (gdb-multiarch, arm-none-eabi-gdb) unless GDB_PATH is set."
        ),
        "properties": {
            "target": {
                "type": "string",
                "description": "What `target remote` takes: 'localhost:3333', '192.168.1.5:2345', '/dev/ttyUSB0', or '| command'.",
            },
            "extended": {
                "type": "boolean",
                "default": False,
                "description": "Use `target extended-remote` (gdbserver --multi), where gdb_exec run can start programs.",
            },
            "download": {
                "type": "boolean",
                "default": False,
                "description": "Load the binary onto the target after connecting (gdb's `load`; flashes an MCU).",
            },
            "timeout": {"type": "number", "default": 30, "description": "Seconds to wait for the connection."},
        },
        "required": ["target"],
    },
    "load_core": {
        "description": "Load a core dump for post-mortem analysis and return the crash backtrace. Opens a session if none is running.",
        "properties": {
            "core": {"type": "string", "description": "Path to the core file."},
        },
        "required": ["binary", "core"],
    },
    "record": {
        "description": (
            "Start or stop recording execution history (process record-and-replay), "
            "required before gdb_exec(operation='reverse-*') will work. Real overhead: "
            "turn it on only when needed, and only after stepping past any call into "
            "code with no line info (e.g. strlen) -- gdb_exec can hang for minutes "
            "single-stepping through one of those while recording is active."
        ),
        "properties": {
            "action": {"type": "string", "enum": ["start", "stop"], "default": "start"},
            "method": {
                "type": "string",
                "description": "Recording method, e.g. 'full' (default) or 'btrace'. Omit for GDB's default.",
            },
        },
        "required": [],
    },
}


async def _dispatch_gdb_session(
    dbg: Debugger, operation: str, session: str, args: dict[str, Any]
) -> dict[str, Any]:
    match operation:
        case "start":
            return await dbg.start(session=session, **args)
        case "stop":
            return await dbg.stop(session=session, **args)
        case "status":
            return await dbg.status(session=session)
        case "attach":
            return await dbg.attach(session=session, **args)
        case "connect":
            return await dbg.connect(session=session, **args)
        case "load_core":
            return await dbg.load_core(session=session, **args)
        case "record":
            return await dbg.record(session=session, **args)
        case _:
            raise ValueError(f"Unknown gdb_session operation: {operation!r}")


# -- gdb_exec ---------------------------------------------------------------------

#: Shared by the resume operations on both backends.
_WAIT_FOR_STOP = {
    "type": "boolean",
    "default": True,
    "description": (
        "false: return as soon as the program is moving, without waiting for it to stop. "
        "Halt it later with interrupt/pause, or collect the stop with wait_stop."
    ),
}

#: Forwarded straight to Debugger.step()'s STEP_KINDS.
_GDB_STEP_KINDS = ("step", "next", "finish", "stepi", "nexti", "until", "return")
#: ...and to Debugger.reverse()'s REVERSE_KINDS, prefixed "reverse-".
_GDB_REVERSE_KINDS = ("continue", "step", "next", "finish")

GDB_EXEC_OPS: dict[str, dict[str, Any]] = {
    "run": {
        "description": "Run the loaded program from the start. Waits until it stops or exits.",
        "properties": {
            "args": {"type": "array", "items": {"type": "string"}},
            "stop_at_main": {
                "type": "boolean",
                "default": True,
                "description": "Break at main immediately, so you can set breakpoints on lazily-loaded symbols.",
            },
            "timeout": {"type": "number", "default": 30, "description": "Seconds to wait for a stop."},
            "wait_for_stop": _WAIT_FOR_STOP,
        },
        "required": [],
    },
    "continue": {
        "description": (
            "Resume execution and wait for the next stop. If it returns state=running, the program "
            "did not stop within the timeout. With wait_for_stop=false it returns at once; then "
            "interrupt or wait_stop."
        ),
        "properties": {
            "timeout": {"type": "number", "default": 30, "description": "Seconds to wait for a stop."},
            "wait_for_stop": _WAIT_FOR_STOP,
        },
        "required": [],
    },
    "interrupt": {
        "description": (
            "Halt a running program so you can inspect it -- also one resumed with "
            "wait_for_stop=false, or still running after a continue timed out."
        ),
        "properties": {"timeout": {"type": "number", "default": 10, "description": "Seconds to wait for it to halt."}},
        "required": [],
    },
    "trace": {
        "description": (
            "Watch values change over many hits without stopping for each: runs the program, "
            "records `expressions` every time it reaches `location`, and returns one table. Use it "
            "instead of repeated breakpoint/eval/continue calls. The program must be started and "
            "stopped. Ends after max_hits, when anything else stops the program, or on timeout "
            "(which halts it); `ended` says which. Leaves the program stopped and removes its own "
            "breakpoint."
        ),
        "properties": {
            "location": {"type": "string", "description": "e.g. 'foo.c:42', 'parse_header', '*0x400ab0'"},
            "expressions": {
                "type": "array",
                "items": {"type": "string"},
                "description": "C/C++ expressions to record at each hit, e.g. ['i', 'buf->len'].",
            },
            "max_hits": {"type": "integer", "default": 20, "description": "Stop after this many hits (at most 1000)."},
            "condition": {"type": "string", "description": "Only record hits where this expression is true."},
            "timeout": {"type": "number", "default": 60, "description": "Seconds for the whole trace."},
        },
        "required": ["location", "expressions"],
    },
    "wait_stop": {
        "description": "Wait for the next stop of a program that is running (after wait_for_stop=false, or a timed-out continue).",
        "properties": {"timeout": {"type": "number", "default": 60}},
        "required": [],
    },
    **{
        kind: {
            "description": {
                "step": "Single-step into calls.",
                "next": "Single-step over calls.",
                "finish": "Run until the current frame returns.",
                "stepi": "Step one machine instruction, into calls.",
                "nexti": "Step one machine instruction, over calls.",
                "until": "Run until a line greater than the current one is reached (escapes a loop).",
                "return": "Force the current frame to return immediately.",
            }[kind],
            "properties": {
                "count": {"type": "integer", "default": 1, "description": "Repeat this many times."},
                "timeout": {"type": "number", "default": 30},
            },
            "required": [],
        }
        for kind in _GDB_STEP_KINDS
    },
    **{
        f"reverse-{kind}": {
            "description": (
                f"Run backward: {'to the previous stop' if kind == 'continue' else kind + ', backward'}. "
                "Undo execution to see how a bad value got there, instead of reproducing the bug from "
                "the start. Requires gdb_session(operation='record', action='start') first. Same result "
                "shape as the forward operations, including the locals diff -- 'new' is where execution "
                "is heading (backward), 'old' is where it just was."
            ),
            "properties": {
                "count": {"type": "integer", "default": 1, "description": "Repeat this many times."},
                "timeout": {"type": "number", "default": 30},
            },
            "required": [],
        }
        for kind in _GDB_REVERSE_KINDS
    },
}


async def _dispatch_gdb_exec(
    dbg: Debugger, operation: str, session: str, args: dict[str, Any]
) -> dict[str, Any]:
    if operation == "run":
        return await dbg.run(session=session, **args)
    if operation == "continue":
        return await dbg.cont(session=session, **args)
    if operation == "interrupt":
        return await dbg.interrupt(session=session, **args)
    if operation == "wait_stop":
        return await dbg.wait_stop(session=session, **args)
    if operation == "trace":
        return await dbg.trace(session=session, **args)
    if operation in _GDB_STEP_KINDS:
        return await dbg.step(operation, session=session, **args)
    if operation.startswith("reverse-"):
        return await dbg.reverse(operation[len("reverse-") :], session=session, **args)
    raise ValueError(f"Unknown gdb_exec operation: {operation!r}")


# -- gdb_breakpoint -----------------------------------------------------------------

_CONDITION_EVALUATION = {
    "type": "string",
    "enum": ["auto", "host", "target"],
    "description": (
        "Who evaluates breakpoint conditions (session-wide): 'target' sends them to a remote "
        "stub such as gdbserver, so a false condition never stops the target -- far faster on "
        "a hot path. gdb falls back to 'host' with a warning when the target cannot do it."
    ),
}

GDB_BREAKPOINT_OPS: dict[str, dict[str, Any]] = {
    "set": {
        "description": "Create a breakpoint at a function, file:line, or *address.",
        "properties": {
            "location": {"type": "string", "description": "e.g. 'main', 'foo.c:42', '*0x400ab0'"},
            "condition": {"type": "string", "description": "Only stop when this expression is true."},
            "temporary": {"type": "boolean", "default": False, "description": "Delete after first hit."},
            "ignore_count": {"type": "integer", "description": "Skip this many hits before stopping."},
            "condition_evaluation": _CONDITION_EVALUATION,
        },
        "required": ["location"],
    },
    "watch": {
        "description": "Create a watchpoint that stops when an expression's value changes.",
        "properties": {
            "expression": {"type": "string"},
            "kind": {"type": "string", "enum": ["write", "read", "access"], "default": "write"},
        },
        "required": ["expression"],
    },
    "list": {
        "description": "List all breakpoints and watchpoints with their hit counts.",
        "properties": {},
        "required": [],
    },
    "delete": {
        "description": "Delete a breakpoint by number.",
        "properties": {"number": {"type": "integer"}},
        "required": ["number"],
    },
    "enable": {
        "description": "Enable a breakpoint by number, without deleting it.",
        "properties": {"number": {"type": "integer"}},
        "required": ["number"],
    },
    "disable": {
        "description": "Disable a breakpoint by number, without deleting it.",
        "properties": {"number": {"type": "integer"}},
        "required": ["number"],
    },
    "modify": {
        "description": (
            "Change an existing breakpoint's condition or ignore count in place, "
            "without deleting and recreating it (which would lose its number and "
            "accumulated hit count). condition=\"\" clears the condition; "
            "ignore_count=0 clears the ignore count."
        ),
        "properties": {
            "number": {"type": "integer"},
            "condition": {"type": "string", "description": "Only stop when this expression is true."},
            "ignore_count": {"type": "integer", "description": "Skip this many hits before stopping."},
            "condition_evaluation": _CONDITION_EVALUATION,
        },
        "required": ["number"],
    },
}


async def _dispatch_gdb_breakpoint(
    dbg: Debugger, operation: str, session: str, args: dict[str, Any]
) -> dict[str, Any]:
    match operation:
        case "set":
            return await dbg.set_breakpoint(session=session, **args)
        case "watch":
            return await dbg.set_watchpoint(session=session, **args)
        case "list":
            return await dbg.list_breakpoints(session=session)
        case "delete":
            return await dbg.delete_breakpoint(session=session, **args)
        case "enable":
            return await dbg.enable_breakpoint(session=session, enabled=True, **args)
        case "disable":
            return await dbg.enable_breakpoint(session=session, enabled=False, **args)
        case "modify":
            return await dbg.modify_breakpoint(session=session, **args)
        case _:
            raise ValueError(f"Unknown gdb_breakpoint operation: {operation!r}")


# -- gdb_inspect --------------------------------------------------------------------

#: Same fields on both backends.
_TRIAGE_PROPS: dict[str, Any] = {
    "frames": {
        "type": "integer",
        "default": 5,
        "description": "How many frames (those with source) get their locals.",
    },
    "max_threads": {"type": "integer", "default": 20, "description": "How many other threads to list."},
}

GDB_INSPECT_OPS: dict[str, dict[str, Any]] = {
    "triage": {
        "description": (
            "BEST FIRST CALL on a crash, an abort or a core dump. In one answer: signal and faulting "
            "address, backtrace with locals, source, the faulting instruction, registers, and where "
            "the other threads are."
        ),
        "properties": _TRIAGE_PROPS,
        "required": [],
    },
    "backtrace": {
        "description": "Call stack of the current (or given) thread.",
        "properties": {
            "limit": {"type": "integer", "default": 30},
            "full": {"type": "boolean", "default": False, "description": "Include local variables."},
            "thread_id": {"type": "integer", "description": "Thread id; defaults to current."},
        },
        "required": [],
    },
    "frame": {
        "description": "Select a stack frame and return its locals, arguments, and source context.",
        "properties": {"level": {"type": "integer", "description": "0 is the innermost frame."}},
        "required": ["level"],
    },
    "eval": {
        "description": (
            "Evaluate a C/C++ expression in the selected frame. Inferior function "
            "calls are blocked unless allow_function_calls=true, because they "
            "really execute inside the target process."
        ),
        "properties": {
            "expression": {"type": "string"},
            "allow_function_calls": {"type": "boolean", "default": False},
        },
        "required": ["expression"],
    },
    "threads": {
        "description": "List all threads with their current frames.",
        "properties": {},
        "required": [],
    },
    "select_thread": {
        "description": "Switch the current thread.",
        "properties": {"thread_id": {"type": "integer"}},
        "required": ["thread_id"],
    },
    "registers": {
        "description": "Read CPU registers, optionally filtered by name.",
        "properties": {"names": {"type": "array", "items": {"type": "string"}}},
        "required": [],
    },
    "memory": {
        "description": (
            "Dump a range of memory in hex. Reads `count` words of `word_size` "
            "bytes, laid out in rows with an ASCII gutter. word_size follows "
            "GDB's x/ sizes: 4 = word, 8 = giant word. Pointers are 8 bytes on "
            "64-bit targets (x86-64, AArch64) and 4 on 32-bit ones (ARM, RV32)."
        ),
        "properties": {
            "address": {
                "type": "string",
                "description": "Any GDB expression: '0x7fff...', '&buf', '$sp', 'pkt->payload'",
            },
            "count": {"type": "integer", "default": 16, "description": "Number of words to read."},
            "word_size": {
                "type": "integer",
                "enum": [4, 8],
                "default": 8,
                "description": "Bytes per word: 4 = word, 8 = giant word.",
            },
            "per_row": {"type": "integer", "description": "Words per row; defaults to a 16-byte row."},
        },
        "required": ["address"],
    },
    "globals": {
        "description": (
            "List global and file-static variables, optionally with their current "
            "values. Locals-based operations do NOT show globals -- use this to "
            "discover them. Pass a `pattern` regex to narrow the results."
        ),
        "properties": {
            "pattern": {
                "type": "string",
                "description": (
                    "Unanchored regex matched against the name. Anchor it ('^g_') "
                    "or it also matches mid-name and drags in linked-library symbols."
                ),
            },
            "include_values": {"type": "boolean", "default": False},
            "max_results": {"type": "integer", "default": 200},
        },
        "required": [],
    },
    "disassemble": {
        "description": "Disassemble around the current PC or a given location. Returns a flat list of instructions, each annotated with its source line.",
        "properties": {
            "location": {"type": "string"},
            "instruction_count": {"type": "integer", "default": 20},
        },
        "required": [],
    },
    "source": {
        "description": "Show source code at the current location or a given file:line.",
        "properties": {
            "location": {"type": "string"},
            "lines": {"type": "integer", "default": 20},
        },
        "required": [],
    },
    "program_output": {
        "description": "Drain anything the debugged program has written to its stdout/stderr.",
        "properties": {},
        "required": [],
    },
    "raw": {
        "description": "Escape hatch: run an arbitrary GDB CLI command and return its console output. Use when no dedicated operation fits.",
        "properties": {"command": {"type": "string"}},
        "required": ["command"],
    },
}



#: Shared by gdb_inspect and vsc_inspect: the two state-changing operations.
_ALLOW_WRITES = {
    "type": "boolean",
    "default": False,
    "description": "Must be true for write_memory / set_var: they change the live program.",
}


def _write_ops(address_help: str, set_var_note: str) -> dict[str, dict[str, Any]]:
    return {
        "write_memory": {
            "description": (
                "Overwrite raw bytes in the target's memory, then read them back. "
                "Requires allow_writes=true. At most 64 KiB per call."
            ),
            "properties": {
                "address": {"type": "string", "description": address_help},
                "data": {
                    "type": "string",
                    "description": "Bytes in memory order as hex: 'deadbeef', '0x2a000000' or 'de ad'.",
                },
                "allow_writes": _ALLOW_WRITES,
            },
            "required": ["address", "data"],
        },
        "set_var": {
            "description": (
                "Assign a value to a variable, field or element: expression='cfg.retries', "
                "value='5'. Returns the new value. Requires allow_writes=true. " + set_var_note
            ),
            "properties": {
                "expression": {"type": "string"},
                "value": {"type": "string", "description": "The new value, as a C/C++ expression."},
                "allow_writes": _ALLOW_WRITES,
            },
            "required": ["expression", "value"],
        },
    }


GDB_INSPECT_OPS.update(
    _write_ops(
        # Same text as operation=memory: fields share one merged schema entry.
        "Any GDB expression: '0x7fff...', '&buf', '$sp', 'pkt->payload'",
        "Function calls in the value are refused, as in eval.",
    )
)


async def _dispatch_gdb_inspect(
    dbg: Debugger, operation: str, session: str, args: dict[str, Any]
) -> dict[str, Any]:
    match operation:
        case "triage":
            return await dbg.triage(session=session, **args)
        case "backtrace":
            if "thread_id" in args:
                args["thread"] = args.pop("thread_id")
            return await dbg.backtrace(session=session, **args)
        case "frame":
            return await dbg.select_frame(session=session, **args)
        case "eval":
            return await dbg.evaluate(session=session, **args)
        case "threads":
            return await dbg.list_threads(session=session)
        case "select_thread":
            return await dbg.select_thread(session=session, **args)
        case "registers":
            return await dbg.registers(session=session, **args)
        case "memory":
            return await dbg.read_memory(session=session, **args)
        case "write_memory":
            return await dbg.write_memory(session=session, **args)
        case "set_var":
            return await dbg.set_variable(session=session, **args)
        case "globals":
            if "max_results" in args:
                args["limit"] = args.pop("max_results")
            return await dbg.list_globals(session=session, **args)
        case "disassemble":
            if "instruction_count" in args:
                args["count"] = args.pop("instruction_count")
            return await dbg.disassemble(session=session, **args)
        case "source":
            return await dbg.list_source(session=session, **args)
        case "program_output":
            return await dbg.program_output(session=session)
        case "raw":
            return await dbg.raw(session=session, **args)
        case _:
            raise ValueError(f"Unknown gdb_inspect operation: {operation!r}")


TOOLS: list[Tool] = [
    _dispatch_tool(
        "gdb_session",
        "Manage a standalone GDB session's lifecycle: start it, stop it, check its status, attach to a running process, connect to a remote target (gdbserver/OpenOCD/QEMU, any CPU architecture), load a core dump, or toggle execution recording.",
        GDB_SESSION_OPS,
    ),
    _dispatch_tool(
        "gdb_exec",
        "Advance or rewind execution and wait for the next stop. Forward operations: run, continue, trace (record values over many hits), interrupt, wait_stop, step, next, finish, stepi, nexti, until, return. Backward (requires gdb_session record first): reverse-continue, reverse-step, reverse-next, reverse-finish. run/continue accept wait_for_stop=false to return immediately.",
        GDB_EXEC_OPS,
    ),
    _dispatch_tool(
        "gdb_breakpoint",
        "Create, list, or edit breakpoints and watchpoints.",
        GDB_BREAKPOINT_OPS,
    ),
    _dispatch_tool(
        "gdb_inspect",
        "Examine the program: crash triage, stack, locals, expressions, threads, registers, memory, globals, disassembly, source and captured program output. write_memory and set_var change the program and need allow_writes=true; raw runs any gdb command, including shell.",
        GDB_INSPECT_OPS,
    ),
]


async def _dispatch_gdb(
    dbg: Debugger, name: str, session: str, args: dict[str, Any]
) -> dict[str, Any]:
    """Route a gdb_* tool call to its operation's handler."""
    operation = _pop_operation(name, args)
    try:
        match name:
            case "gdb_session":
                return await _dispatch_gdb_session(dbg, operation, session, args)
            case "gdb_exec":
                return await _dispatch_gdb_exec(dbg, operation, session, args)
            case "gdb_breakpoint":
                return await _dispatch_gdb_breakpoint(dbg, operation, session, args)
            case "gdb_inspect":
                return await _dispatch_gdb_inspect(dbg, operation, session, args)
            case _:
                raise ValueError(f"Unknown tool: {name}")
    except TypeError as exc:
        raise TypeError(f"operation={operation!r}: {exc}") from exc


# ==============================================================================
# vsc_* -- the VS Code bridge backend
# ==============================================================================

# -- vsc_session ------------------------------------------------------------------

VSC_SESSION_OPS: dict[str, dict[str, Any]] = {
    "status": {
        "description": (
            "PREFERRED FIRST CALL when the user is debugging in VS Code. Reports "
            "whether a debug session is active, whether it is stopped, and the "
            "current frame with surrounding source. If several processes are "
            "being debugged, `sessions` lists them all."
        ),
        "properties": {},
        "required": [],
    },
    "select": {
        "description": (
            "Choose which process every vsc_* call acts on when several are being "
            "debugged, without changing VS Code's own selection. Omit `session` to "
            "go back to following VS Code's selection. Frame ids and addresses "
            "belong to one process: fetch new ones after switching."
        ),
        "properties": {
            "session": {
                "type": "string",
                "description": "An id, pid or name from operation=status's `sessions`.",
            },
        },
        "required": [],
    },
    "configs": {
        "description": "List the launch.json configurations available in the workspace.",
        "properties": {},
        "required": [],
    },
    "launch": {
        "description": (
            "Start a launch.json configuration -- exactly what pressing F5 does, "
            "including its preLaunchTask, envFile and args. Use this to run the "
            "project after making changes. If the build fails, the error lists the "
            "failed task and the compiler's errors."
        ),
        "properties": {
            "name": {"type": "string", "description": "Configuration name from launch.json."},
            "folder": {"type": "string", "description": "Workspace folder name, for multi-root."},
            "wait_for_stop": {
                "type": "boolean",
                "default": True,
                "description": "Wait for the first breakpoint/exception before returning.",
            },
            "timeout": {"type": "number", "default": 120},
        },
        "required": ["name"],
    },
    "terminate": {
        "description": "Stop the debug session in use; any others keep running.",
        "properties": {},
        "required": [],
    },
}


async def _dispatch_vsc_session(
    vsc: VSCodeDebugger, operation: str, args: dict[str, Any]
) -> dict[str, Any]:
    match operation:
        case "status":
            return await vsc.status()
        case "select":
            return await vsc.select(**args)
        case "configs":
            return await vsc.configs()
        case "launch":
            return await vsc.launch(**args)
        case "terminate":
            return await vsc.terminate()
        case _:
            raise ValueError(f"Unknown vsc_session operation: {operation!r}")


# -- vsc_exec -----------------------------------------------------------------------

#: Forwarded straight to VSCodeDebugger.resume(), which validates the kind itself.
#: Named like gdb_exec's operations; resume() maps them onto DAP requests.
_VSC_RESUME_OPS = ("continue", "next", "step", "finish", "pause")

VSC_EXEC_OPS: dict[str, dict[str, Any]] = {
    **{
        op: {
            "description": {
                "continue": "Resume the program and wait for the next stop (wait_for_stop=false returns at once; then pause or wait_stop). VS Code's own UI shows it running.",
                "next": "Single-step over calls (the DAP 'next' request).",
                "step": "Single-step into calls (the DAP 'stepIn' request).",
                "finish": "Run until the current frame returns (the DAP 'stepOut' request).",
                "pause": "Halt a running program so you can inspect it. Returns at once if it is already stopped.",
            }[op],
            "properties": {
                "thread_id": {"type": "integer"},
                "timeout": {"type": "number", "default": 30},
                **({} if op == "pause" else {"wait_for_stop": _WAIT_FOR_STOP}),
            },
            "required": [],
        }
        for op in _VSC_RESUME_OPS
    },
    "wait_stop": {
        "description": "Block until the program hits a breakpoint, crashes, or exits; returns at once if it is already stopped. Use after launching a program that runs for a while.",
        "properties": {"timeout": {"type": "number", "default": 60}},
        "required": [],
    },
}


async def _dispatch_vsc_exec(
    vsc: VSCodeDebugger, operation: str, args: dict[str, Any]
) -> dict[str, Any]:
    if operation == "wait_stop":
        return await vsc.wait_stop(**args)
    if operation in _VSC_RESUME_OPS:
        return await vsc.resume(operation, **args)
    raise ValueError(f"Unknown vsc_exec operation: {operation!r}")


# -- vsc_inspect --------------------------------------------------------------------

VSC_INSPECT_OPS: dict[str, dict[str, Any]] = {
    "triage": {
        "description": (
            "BEST FIRST CALL on a crash or exception. In one answer: stop reason, backtrace with "
            "locals, source, and where the other threads are; under cppdbg/gdb also the faulting "
            "address and registers."
        ),
        "properties": _TRIAGE_PROPS,
        "required": [],
    },
    "threads": {
        "description": "List threads in the VS Code debug session.",
        "properties": {},
        "required": [],
    },
    "backtrace": {
        "description": "Call stack of the stopped thread, with frame ids for operation=frame.",
        "properties": {
            "thread_id": {"type": "integer"},
            "limit": {"type": "integer", "default": 30},
        },
        "required": [],
    },
    "frame": {
        "description": "Locals, arguments and registers for a frame, with structs expanded one level. Pass a frame id from operation=backtrace.",
        "properties": {
            "frame_id": {"type": "integer"},
            "expand_depth": {"type": "integer", "default": 1},
        },
        "required": ["frame_id"],
    },
    "eval": {
        "description": "Evaluate a C/C++ expression in a frame of the VS Code session.",
        "properties": {
            "expression": {"type": "string"},
            "frame_id": {"type": "integer", "description": "Defaults to the top frame."},
        },
        "required": ["expression"],
    },
    "program_output": {
        "description": (
            "Drain stdout/stderr the debugged program has produced. Output is "
            "delivered once: stop and step results already include whatever was "
            "pending, so an empty result here means nothing new."
        ),
        "properties": {},
        "required": [],
    },
    "disassemble": {
        "description": "Disassemble at an address reference from operation=backtrace's `pc`.",
        "properties": {
            "address": {"type": "string", "description": "A `pc` from operation=backtrace."},
            "instruction_count": {"type": "integer", "default": 20},
        },
        "required": ["address"],
    },
    "memory": {
        "description": (
            "Dump a range of memory in hex, in rows with an ASCII gutter. Accepts "
            "a raw address or an expression like '&buf' or 'pkt->payload'. "
            "word_size: 4 = word, 8 = giant word."
        ),
        "properties": {
            "address": {
                "type": "string",
                "description": "Hex address, a `pc` from operation=backtrace, or an expression.",
            },
            "count": {"type": "integer", "default": 16, "description": "Number of words to read."},
            "word_size": {
                "type": "integer",
                "enum": [4, 8],
                "default": 8,
                "description": "Bytes per word: 4 = word, 8 = giant word.",
            },
            "per_row": {"type": "integer", "description": "Words per row; defaults to a 16-byte row."},
        },
        "required": ["address"],
    },
    "globals": {
        "description": (
            "List global and file-static variables. Needed for cppdbg, whose "
            "frames expose only Locals and Registers. Adapters that publish a "
            "Globals scope (debugpy) already surface them through operation=frame, "
            "so check there first. Requires a GDB-backed session."
        ),
        "properties": {
            "pattern": {
                "type": "string",
                "description": "Unanchored regex matched against the name; anchor it ('^g_') to exclude linked-library symbols.",
            },
            "include_values": {"type": "boolean", "default": False},
        },
        "required": [],
    },
    "raw": {
        "description": (
            "Escape hatch: run a raw GDB command inside the VS Code session via "
            "cppdbg's '-exec' escape (e.g. 'info registers', 'thread apply all "
            "bt'). Requires a GDB-backed session: not available with cppvsdbg "
            "(the Windows Visual Studio debugger), debugpy, or delve."
        ),
        "properties": {"command": {"type": "string"}},
        "required": ["command"],
    },
}


VSC_INSPECT_OPS.update(
    {
        "editor": {
            "description": (
                "What the user is looking at in VS Code: file, cursor line, selected text and "
                "surrounding source, unsaved edits included. Use it when they say 'this "
                "function' or 'here'. Needs no debug session."
            ),
            "properties": {
                "context_lines": {
                    "type": "integer",
                    "default": 10,
                    "description": "Source lines to show on each side of the cursor (0-100).",
                },
            },
            "required": [],
        },
        "problems": {
            "description": (
                "Compiler and language-server errors from VS Code's Problems panel, and how "
                "recent build tasks ended. Needs no debug session."
            ),
            "properties": {
                "min_severity": {
                    "type": "string",
                    "enum": ["error", "warning", "info", "hint"],
                    "default": "error",
                    "description": "Least severe kind to include.",
                },
                "file": {
                    "type": "string",
                    "description": "Only this file: a full path, or the end of one.",
                },
                "max_problems": {"type": "integer", "default": 20},
            },
            "required": [],
        },
    }
)

VSC_INSPECT_OPS.update(
    _write_ops(
        # Same text as operation=memory: fields share one merged schema entry.
        "Hex address, a `pc` from operation=backtrace, or an expression.",
        "Uses DAP setExpression, or gdb's `set var` on cppdbg. write_memory needs "
        "an adapter that supports writeMemory.",
    )
)


async def _dispatch_vsc_inspect(
    vsc: VSCodeDebugger, operation: str, args: dict[str, Any]
) -> dict[str, Any]:
    match operation:
        case "triage":
            return await vsc.triage(**args)
        case "threads":
            return await vsc.threads()
        case "backtrace":
            return await vsc.backtrace(**args)
        case "frame":
            return await vsc.frame(**args)
        case "eval":
            return await vsc.evaluate(**args)
        case "program_output":
            return await vsc.program_output()
        case "disassemble":
            if "instruction_count" in args:
                args["count"] = args.pop("instruction_count")
            if "address" in args:
                args["memory_reference"] = args.pop("address")
            return await vsc.disassemble(**args)
        case "memory":
            if "address" in args:
                args["memory_reference"] = args.pop("address")
            return await vsc.read_memory(**args)
        case "write_memory":
            if "address" in args:
                args["memory_reference"] = args.pop("address")
            return await vsc.write_memory(**args)
        case "set_var":
            return await vsc.set_variable(**args)
        case "globals":
            return await vsc.list_globals(**args)
        case "editor":
            return await vsc.editor(**args)
        case "problems":
            return await vsc.problems(**args)
        case "raw":
            return await vsc.exec_gdb(**args, tool_name="vsc_inspect(operation='raw')")
        case _:
            raise ValueError(f"Unknown vsc_inspect operation: {operation!r}")


# -- vsc_breakpoint -----------------------------------------------------------------

_VSC_BREAKPOINT_SPECS = {
    "type": "array",
    "items": {
        "type": "object",
        "properties": {
            "id": {"type": "string", "description": "A breakpoint id from operation=list (delete only)."},
            "file": {"type": "string"},
            "line": {"type": "integer"},
            "functionName": {"type": "string"},
            "condition": {"type": "string"},
            "hitCondition": {"type": "string"},
            "logMessage": {
                "type": "string",
                "description": (
                    "Makes it a logpoint: print this instead of stopping, with {expressions} "
                    "filled in, e.g. 'len={len} state={s->state}'. Include some fixed text, which "
                    "is how the printed lines are recognised and added to program_output."
                ),
            },
        },
    },
    "description": (
        "Each entry is {file, line} or {functionName}, with an optional condition / hitCondition / logMessage. "
        "For delete, an {id} from operation=list works too."
    ),
}

VSC_BREAKPOINT_OPS: dict[str, dict[str, Any]] = {
    "list": {
        "description": "List the breakpoints currently set in VS Code.",
        "properties": {},
        "required": [],
    },
    "set": {
        "description": (
            "Add breakpoints in VS Code's UI, so the user sees them in the editor gutter. "
            "One already at the same file:line (or function) is replaced, so this also "
            "changes a condition."
        ),
        "properties": {"breakpoints": _VSC_BREAKPOINT_SPECS},
        "required": ["breakpoints"],
    },
    "delete": {
        "description": "Remove the breakpoints at these file:line locations or functions, or with these ids. Reports any that matched nothing.",
        "properties": {"breakpoints": _VSC_BREAKPOINT_SPECS},
        "required": ["breakpoints"],
    },
    "clear": {
        "description": "Remove every breakpoint in VS Code, including ones the user set.",
        "properties": {},
        "required": [],
    },
}

#: vsc_breakpoint operation -> the bridge's /breakpoints action.
_VSC_BREAKPOINT_ACTIONS = {"set": "add", "delete": "remove", "clear": "clear"}


async def _dispatch_vsc_breakpoint(
    vsc: VSCodeDebugger, operation: str, args: dict[str, Any]
) -> dict[str, Any]:
    if operation == "list":
        return await vsc.list_breakpoints()
    if operation in _VSC_BREAKPOINT_ACTIONS:
        return await vsc.set_breakpoints(
            args.pop("breakpoints", []), action=_VSC_BREAKPOINT_ACTIONS[operation], **args
        )
    raise ValueError(f"Unknown vsc_breakpoint operation: {operation!r}")


VSCODE_TOOLS: list[Tool] = [
    _dispatch_tool(
        "vsc_session",
        "Manage the debug sessions VS Code already owns: check status, select one of several processes, list launch.json configs, launch one (same as pressing F5), or terminate.",
        VSC_SESSION_OPS,
        with_session=False,
    ),
    _dispatch_tool(
        "vsc_exec",
        "Resume, step, pause, or wait for the VS Code debug session to stop.",
        VSC_EXEC_OPS,
        with_session=False,
    ),
    _dispatch_tool(
        "vsc_breakpoint",
        "List, add, or remove breakpoints in VS Code's UI -- the same ones the user sees in the editor gutter.",
        VSC_BREAKPOINT_OPS,
        with_session=False,
    ),
    _dispatch_tool(
        "vsc_inspect",
        "Examine the program: crash triage, threads, stack, frame locals, expressions, captured program output, disassembly, memory, globals, the user's open file and selection, and build errors. write_memory and set_var change the program and need allow_writes=true; raw runs any gdb command under cppdbg, including shell.",
        VSC_INSPECT_OPS,
        with_session=False,
    ),
]


async def _dispatch_vsc(
    vsc: VSCodeDebugger, name: str, args: dict[str, Any]
) -> dict[str, Any]:
    """Route a vsc_* tool call to its operation's handler."""
    operation = _pop_operation(name, args)
    try:
        match name:
            case "vsc_session":
                return await _dispatch_vsc_session(vsc, operation, args)
            case "vsc_exec":
                return await _dispatch_vsc_exec(vsc, operation, args)
            case "vsc_breakpoint":
                return await _dispatch_vsc_breakpoint(vsc, operation, args)
            case "vsc_inspect":
                return await _dispatch_vsc_inspect(vsc, operation, args)
            case _:
                raise ValueError(f"Unknown tool: {name}")
    except TypeError as exc:
        raise TypeError(f"operation={operation!r}: {exc}") from exc


# ==============================================================================
# server assembly
# ==============================================================================

ALL_TOOLS = VSCODE_TOOLS + TOOLS


def select_tools(which: str = "all") -> list[Tool]:
    """Trim the exposed surface.

    If you only ever debug through VS Code, set BUDDY_DEBUGGER_TOOLS=vscode and the
    standalone GDB tools disappear (and vice versa for headless core-dump
    work).
    """
    which = (which or "all").strip().lower()
    if which in ("vscode", "vsc"):
        return list(VSCODE_TOOLS)
    if which in ("gdb", "standalone"):
        return list(TOOLS)
    return list(ALL_TOOLS)


def build_server(
    debugger: Debugger | None = None, vscode: VSCodeDebugger | None = None
) -> Server:
    dbg = debugger or Debugger(gdb_path=os.environ.get(ENV_GDB_PATH, "gdb"))
    vsc = vscode or VSCodeDebugger(
        workspace=os.environ.get(ENV_WORKSPACE),
        hex_output=os.environ.get(ENV_VSCODE_HEX, "1") != "0",
    )
    exposed = select_tools(os.environ.get(ENV_TOOLS, "all"))
    exposed_by_name = {tool.name: tool for tool in exposed}
    exposed_names = set(exposed_by_name)
    server: Server = Server("buddy-debugger", version=__version__)

    @server.list_tools()
    async def list_tools() -> list[Tool]:
        return exposed

    #: Tool calls in progress, by JSON-RPC request id, so a client's
    #: notifications/cancelled can stop exactly that call (see
    #: cancel_request below and _intercept_cancellations).
    in_flight: dict[str, asyncio.Task[list[TextContent]]] = {}
    cancelled_by_client: set[str] = set()

    def cancel_request(request_id: Any) -> bool:
        """Cancel the tool call with this JSON-RPC id; False if none is running."""
        key = str(request_id)
        task = in_flight.get(key)
        if task is None or task.done():
            return False
        cancelled_by_client.add(key)
        task.cancel()
        return True

    server.cancel_request = cancel_request  # type: ignore[attr-defined]

    @server.call_tool()
    async def call_tool(name: str, arguments: dict[str, Any]) -> list[TextContent]:
        try:
            request_id: str | None = str(server.request_context.request_id)
        except LookupError:
            request_id = None
        # The tool runs as its own task so a client cancellation can stop
        # exactly this call without cancelling the SDK's request handling.
        work = asyncio.ensure_future(run_tool(name, arguments))
        if request_id is not None:
            in_flight[request_id] = work
        try:
            return await work
        except asyncio.CancelledError:
            if request_id is not None and request_id in cancelled_by_client and work.cancelled():
                raise RuntimeError(
                    json.dumps({"error": "cancelled by the client", "tool": name}, indent=2)
                ) from None
            work.cancel()  # we are being cancelled ourselves: take the work with us
            raise
        except BaseException:
            work.cancel()
            raise
        finally:
            if request_id is not None:
                cancelled_by_client.discard(request_id)
                if in_flight.get(request_id) is work:
                    del in_flight[request_id]

    async def run_tool(name: str, arguments: dict[str, Any]) -> list[TextContent]:
        # Every failure below becomes an error *result* for this one call. The
        # one thing that must never happen is an exception escaping into the
        # SDK's task group: that ends the MCP session for every later call.
        try:
            if name not in exposed_names:
                raise ValueError(
                    f"Unknown tool: {name!r}. Available: {', '.join(sorted(exposed_names))}"
                )
            if arguments is not None and not isinstance(arguments, dict):
                raise ValueError(
                    f"arguments must be an object, got {type(arguments).__name__}"
                )
            args = dict(arguments or {})
            reject_non_finite(args)
            _check_arguments(exposed_by_name[name], args)
            if name.startswith("vsc_"):
                result = await _dispatch_vsc(vsc, name, args)
            else:
                session = _session_name(args.pop("session", "default"))
                result = await _dispatch_gdb(dbg, name, session, args)
            text = json.dumps(result, indent=2, default=str)
        except BridgeError as exc:
            error = {"error": _text(exc), "tool": name}
        except (GdbError, GdbStartupError, ValueError) as exc:
            error = {"error": _text(exc), "tool": name}
        except TypeError as exc:
            error = {"error": f"bad arguments for {name}: {_text(exc)}", "tool": name}
        except asyncio.TimeoutError as exc:
            error = {
                "error": f"timed out: {_text(exc)}",
                "tool": name,
                "hint": "The program may still be running; try vsc_exec(operation='pause') or gdb_exec(operation='interrupt').",
            }
        except KeyboardInterrupt:
            raise
        except BaseException as exc:  # noqa: BLE001 -- see the comment above
            if _real_cancellation(exc):
                raise
            error = _describe_failure(name, exc)
        else:
            return [TextContent(type="text", text=text)]
        # Raise instead of building a CallToolResult ourselves: the mcp SDK's
        # own except-handler turns this into isError=True. Constructing
        # CallToolResult directly only works on mcp>=1.11 -- older SDKs
        # (e.g. 1.10.x) treat a returned CallToolResult as a plain iterable
        # of its pydantic fields instead of a result object, corrupting the
        # response. Raising works identically across SDK versions.
        raise RuntimeError(json.dumps(error, indent=2, default=str))

    return server


# ==============================================================================
# entrypoint
# ==============================================================================


def _stdio_streams() -> tuple[Any, Any]:
    """stdin/stdout for the MCP transport, tolerant of bad bytes.

    mcp 1.10's stdio_server decodes stdin strictly: one line of invalid UTF-8
    from the client raised UnicodeDecodeError in its reader task and took the
    whole server down (newer SDKs pass errors="replace"). Supplying the
    streams ourselves gives every SDK version the tolerant behaviour; a
    mangled line then fails JSON parsing as a single bad message. stdout
    likewise replaces anything unencodable (a lone surrogate echoed back from
    a request) instead of dying mid-response.
    """
    stdin = anyio.wrap_file(
        io.TextIOWrapper(sys.stdin.buffer, encoding="utf-8", errors="replace")
    )
    stdout = anyio.wrap_file(
        io.TextIOWrapper(sys.stdout.buffer, encoding="utf-8", errors="replace")
    )
    return stdin, stdout


def _initialized_notification() -> Any:
    from mcp.shared.message import SessionMessage
    from mcp.types import JSONRPCMessage, JSONRPCNotification

    return SessionMessage(
        message=JSONRPCMessage(
            JSONRPCNotification(jsonrpc="2.0", method="notifications/initialized")
        )
    )


def _cancelled_request_id(message: Any) -> tuple[bool, Any]:
    """(True, id) if `message` is a notifications/cancelled, else (False, None)."""
    root = getattr(getattr(message, "message", None), "root", None)
    if getattr(root, "method", None) != "notifications/cancelled":
        return False, None
    params = getattr(root, "params", None)
    return True, params.get("requestId") if isinstance(params, dict) else None


async def _serve(server: Server, read_stream: Any, write_stream: Any) -> None:
    """server.run(), with client cancellations handled here instead of the SDK.

    In mcp 1.10.x -- the production pin -- a client cancelling an in-flight
    request (notifications/cancelled, which clients send when the user hits
    Esc or a call runs past the client's own timeout) makes Server.run()
    return, so the very next request finds the server gone: the whole MCP
    session ends over one cancelled call. Newer SDKs fixed this. Taking the
    notification out of the stream before the SDK sees it, and cancelling the
    tool call ourselves, gives every version the same behaviour: that one call
    ends with a "cancelled" error, and the server carries on.
    """
    forward_send, forward_receive = anyio.create_memory_object_stream(0)
    initialized = False

    async def forward() -> None:
        nonlocal initialized
        async with forward_send:
            async for message in read_stream:
                is_cancel, request_id = _cancelled_request_id(message)
                if is_cancel:
                    if request_id is not None:
                        server.cancel_request(request_id)  # type: ignore[attr-defined]
                    continue
                await forward_send.send(message)
                method = getattr(getattr(getattr(message, "message", None), "root", None), "method", None)
                if method == "notifications/initialized":
                    initialized = True
                elif method == "initialize" and initialized:
                    # A second initialize mid-session (a confused or
                    # reconnecting client) leaves mcp 1.10 "initializing"
                    # forever, failing every later request. Complete the
                    # handshake on the client's behalf so the session works.
                    await forward_send.send(_initialized_notification())

    async with anyio.create_task_group() as tg:
        tg.start_soon(forward)
        await server.run(
            forward_receive, write_stream, server.create_initialization_options()
        )
        tg.cancel_scope.cancel()


async def amain() -> None:
    dbg = Debugger(gdb_path=os.environ.get(ENV_GDB_PATH, "gdb"))
    server = build_server(dbg)
    stdin, stdout = _stdio_streams()
    try:
        async with stdio_server(stdin, stdout) as (read_stream, write_stream):
            await _serve(server, read_stream, write_stream)
    finally:
        await dbg.shutdown_all()


def _leaf_exceptions(exc: BaseException) -> list[BaseException]:
    """Flatten a (Base)ExceptionGroup down to its non-group leaves.

    anyio's task groups wrap concurrent failures -- e.g. a broken stdio pipe
    racing a Ctrl-C -- in an ExceptionGroup/BaseExceptionGroup rather than
    raising a single exception, so a plain `except KeyboardInterrupt` can
    silently miss one that arrives bundled with something else.
    """
    exceptions = getattr(exc, "exceptions", None)
    if exceptions is None:
        return [exc]
    leaves: list[BaseException] = []
    for sub in exceptions:
        leaves.extend(_leaf_exceptions(sub))
    return leaves


def _is_clean_shutdown(exc: BaseException) -> bool:
    """True if every leaf of `exc` is just a Ctrl-C -- nothing worth logging."""
    return all(isinstance(leaf, KeyboardInterrupt) for leaf in _leaf_exceptions(exc))


def self_check() -> int:
    """`buddy-debugger --check`: load the server and build its tool list, then exit.

    The installers run this after installing so a set of
    libraries that installs but cannot start -- e.g. an MCP SDK next to a
    pydantic newer than it supports -- fails there, not in the MCP client.
    An import failure surfaces before this runs, as a traceback and exit 1.
    """
    import importlib.metadata
    import platform

    from mcp import types


    async def tool_list() -> list[Tool]:
        server = build_server(Debugger(gdb_path=os.environ.get(ENV_GDB_PATH, "gdb")))
        handler = server.request_handlers[types.ListToolsRequest]
        result = await handler(types.ListToolsRequest(method="tools/list"))
        return result.root.tools

    tools = asyncio.run(tool_list())
    versions = ", ".join(f"{name} {importlib.metadata.version(name)}" for name in ("mcp", "pydantic"))
    print(f"buddy-debugger {__version__}: ok ({len(tools)} tools; {versions}; "
          f"Python {platform.python_version()})")
    return 0


def main() -> None:
    if sys.argv[1:] == ["--check"]:
        raise SystemExit(self_check())
    try:
        asyncio.run(amain())
    except BaseException as exc:
        if isinstance(exc, SystemExit):
            raise
        if _is_clean_shutdown(exc):
            return
        # The client tore down the stdio pipe (killed/reconnected the
        # subprocess, usually after its own call timeout fired) while a
        # tool call was still in flight; the delayed response write then
        # fails as a broken pipe (anyio.BrokenResourceError and friends,
        # often wrapped in an (Base)ExceptionGroup by anyio's task groups).
        # The transport is dead either way, so there's nothing left to do
        # but log clearly instead of an unhandled traceback and exit --
        # the client is expected to relaunch the server for its next call.
        print("buddy-debugger: transport closed while a tool call was still running:", file=sys.stderr)
        traceback.print_exc(file=sys.stderr)
        raise SystemExit(1)


if __name__ == "__main__":
    main()
