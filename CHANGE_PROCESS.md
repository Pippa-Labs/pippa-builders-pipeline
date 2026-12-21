# Changing the publish pipeline

**What this is.** Every public builder repository (`pippa-hack-*`) publishes its app by calling
`reusable-hack-publish.yml` of this repository. Whatever that workflow runs, it runs **for every
builder repository at once, with publish authority**. This page is how a change gets there:
reviewed, tested, released under a version, tried on canary repositories first, and reversible in
one command.

Until the callers are migrated (see [MIGRATION.md](MIGRATION.md)) builder repositories still call
`@main`, so a merge to `main` still reaches them on their next push. The review and CI rules below
apply already; the release steps take over once callers are on `hack-v1`.

## Terms

| term | meaning |
|---|---|
| reusable workflow | a workflow other repositories call with `uses: <repo>/.github/workflows/<file>@<ref>` |
| `hack-vX.Y.Z` | an **immutable** release tag: one per release, never moved or deleted |
| `hack-v1` | the **moving** tag every builder repository calls; only ever points at a released `hack-v1.Y.Z` |
| `hack-v1-next` | the moving tag the **canary** repositories call; points at the release being tried |
| canary repository | a builder repository owned by the Pippa Labs team, used to try a release before everyone gets it |
| code owner | an account listed in [.github/CODEOWNERS](.github/CODEOWNERS); its approval is required |
| `hack-tests` | the pull-request CI ([.github/workflows/hack-tests.yml](.github/workflows/hack-tests.yml)), a required check |

## Scope

Everything in this repository. The private pipeline used by private builder repositories shares
`publish.py`, `personal_data.py`, `secret_scan.py`, `nothing_to_publish.py`, `gitleaks.toml`, the
requirements, their tests and `scripts/release-hack.py`; a change to one of those is made in both
pipelines together (one pull request each, linked) and released with the same version number.

## Who approves

| action | who |
|---|---|
| approve a pull request | a code owner, not the author and not whoever pushed last |
| cut a release, move `hack-v1-next` / `hack-v1`, roll back | the code owners only (a tag ruleset limits `hack-v*`) |
| merge without approval (emergency only) | an organisation owner, through the pull request: nobody can push to `main` directly or force-push |

## The normal path

```mermaid
flowchart LR
  A[Branch + pull request] --> B{hack-tests green<br/>+ code-owner approval}
  B -- no --> A
  B -- yes --> C[Merge to main<br/>no builder repo runs it yet]
  C --> D[cut X.Y.Z<br/>tag hack-vX.Y.Z,<br/>move hack-v1-next]
  D --> E[Canary repos push<br/>and are checked]
  E -- problem --> A
  E -- ok --> F[promote X.Y.Z<br/>move hack-v1]
  F --> G[Every builder repo<br/>on its next push]
  G -. problem .-> H[promote previous --rollback<br/>hack-v1 moves back]
```

1. **Branch and pull request.** This repository is public: commit with a GitHub no-reply e-mail
   (`ID+login@users.noreply.github.com`), never a work or personal address.
2. **CI.** `hack-tests` must be green: actionlint, shellcheck, the pipeline tests (including the
   real gitleaks binary) and the release test. It runs with a read-only token, no secrets and no
   OIDC token; a pull request from a fork needs a maintainer's approval to run.
3. **Review.** One code-owner approval. Approvals are dismissed when new commits are pushed, and
   the last pusher cannot approve their own push.
4. **Merge** (squash or rebase), only from an account whose GitHub setting "Keep my email
   addresses private" is on: a merge commit made by GitHub carries the merger's e-mail, and in a
   public repository that e-mail is public for good.
5. **Cut a release** (a code owner), from an up-to-date clone:

   ```bash
   python scripts/release-hack.py cut 1.4.0 --identity "Pippa Labs <ID+login@users.noreply.github.com>"          # dry run
   python scripts/release-hack.py cut 1.4.0 --identity "Pippa Labs <ID+login@users.noreply.github.com>" --push   # tags hack-v1.4.0, moves hack-v1-next
   ```

   The script makes a commit next to `main` in which the workflow calls its own actions
   `@hack-v1.4.0` instead of `@main` (a reusable workflow cannot say "my own ref", so without this
   a caller on a tag would still run `@main` scripts), checks it, refuses a non-no-reply e-mail,
   and pushes the tags in one atomic push. `hack-tests` runs again on the tag and fails if anything
   there still says `@main`. Versions: **patch** for a fix or wording, **minor** for a new check or
   behaviour callers need not change for, **major** (`hack-v2`) when callers must change.
6. **Canary.** Push to each canary repository (they call `@hack-v1-next`) and check the run's jobs,
   the `pippa/publish` commit status and comment, and the published version. For a change to the
   scans, also push a throwaway commit with a fake key and a non-example e-mail address: it must be
   **refused**. Wait 24 hours for a change that refuses something new.
7. **Promote** (a code owner): `python scripts/release-hack.py promote 1.4.0 --push` moves
   `hack-v1`. Every builder repository gets it on its next push. Announce visible changes.

`python scripts/release-hack.py status` shows where `hack-v1` and `hack-v1-next` point.

## Rollback

```bash
python scripts/release-hack.py promote 1.3.2 --rollback --push
```

Moves `hack-v1` **and** `hack-v1-next` back to the earlier release; it takes effect on each builder
repository's next push and no builder repository changes. Then fix forward with a new patch
version. Never move or delete an immutable tag, never force-push `main`.

## Emergencies

A security problem in the pipeline, or publishing broken for everyone:

1. **Roll back first** if an earlier release is good: one command, no merge.
2. A fix is still a pull request; CI must be green unless CI itself is broken. If no code owner
   can review in time, an organisation owner may merge it with the admin bypass (only possible
   through a pull request).
3. Cut the release, check **one** canary repository, promote; the 24-hour wait is skipped.
4. Within 24 hours: an incident note (what broke, who merged without review, why), and the other
   code owner reviews the merged change after the fact.

## Breaking changes

- A new refusal is announced to builders **before** `hack-v1` moves, with what to do about it.
- If callers must change (new inputs, new permissions in `publish.yml`), release it as `hack-v2`:
  `hack-v1` keeps working while the template and existing repositories move.
- Time-boxed compatibility code (the `old_workflow` inputs and the old `hack-check` modes, due for
  removal after 2026-12-20) gets a removal pull request through this process.

## Checklist for the reviewer

- [ ] The matching pull request in the private pipeline exists if a shared file changed.
- [ ] No job that runs app code gains `id-token`, a secret, an environment or a write permission.
- [ ] No `uses:` added without a full commit SHA (external) or `@main` (this repository).
- [ ] New refusals are announced; the version number says patch/minor/major correctly.
- [ ] No e-mail address, real name or internal setting in the change or its commits.
