# Security policy

## Reporting a vulnerability

Please report vulnerabilities privately through GitHub's **Security → Report a
vulnerability** form on this repository, not in a public issue. Include the version or
commit, steps to reproduce, and the impact you observed. You should get an acknowledgement
within a week.

## What is in scope

Claudexium is designed as a **single-user tool on `127.0.0.1`**. Reports are most useful
when they break one of the controls it claims to enforce:

- a non-loopback client, `Host`, or cross-origin browser request that can drive the API;
- task files created with permissions wider than `0700` / `0600`;
- a revert that overwrites edits made after the checkpoint it undoes;
- a path where an invalid or missing reviewer decision completes work, or a design that no
  longer matches its approved digest is executed.

## Known limitations (not vulnerabilities)

These are documented gaps, listed in the README and
[docs/architecture.md](docs/architecture.md):

- Agents are **not sandboxed** by Claudexium. They run with their CLI's own permissions;
  Codex in `workspace-write` can run any command in the workspace, and enabling build
  commands effectively allows arbitrary code. "Do not commit or reset" is a prompt
  instruction, not an enforced control.
- The reviewer can write files; it is prompted to limit itself to trivial fixes.
- Any process running as the same OS user can read task files and call the localhost API.
- Exposing the dashboard on a LAN or public interface is unsupported.

Run Claudexium only on repositories you trust, and commit or back up before long
unattended runs.
