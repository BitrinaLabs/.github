# Merge gate

Pin `actions/merge-gate` to a full commit SHA. The action requires Python 3.12+
and a repository-relative `config` path. It targets GitHub.com and the `main`
branch. Restrict changes to trusted workflow definitions and proof producers.

## Caller setup

- Use `mode: validate-config` after checking out a proposed change.
- Use `mode: drain` in a trusted workflow with a single concurrency group and
  cancellation disabled. Wake it on ready labels and completion of PR and main
  runs. Pass `app_client_id` and `app_private_key` only here. The default read
  token needs contents and pull requests access. The action checks out the
  configuration from main and requests a single-repository App token.
- Use `mode: check-main-proof` after checking out the main push with at least
  two commits of history. Grant read access to contents, actions and pull
  requests. Run full verification unless `proved` is exactly `true`. For
  partial coverage, reuse only identifiers listed in `proved_steps`.
- Advance the `green` branch after successful main verification. A hold allows
  only `revert-fix` pull requests. The queue stops after one squash and
  resumes on the next invocation.

## Example policy

```toml
schema_version = 1
required_jobs = ["required"]
high_risk_globs = [".github/**", "tools/**", "project.lock"]
separate_from_ci_paths = ["tools"]
proof_schema = "verified-tree-v1"
proof_bypass_exclude_globs = [".github/**", "tools/**"]
main_proof_invalidate_paths = ["tools"]
```

Choose one of `high_risk_globs` and `low_risk_allowlist_globs`. Patterns are
root-relative. A single star or question mark stays inside a path segment,
and a double star crosses directories. Use Git pathspecs for
`main_proof_invalidate_paths`. Job names must match the displayed names in
the latest workflow attempt, including `proof_job` (default `required`).

Set `separate_from_ci_paths` to literal top-level file or directory names.
The queue compares these entries between the merge base with `main` and the
PR head. Changes made only on `main` do not trigger this policy.
If any entry differs, the branch must include the latest `main` even with a valid
proof. Once current, the queue rejects a PR that also changes `.github`.
This includes renames, deletions and mode changes regardless of PR size.
The default `[]` disables the policy.

A successful PR workflow can publish a single `verified-tree.json` in the
`verified-tree-proof` artifact. Include `schema`, `repo`, `head_sha`,
`base_sha`, `head_tree` (tested merge tree), `github_tree` (its `.github`
subtree), integer `pr`, `run_id` and `run_attempt`, and optionally a
`proved_steps` array of step identifiers. The archive and its single regular
file must each fit in 64 KiB. Evidence expires after six hours.
