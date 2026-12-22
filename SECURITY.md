# Security policy

## Reporting a vulnerability

Please report vulnerabilities privately, not in a public issue: on GitHub, open
the repository's **Security** tab and choose **Report a vulnerability**.

Include what an attacker could do, the steps to reproduce it, and the versions
of buddy_debugger, the VS Code extension and your operating system. You should
hear back within about a week.

## Supported versions

Fixes go into the latest release only.

## What counts as a vulnerability

buddy_debugger gives whoever can call its tools control of a debugger, which
can read and change the debugged program and, through `raw`, run commands as
your user. That's its purpose, described in [Safety](docs/safety.md), and not
a vulnerability in itself.

These would be vulnerabilities, for example:

- another user on the same machine reaching the VS Code bridge, or reading
  its token;
- a safeguard being bypassed, such as a write to the program without
  `allow_writes=true`, or a function call in `eval` without
  `allow_function_calls=true`;
- the debugged program, its output or its debug information making the
  server run commands, or changing what the server does, without the agent
  asking for it;
- a crafted file in `~/.buddy-debugger/bridges/` making the server connect
  somewhere else or misbehave.
