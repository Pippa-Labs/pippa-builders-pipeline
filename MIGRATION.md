# Moving builder repositories from `@main` to `@hack-v1`

**What this is.** Today every public builder repository and the public template call this
pipeline `@main` (61 callers on 2026-12-15). So any merge to `main` reaches all of them on their
next push, with no canary and no quick way back. This plan moves them to the release tag `hack-v1`
(see [CHANGE_PROCESS.md](CHANGE_PROCESS.md)) without breaking a publish.

**Why the order matters.** Publishing is accepted only from this workflow at a ref Pippa Labs
trusts: the AWS roles used by the `sdk` and `publish` jobs (`PippaHackSdkReadRole`,
`PippaHackCiRole`) and the publisher check the workflow ref in the job's OIDC token, and today
they accept only `...reusable-hack-publish.yml@refs/heads/main` (the publish job additionally only
from the `pippa-publish` environment, which does not change). A repository calling `@hack-v1`
before they accept the tag refs is refused. So: **trust first (additive), then canaries, then the
template, then everyone, then stop trusting `main`.** Each phase can be undone on its own. The
infrastructure side is planned and reviewed in Pippa Labs' private infrastructure repositories.

## Phase 0: the process is in place (no behaviour change)

Merge `hack-tests`, `.github/CODEOWNERS`, `scripts/release-hack.py` and these documents (here and
in the private pipeline). Then the organisation rulesets: `main` only through reviewed pull
requests with `hack-tests` green, and `hack-v*` tags only by the code owners. CI first, or every
pull request waits for a check that does not exist yet.

## Phase 1: first release (no behaviour change)

```bash
python scripts/release-hack.py cut 1.0.0 --identity "Pippa Labs <ID+login@users.noreply.github.com>" --push
python scripts/release-hack.py promote 1.0.0 --push
```

`hack-v1.0.0` is today's `main` with the internal `@main` references pinned; nothing calls it yet.

## Phase 2: the tags are trusted as well as `main`

The two roles and the publisher accept, in addition to `@refs/heads/main`:
`Pippa-Labs/pippa-builders-pipeline/.github/workflows/reusable-hack-publish.yml@refs/tags/hack-v1`
and `...@refs/tags/hack-v1-next`, with the `pippa-publish` environment still required for the
publish job. Exact refs, no wildcard. Undo: remove them (nothing calls the tags yet).

## Phase 3: canary repositories call `@hack-v1-next`

| repository | why |
|---|---|
| `pippa-hack-canary-public` (new, from `pippa-hack-template-public`) | dedicated, never holds a real app; used for the "must be refused" scan check |
| one public app of a code owner | real traffic from someone who can fix it at once |

Change `uses:` in `.github/workflows/publish.yml` to `@hack-v1-next`, push, check every job, the
`pippa/publish` status and comment, and the published version; then push a throwaway commit with a
fake key and a non-example e-mail address, which must be refused. Undo: back to `@main`.

## Phase 4: the template calls `@hack-v1`

The template change is prepared and is merged **only after phases 2 and 3 passed**:

```yaml
uses: Pippa-Labs/pippa-builders-pipeline/.github/workflows/reusable-hack-publish.yml@hack-v1
```

New repositories then start on `@hack-v1`. Undo: revert it (new repositories keep working while
phase 2 holds).

## Phase 5: existing repositories call `@hack-v1`

One sync by an organisation admin, with the Pippa Labs no-reply identity:

1. Record each repository's tree first (`git ls-tree -r HEAD`).
2. Change only the `uses:` line of `.github/workflows/publish.yml`. The commit is a push to
   `main`, so it publishes once through `hack-v1`, which is also the check that it works.
3. Batches of about 10, checking the `pippa/publish` status of each batch before the next.
4. Diff the trees afterwards (only `publish.yml` changed) and scan all `pippa-hack-*` repositories:
   no live caller left on `@main`.

Undo per repository: back to `@main` (still trusted until phase 6).

## Phase 6: `main` is no longer trusted

After phase 5 and 7 days without a publish from `@refs/heads/main`, the `main` ref is removed from
the roles and the publisher. A repository still on `@main` is then refused with "restore
publish.yml from the template". From here a merge to `main` reaches nobody until a release is cut
and promoted.
