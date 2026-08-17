# Contributing

Personal portfolio project, not seeking external contributions — this documents the workflow
a real PR would go through.

## Local setup

```bash
pip install -r requirements.txt
pytest tests/ -v
ruff check src tests scripts
```

## Before opening a PR

- All tests pass (`pytest tests/`), including the moto-mocked pipeline tests.
- `ruff check src tests scripts` is clean.
- If `infrastructure/terraform/` changed: `terraform fmt -check` and `terraform validate` pass,
  and Checkov shows no new unexplained failures (justified skips must have a
  `# checkov:skip=CKV_ID: reason` comment inside the resource block, not above it — see
  `docs/security.md` for why placement matters).
- Status labels in the README stay accurate — don't describe something as deployed or measured
  that isn't.

## Commit style

Focused commits, present-tense imperative subject line, no bundling unrelated changes.
