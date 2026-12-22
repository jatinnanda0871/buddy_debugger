# Contributing

Thanks for helping. Bug reports, fixes and new debugger operations are all
welcome. For anything larger than a fix, please open an issue first so we can
agree on the approach before you write the code.

## Setup

```bash
git clone https://github.com/jatinnanda0871/buddy_debugger.git && cd buddy_debugger
python -m venv .venv && . .venv/bin/activate        # Windows: .venv\Scripts\activate
pip install -e '.[dev]'
```

To try your changes in VS Code, copy `vscode-extension/` into your VS Code
extensions folder as described in [Manual install](docs/install.md#manual-install),
and reload the window. See [Architecture](docs/architecture.md) for how the
pieces fit together.

## Tests

```bash
pytest -q --ignore=tests/live     # everything that needs no gdb or VS Code; what CI runs on Linux, Windows and macOS
pytest -q tests/live              # real gdb and friends; each test skips if its tools are missing
```

| Tests | Need |
| --- | --- |
| `tests/` | Nothing. `node` on `PATH` adds the tests that run the real `extension.js` |
| `tests/live/test_live_gdb.py`, `test_live_debug_aids.py`, `test_live_negative.py` | `gdb` and `clang++` |
| `tests/live/test_live_remote.py` | `gdb-multiarch`, `qemu-arm` / `qemu-aarch64`, `gdbserver`, and the cross linkers `arm-linux-gnueabihf-ld` / `aarch64-linux-gnu-ld` |
| `tests/live/test_live_bridge*.py` | A VS Code window running the bridge, and `BUDDY_DEBUGGER_LIVE_BRIDGE=1`. The C++ tests also need the C/C++ extension; on Windows they build and debug inside WSL (`BUDDY_DEBUGGER_WSL_DISTRO`) |

## Rules for changes

- **Every bug fix comes with a test that fails without the fix.** Run the new
  test against the unfixed code first and check it fails, then that it
  passes with the fix.
- **Keep both backends consistent.** An operation that exists for both
  `gdb_*` and `vsc_*` has the same name and arguments on both;
  `tests/test_server_schema.py` checks this.
- **Keep the extension and the server in step.** A new bridge route needs the
  route in `extension.js`, the same behaviour in `tests/fake_bridge.py`, and a
  new entry in the extension's `FEATURES` list so the server can tell an older
  extension from a current one. The contract tests check that they agree.
- **Support the whole MCP SDK range.** The server supports `mcp>=1.10,<2`, and
  1.10 is still in use. Test changes to the server's MCP handling with
  `pip install 'mcp==1.10.*'` as well as the newest 1.x.
- **No new dependencies** without discussing it first. The server depends
  only on the MCP SDK, and the extension on nothing.
- **Bound everything** that comes from a caller: sizes, counts, timeouts and
  text. See `guard.py` and the `MAX_*` constants.
- **Write for the agent.** Tool descriptions and errors are read by a model:
  say what happened and what to do next.

## Sending a change

1. Create a branch from `main`.
2. Make the change, with tests, and update the docs in `docs/` and the
   [changelog](CHANGELOG.md) where users would notice it.
3. Run `pytest -q --ignore=tests/live`, plus the live tests that cover what
   you changed.
4. Open a pull request and fill in the template.

## Releasing

The version is set in three places, and `tests/test_installers.py` checks
that they agree: `pyproject.toml`, `src/buddy_debugger/__init__.py` and
`vscode-extension/package.json`. The manual install path in
`docs/install.md`, and both changelogs (`CHANGELOG.md` and
`vscode-extension/CHANGELOG.md`), need the new version too.

## Reporting security issues

Please don't open a public issue. See [SECURITY.md](SECURITY.md).
