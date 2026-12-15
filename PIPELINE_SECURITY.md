# Security controls of the publish pipeline

What this pipeline checks before an app is published, and what the job that runs a builder's code
can and cannot reach, with the evidence for each claim. Verified 2026-12-15 at `main` = `626659b`.

Terms: **Prepare job** = the first job of `reusable-hack-publish.yml`; it reads the app's files and
the pushed commits but never runs the app's code. **Check job** = the job that runs the app's
`scripts/check.py`, i.e. builder code. **OIDC token** = the signed token a job can request to prove
"I am repository X running workflow Y@ref" to a cloud provider.

## 1. Personal-data scan (`.github/scripts/hack/personal_data.py`)

- **Files:** every tracked text file (binaries and files over 1 MB skipped). Any e-mail address is
  refused unless it is a GitHub no-reply address or uses a domain reserved for examples
  (`example.com/.org/.net` and subdomains, `*.example`, `*.test`, `*.invalid`, `localhost`).
- **Commits of the push:** in a public repository an author or committer e-mail that is not a
  no-reply address is refused.
- Output masks the address. Scope is **e-mail addresses only**.
- **It cannot un-publish an address**: a commit e-mail is public the moment the push lands. The
  scan stops the app from being published; preventing the leak happens before the push (the
  template's pre-commit hook, and GitHub's "Block command line pushes that expose my email").
- In production it has refused real pushes (8 runs between 2026-11-16 and 2026-11-20, each
  reported on the commit with "nothing is published").

## 2. Secret scan (`.github/scripts/hack/secret_scan.py` + `gitleaks.toml`)

- gitleaks **8.30.1**, refused unless its SHA-256 is the pinned one; runs with `--redact`, and only
  file, line, commit and rule name are read, never the value.
- Scans the checked-out files on every run and the pushed commits.
- Verified with a synthetic GitHub-token-shaped value in a committed file: refused, with the advice
  to remove it, rotate the key and use `app_secrets`. The tests (`test_secret_scan.py`, including
  the real-binary ones) run on every pull request in `hack-tests`.
- It does not look at history before the first scanned push.
- On public repositories GitHub's own secret scanning with push protection also applies (it blocks
  known provider tokens before the push lands).

### `gitleaks:allow` is not a security boundary

A builder can silence any finding: `gitleaks:allow` at the end of the line, a fingerprint in
`.gitleaksignore`, or an `[allowlist]` in the app's own `.gitleaks.toml` (rules there are ignored,
allowlists honoured within limits). That is deliberate: the scan protects **well-meaning builders
from accidental leaks**, so a false positive must be fixable by the builder. It is not a control
against a builder who wants to publish a key, and nothing of Pippa Labs' is reachable from builder
code (section 3), so a builder can only leak their own keys.

## 3. The job that runs builder code

- `check` job: `permissions: contents: read` only; **no `id-token`**, so it cannot request an OIDC
  token or assume any role; no `environment`, no `secrets.*`, no AWS step.
- `check-app.sh` exits before running app code if any `AWS_*` or `ACTIONS_ID_TOKEN_REQUEST_*`
  variable is set (a guard against a future permission change).
- The Pippa SDK is fetched by a separate `sdk` job (only `id-token: write`, checks nothing out, runs
  no app code) and reaches the check job as an encrypted cache entry of this run, never as a
  downloadable artifact; the check job installs it offline with `--require-hashes`.
- The `publish` job (environment `pippa-publish`) checks out the app's files but never executes
  them; its own dependencies are hash-locked.
- Checkouts use `persist-credentials: false`; a re-run publishes only when the account that pushed
  starts it.
- Before 2026-11-17 one job held `id-token: write` while running builder code; that was split into
  the jobs above.

**The real boundary is `main` (later: the `hack-v1` tag) of this repository**: whoever changes what
the workflow runs could give builder code a token. That is why [CHANGE_PROCESS.md](CHANGE_PROCESS.md)
requires review, CI and canaries, and why `main` accepts no direct push and release tags are limited
to the code owners.

Residual, documented: on GitHub-hosted runners a step can read the runner's memory, so app code
could get the check job's read-only token and the Actions cache token; effects stay within the
builder's own repository, and the SDK hand-over is sealed per run, so cache poisoning fails closed.
`scripts/check.py` is a quality gate the builder controls, not a security check.

## Evidence

| claim | where |
|---|---|
| job permissions, the split, the guard | [`.github/workflows/reusable-hack-publish.yml`](.github/workflows/reusable-hack-publish.yml), [`.github/actions/hack-check/scripts/check-app.sh`](.github/actions/hack-check/scripts/check-app.sh) |
| permission map pinned by tests | `test_workflow.py`: `test_permissions_of_every_job`, `test_only_the_check_job_runs_app_code_and_it_cannot_request_a_token`, `test_the_job_that_runs_app_code_can_reach_no_credentials`, `test_the_sdk_job_checks_out_nothing`, `test_checkouts_never_keep_credentials` |
| the guard refuses | `test_scripts.py`: `test_check_refuses_to_run_app_code_with_credentials`, `test_check_refuses_to_run_app_code_where_it_could_request_an_oidc_token` |
| scans before any app code, on every push | `test_personal_data_and_secret_checks_run_on_every_push_before_app_code`, `test_prepare_runs_the_secret_check_on_every_push` |
| scanner behaviour | `test_personal_data.py`, `test_secret_scan.py` (real gitleaks in CI) |
| CI runs all of the above on every pull request | [`.github/workflows/hack-tests.yml`](.github/workflows/hack-tests.yml) (required check `hack-tests`) |
