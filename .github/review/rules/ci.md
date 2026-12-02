# Rule: CI and the review system (`.github/**`)

This directory contains `claude-code-review.yml`, the `ci.yml` that calls the
test jobs and aggregates them into `ci-required`, the reusable `tests-broad.yml`
those jobs live in, and `docker-publish.yml`, which builds and publishes the
container image — plus the review system `claude-code-review.yml` drives. (⚠️ The
count that used to open this sentence is deliberately gone. It said "three" and
would have been wrong the moment the next job landed, silently, in prose nothing
checked — the same rot the test-count guard was written for. The files are
**named** instead, and a guard holds this
list to the recorded set.) **The reviewer is reviewing itself here**, so the bar is higher, not
lower: a defect in this tree degrades or disables review across the repository
without anything going red. The same is now true of the merge gate: an aggregate
that stops failing is green, not red.

This review system was adopted from an internal repository where it is in
production. The structure is kept deliberately close to that one's so fixes can
be carried across; what differs here is the repository map, the rule files, and
the runner tier. **A change
that diverges from upstream for no stated reason costs that portability** — say
so when you see one.

## The egress guarantee — the invariant to defend hardest

**The reviewer must reach the model only through the configured Kitty Bridge
egress gateway.** Not "usually", not "when configured": a run that could reach a
provider directly must not produce a review. Five separate things enforce this,
and each is load-bearing. Treat the weakening of **any** of them as a
**critical** finding, and quote the line.

1. **`KITTY_EGRESS_PROXY: ""` at workflow level.** Kitty resolves its gateway in
   the order `--egress-proxy` flag, then this variable, then `egress.json`. So a
   value already in a self-hosted runner's environment under this name outranks
   the `KITTY_EGRESS_JSON` secret entirely. Binding it **empty** neutralises that
   — kitty reads it as `.strip()` and falls through to the file when falsy.
   Deleting the binding, or giving it a value, re-opens the hole.
2. **`configure_kitty.py` refuses a disabling egress shape.** A document without
   kitty's `{"version": …, "egress": …}` envelope, `{"version": 1, "egress":
   null}`, or a `proxy_url` of `""` all leave egress OFF while looking healthy.
   It reports `available=false` instead.
3. **The `Verify kitty resolved the egress gateway` step** asks kitty itself,
   with kitty's own resolver, on this machine, via `kitty egress show` — which
   exits 0 only when a gateway resolved. Both its streams are discarded on
   purpose: kitty's messages and table carry the proxy address, username and
   credential reference, and GitHub masks a secret's whole value rather than the
   JSON fields inside it, so echoing either stream publishes the gateway in the
   clear. **A change that logs those streams is a critical finding.**
4. **Every model step is gated on `steps.egress.outputs.proxied == 'true'`** —
   both attempts. A retry that omits the gate is the one launch in the job nobody
   watches, and it would run outside the bridge.
5. **`Resolve outcome` ANDs the egress verdict into `AVAILABLE`**, so a run
   refused for being unproxied resolves `fatal` and fails the check. A green check
   over an unproxied run is the outcome this whole structure exists to prevent.

Neither the static check (2) nor the live gate (3) subsumes the other: a
`proxy_url` of `""` **loads**, so kitty reports healthy and exits 0 at (3), while
aiohttp ignores `proxy=""` and connects directly. Do not let a change delete one
as "redundant".

## Kitty Bridge is the single writer of the CLI's environment

The workflow must **never** bind a name the Claude CLI reads — `ANTHROPIC_API_KEY`,
`ANTHROPIC_AUTH_TOKEN`, `ANTHROPIC_BASE_URL`, `ANTHROPIC_MODEL`, or the
`ANTHROPIC_DEFAULT_*_MODEL` tiers — into an `env:` key. A value bound there
reaches the CLI **without** passing through the bridge, which is the only thing
that overrides the child's endpoint and credentials.

- The `anthropic_api_key:` action input is different and is deliberate: it only
  satisfies the action's non-empty startup gate, and kitty overrides the value in
  the child before it reaches any provider. It is bound to
  `secrets.KITTY_CREDENTIALS_JSON` so it rides on a secret that exists rather
  than on a retired one; a reference to a deleted secret resolves to `""` and the
  action never launches, reported as `fatal, no execution record` while pointing
  at settings that are all correct.
- **There is no model pin, and that is the design.** The model is the kitty
  *profile's*, injected into `~/.claude/settings.json`, whose env block outranks
  process env. A `--model` flag is a CLI argument and outranks both, so adding
  one does not pin the reviewer — it overrides the routing. A profile is a
  balancing pool of members with different models, so "the profile's model" names
  nothing to compare a pin against. **Flag any pull request that adds `--model`.**
- `path_to_claude_code_executable` pointing at the kitty wrapper is what makes
  the action use the bridge and skip its own CLI install. Omitting it on either
  attempt reverts that attempt to an unbridged CLI.

## Secrets in workflow YAML

- **Read secrets through `env:`, never by interpolating `${{ }}` into a `run:`
  script.** A `${{ }}` expression is substituted as *text* before bash sees the
  line, so a value containing a quote or `$(...)` is executed rather than
  compared. Flag the shape wherever it appears, even for a value only an admin
  can set — the next person copies it.
- Nothing that carries a secret may be uploaded as an artifact. The kitty debug
  log holds the bridge token and the full review prompt; only the **filtered
  timeline** travels, and the raw file stays on the runner. A change that adds it
  to `Upload review artifacts` is a critical finding.

## Prompt assembly

- The prompt is passed to the action as a single value, and past a size the OS
  refuses to start the process at all (`Argument list too long`). Measured
  upstream: 113,956 bytes served, 123,799 failed. `redact_prompt.py` bounds it and
  **never fails the step** — a shallower review beats a blocked merge.
- The `$GITHUB_OUTPUT` heredoc delimiter is randomised per run because the prompt
  carries the pull request conversation: a fixed delimiter is something a
  commenter could write on a line of its own to truncate the prompt or fail a
  required check. Do not replace it with a constant.
- `redact_prompt.py` splits on `<!-- REVIEW-SECTION: n -->` **markers, not
  headings**, for the same reason: a redactor that split on headings would take
  its structure from the untrusted input it exists to bound.

## Failure handling

- **Any outcome other than a posted review fails the job.** With one provider
  there is no next key, so "no review was produced" means the change would merge
  unreviewed and a green check would claim otherwise.
- The `exhausted` / `fatal` split is kept even though both fail, because it is the
  difference between "top up the balance" and "fix the workflow".
- **No rendered surface may assert that a re-run cannot help.** That claim was
  wrong twice: a provider that hangs produces the same empty execution record as
  a misconfiguration, and both observed occurrences cleared on a plain re-run.
- `continue-on-error: true` on the model steps, the notice builders and the
  evidence captures is deliberate: without it the job dies before anything
  classifies the failure, comments on the pull request or writes the summary — a
  red check with no explanation anywhere. Removing one is a finding; adding one
  to a step whose failure *should* fail the run is also a finding.
- A step that runs between `Interpret` and `Resolve` and can fail without
  `continue-on-error` will suppress a review that had already succeeded, because
  the later steps carry an implicit `success()`.
- 🔴 **`Resolve outcome` carries `always()`; the steps that speak to the pull
  request must not.** A cancelled job skips every step on the implicit
  `success()`, which used to include `Resolve outcome` — leaving `Write run
  summary` to default to `fatal` and announce a misconfigured workflow about a
  run that was merely killed at a cap. That is a wrong instruction: the correct
  response to a cap kill is to re-run. But `cancel-in-progress: true` makes
  superseded cancellations routine, so `always()` on `Build failure notice`,
  `Post failure notice` or `Fail when no review was produced` would comment and
  annotate on every rapid push. Flag a change that adds `always()` to any of
  those three, and flag one that removes it from `Resolve outcome`.

## Runner and caps

- `runs-on: ubuntu-latest` for the review job, for `ci-required` and for
  `docker-publish.yml`'s `build-and-push`, `ubuntu-slim` for the two
  review-system jobs in `ci.yml`, and a `${{ matrix.os }}` over `ubuntu-latest`
  and `windows-latest` for the broad test job — all GitHub-hosted, **not** the
  self-hosted fleet the upstream repository uses. This repository is public, and a
  runner group's "Allow public repositories" setting is off by default, so it
  reaches no self-hosted group at all. A change that moves either back to
  `[self-hosted, ...]` needs to say what changed about that grant, or it will
  silently never run.
- 🔴 **A `timeout-minutes:` above the runner's platform ceiling is a fiction, and
  nothing warns.** `ubuntu-slim` is a single-CPU runner with a **15-minute job
  ceiling that cannot be raised from configuration** (GitHub: *"The job timeout
  for single-CPU runners is 15 minutes. If a job reaches this limit, the job is
  terminated and fails."*). The review job declared 60 on that label and was
  killed mid-run five times on a merge-gating check before anyone paired the two
  lines. Ordinary GitHub-hosted labels are 6 hours. **Flag any change that moves
  a `runs-on:` or a `timeout-minutes:` without saying what it did with the
  other** — `DeclaredJobCapIsEnforceableTests` pairs them, and a change that
  weakens or deletes that guard to make an edit pass is a critical finding.
- ⚠️ **`ubuntu-slim` is one of GitHub's STANDARD PUBLIC labels, not something the
  organisation grants.** An earlier version of this file and of the workflow said
  the opposite, and that belief is why a documented platform limit was hunted for
  in organisation settings. Its distinguishing property is the ceiling above, not
  its availability.
- 🔴 **An unreachable runner label is completely silent, and that is the most
  expensive thing to know about this file.** A job asking for a label nothing
  offers queues **for ever** — no error, no annotation, no timeout. A typo and an
  ungranted runner are indistinguishable. Measured here: three jobs queued over
  fifteen minutes while a GitHub-hosted job on the same pull request finished in
  55 seconds. So flag any change to a `runs-on:` label that the pull request does
  not explain, and treat "the check never appeared" as a label question first.
  `ubuntu-latest` is the always-available fallback.
- **A runner image may be missing a tool the action shells out to.** `unzip` is
  the known case and the preflight step covers it. A change that adds a step
  invoking a new tool should add it to that preflight call — nothing else will
  catch it, and it will fail inside a third-party action's log rather than at a
  step that names the package. ⚠️ The slim-image argument this bullet used to
  carry is **expired**: the preflight's only caller moved to `ubuntu-latest`,
  which carries `unzip`. The reason that survives is the one that never depended
  on the image — `unzip` is invoked inside a third-party action two levels down
  and is named nowhere in this repository, so no scan of `run:` blocks finds it.
- A capability label declares memory and **nothing else**, which is why
  `ci_preflight.sh` probes for `unzip` before the action shells out to it. The
  fleet is not homogeneous. A new job that invokes a tool without a preflight call
  fails only when placement is unlucky, and the re-run passes — the most expensive
  failure class there is.
- `timeout-minutes` is a backstop, sized for two attempts' tails, and is only a
  backstop when the runner will honour it — see the ceiling bullet above.
  `API_TIMEOUT_MS` is what bounds a single hung call and must stay well below it,
  so a hang fails as a timeout with a diagnostic rather than being killed by the
  job cap with none.

## Forks

The job runs only for same-repository, non-draft pull requests, and **on a public
repository that condition is a security control rather than a convenience.**

GitHub already refuses to pass secrets to a workflow triggered from a fork — the
`GITHUB_TOKEN` is the only exception — so a stranger's pull request could not
reach the bridge credentials in any case. What the `if:` adds is that such a run
does not start at all, instead of starting and failing in a way that reads like a
misconfiguration.

⚠️ **The runners are GitHub-hosted, not self-hosted** — this paragraph said
otherwise until the first automated review of the pull request that added it
caught the contradiction. The distinction matters for how you weigh a change
here: on a self-hosted fleet a fork run is an *arbitrary-code-on-our-machines*
problem, and on a hosted runner it is a *secrets and spend* problem. Both justify
the guard; only the first justifies it as the sole line of defence.

Weakening the `if:` is a **critical** finding either way. Two specific forms:
adding `pull_request_target`, which runs in the base-branch context **with**
secrets and is the classic exfiltration vector; and dropping the head-repository
comparison.

## Bots

Exactly one bot may start a review: `allowed_bots: "dependabot[bot]"`, on both
attempts, pinned by `DependabotIsTheOnlyAllowedBotTests`. The action refuses any
other bot actor. Dependabot's branches live in this repository, so the `if:`
above admits them; its runs see only **Dependabot** secrets, which is why the two
`KITTY_*` secrets are stored there too (`.github/review/README.md`, setup step 2).

What this admits, stated plainly: a Dependabot pull request's description quotes
upstream release notes, which are third-party text, and that text reaches the
prompt, as public comments on any pull request already do. The reviewer can
read the bridge credential (from the kitty store or its own environment), and
`post_review.py` does not redact it. The fix that would hold is redaction at the
posting boundary, keyed on the credential store's values; denying a directory
would not.

Widening `allowed_bots` (another bot, or `*`) is a **critical** finding. `*`
admits every App that can push a branch here, not only the actor we decided to
trust.

## `docker-publish.yml`

Every section above is about the review system and the merge gate. This one is about
the other kind of workflow here: it builds something instead of reaching a verdict,
and it is the only one that writes to a registry. Judge it on different terms.

**It runs on pull requests from forks on purpose**, which is the opposite of the
section above. That section asks two questions, and both still have answers.
Secrets: the job pushes nothing on that path and needs no credential, so there is
nothing for a stranger's branch to reach. Spend: standard GitHub runners are free on
a public repository, and the `concurrency` group keeps one pull request to one
running build. Removing that group, or moving this job to a paid runner, brings the
spend question back.

- **`packages: write` is all the access it has, and that is what to protect.**
  `contents: read` is for the checkout and nothing more. If a change adds a
  permission, or uses a personal access token where the built-in `GITHUB_TOKEN`
  works, it should say what the token can now do that the job could not do before.
- 🔴 **The login step skips pull requests on purpose.** Nothing is pushed on that
  path, so logging in there would authenticate for work that never happens.
  Deleting that `if:`, or pushing on the pull-request path, is a finding.
  ⚠️ **Read the usual reassurance carefully, because it is narrower than it
  sounds.** A pull request from a **fork** gets a read-only `GITHUB_TOKEN`, so
  `packages: write` is reduced to read and a push fails regardless — but a pull
  request from a **branch in this repository** gets the declared `packages: write`,
  and this repository takes both shapes. For the branch shape the `push:`
  expression is the only thing standing between a pull request and a publish, and
  `docker/build-push-action` defaults `push` to false, so deleting it stops
  publishing silently and green. `PublishConditionIsPairedTests` now pairs the two
  lines and pins the predicate; a change that weakens or deletes that guard to
  make an edit pass is a critical finding.
- **Three lines are keyed to the publishing path, not two.** `push:`, the login
  `if:`, and `cache-to:` all carry `github.event_name != 'pull_request'`. A change
  to "when does this publish" has to move all three or the workflow does half of
  publishing.
- **`provenance:` is declared rather than defaulted.** Left unset, the action
  picks a mode from the repository's *visibility*, so the same file would mean
  different things on a public and a private repository. What the job publishes
  besides the image — attestation manifests, which the package page shows as
  `unknown/unknown` rows, and the full build environment under `mode=max` — is
  part of the change, and a pull request that flips it should say which it wants.
- **The version tag is read from `pyproject.toml`, never written here.** A literal
  version in the workflow is a second place to bump. `VersionTagIsDerivedTests`
  runs the extraction step against the real file, so a `sed` that silently yields
  nothing is red rather than a blank tag on the package page.
- **`platforms:` lists every architecture the image is published for.** Removing one
  to make the build faster stops publishing for those users without anything going
  red. A change that does it should say so. Adding one only works where the base
  image and Debian's `chromium` both exist for that architecture.
  `PublishedPlatformsArePinnedTests` pins the set and holds README to naming the
  same architectures, so adding one stays red until the README line tells those
  users the image is now for them.
- **README's registry paths are paired to the repository.** The image name is
  `${{ github.repository }}`, resolved at run time, so it appears nowhere in the
  tree while README writes it out three times.
  `ReadmeNamesThePublishedImageTests` compares every `ghcr.io/` path against the
  repository README's own Compose build context names.
- **`permissions:`, the `concurrency` group and `flavor: latest=false` are each one
  line whose loss is invisible from a green run**, so `PublishSurfaceIsDeclaredTests`
  reads all three, plus `provenance:` and the `enable={{is_default_branch}}` on the
  `latest` tag.
- **This job is one of exactly two that no `ci-required` run waits on.**
  `JOBS_OUTSIDE_THE_REQUIRED_AGGREGATE` records both — the other is this file's own
  review job — and `AggregateExemptionIsRecordedTests` fails when a third appears
  without being recorded. Note what that set is *not*: what actually blocks a merge
  is branch protection, which no file here can read, so the set is measured against
  the aggregate and not against "the merge gate".
- 🔴 **`cache-to` runs only on the publishing triggers, and the reason is scope, not
  permissions.** A pull request *can* write the cache. What it cannot do is write
  somewhere another run will read it, because the entry belongs to that pull
  request's own merge ref. It still uses the repository's shared 10 GB, and over that
  limit GitHub deletes caches by last access date, oldest first. So writing it on
  pull requests trades away the default branch's older layers for entries only a
  re-run of the same pull request could use. A change that turns it on everywhere
  should say what it expects to gain.
- **`mode=min` is paired to the `Dockerfile`'s stage count, not chosen by taste.**
  `max` exports intermediate layers, which only pays off on a multi-stage build;
  this `Dockerfile` has one `FROM`, so the two modes export the same layers and
  `max` just spends more of the 10 GB. `CacheModeMatchesTheBuildTests` fails if a
  second `FROM` lands without the mode moving with it, and a pull request that
  wants `max` over a single stage has to change that case and say why.
- The 60-minute limit fits under `ubuntu-latest`'s ceiling of 360, and it is the same
  limit `tests-broad.yml`'s matrix and the review job use. It is a safety net rather
  than a budget, and not a claim about which job is slowest: the arm64 half runs
  under emulation, so a stuck build would otherwise hold a runner for six hours. See
  the ceiling bullet above.
- **A published package is private until someone changes it.** GitHub creates a new
  container package as private even under a public repository, and a package inherits
  the repository's permissions but not its visibility. This is the one thing the
  repository produces whose reachability no file here controls, so changing the
  README's pull instructions is not the same as changing what readers can pull.

## Actions and pinning

- Third-party actions are referenced at a floating major (`@v1`, `@v6`). The
  Claude CLI version installed alongside is pinned as a literal and is re-synced
  as one change when the action bumps. A CLI version bump with no note about the
  action's own pin breaks that pairing.
- `permissions:` is least-privilege and each grant has a reason:
  `issues: write` is there because conversation-tab comments are *issue* comments
  and two steps POST them — a read grant 403s on exactly the run that has nothing
  else left to tell anybody.

## The scripts

Every script under `.github/review/scripts/` except `select_rules.py` is carried
from upstream **verbatim** so fixes stay portable. A change to one of them here
is a fork: it needs a stated reason and it should be considered for upstreaming.
`select_rules.py`'s `RULE_SPECS` is the half that is ours — a new source
directory that no pattern matches means pull requests touching it are reviewed
with **zero rule files loaded**, which is the defect shape upstream recorded when
a 397-file directory matched nothing for months.
