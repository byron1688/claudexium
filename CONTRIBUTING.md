# Contributing

Thanks for helping improve Claudexium. Bug reports, fixes, and focused features are welcome.

## Setup

```bash
python3.12 -m venv .venv
./.venv/bin/pip install -r requirements.txt
./run.sh            # http://127.0.0.1:8777
```

You need Git, and the `claude` and `codex` CLIs only to run real tasks. The test suite does
not call either CLI.

## Before opening a pull request

1. Run the full suite; it uses fake provider adapters and temporary Git repositories, so it
   spends no tokens:

   ```bash
   ./.venv/bin/python -m unittest discover -s tests -v
   ```

2. Add a regression test for any behavior change, especially in the orchestration state
   machine, checkpoints/revert, or the localhost security middleware.
3. If you change a documented contract, update [docs/architecture.md](docs/architecture.md)
   in the same PR. If you change setup or user-visible behavior, update the README.
4. Keep the claims honest: do not describe a prompt instruction as an enforced control.

## Never commit

- anything under `tasks/` or `var/`: task state holds absolute paths, provider session
  ids, prompts, and patches;
- screenshots of real tasks, for the same reason;
- `.env` files, API keys, or CLI credentials.

## Scope

Claudexium is a localhost, single-user tool. Changes that bind it to a network interface or
add multi-user access need a design discussion first. See the roadmap in
[docs/architecture.md](docs/architecture.md).
