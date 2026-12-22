# CI host enrollment

The private `tauceti-fleet` GitHub App belongs to TauCetiProject. Its installation
selects only TauCeti and grants repository Actions/read, Commit statuses/read,
Metadata/read, and organization Self-hosted runners/write. It cannot change
repository code. The organization permission can manage all organization runners;
the broker enforces the narrower host policy instead of distributing that
permission to volunteers.

The service runs at https://fleet.taucetiproject.org in the dedicated TauCeti
Cloudflare account. It keeps its App private key and admin credential in Worker
secrets. A strongly consistent Durable Object holds hashed invitation and host
credentials, host revocations, runner ownership, and pending registration records.
GitHub installation tokens refresh automatically and stay in service memory.
Read and runner-management calls use separately narrowed installation grants.

The production App ID is `5419123`; installation `173945187` selects repository
`1256881326` (TauCeti). On 2026-10-22 the live acceptance check enrolled a temporary
host, verified policy, registered runner `94772`, verified its scoped inventory,
removed it, revoked the host credential, and confirmed subsequent requests were
rejected. It booted no guest and ran no CI job or AI worker. Existing hosts retain
their current credentials and configuration.

## Add a volunteer host

From this directory, an operator with the private local admin credential runs:

```sh
python3 scripts/setup.py invite --name chris-server --ci both
```

The invitation authorizes PR and staging jobs. Omitting `--ci` authorizes staging
only. The host chooses its own runner count with local `--max-jobs`; operators do
not set another ceiling in the broker. Existing stored enrollment counts are
ignored, including for older controllers: `/v1/policy` reports the protocol's
4096-slot bound in its legacy `max_jobs` field. Invitations and host inventory no
longer expose a per-host count. Old API callers' `max_jobs` values are ignored.
Adding job classes applies live; removing one still requires retiring registered slots first.

Rolling back to a broker that enforces enrollment counts requires restoring a
`max_jobs` field on every host record before switching code. Otherwise that broker
defaults hosts without the field to one slot. Reverting code alone is insufficient.

The command saves a seven-day enrollment code in a private file under
`~/.config/tauceti-ci-broker/invitations/`. Transfer that code privately to the
volunteer. No GitHub PAT or App private key goes to the host.

Use `--expires-in-days N` to choose 1–30 days. To extend an existing unredeemed
code, add `--token-file PATH`; a redeemed invitation cannot be extended or reset.
This deadline only controls enrollment. Once enrolled, the host credential
continues working until the operator revokes it.

On the volunteer's Linux x86-64 server:

```sh
uv tool install git+https://github.com/TauCetiProject/TauCetiFleet.git
tauceti-fleet enroll local
# Paste the one-time enrollment code at the hidden prompt.
tauceti-fleet prepare local
tauceti-fleet doctor local
tauceti-fleet enable local --ci both --max-jobs 2 --ci-vcpus 16 --ci-memory-gib 32
tauceti-fleet status local
```

For unattended enrollment, `--token-file PATH` reads the one-time code from a file.
Enrollment always requires an explicit machine. From your laptop, you can instead
run `tauceti-fleet enroll chris`, where `chris` is an existing SSH hostname or alias.
Fleet installs its release over SSH and redeems the code on that server. Its
machine identity and permanent credential are generated there; the credential
stays there. The laptop remembers the server's identity and SSH alias so subsequent
`prepare chris`, `doctor chris`, `enable chris --ci both`, and `status chris` operate on
the same server. `--token-file` is read on the machine running the command.
Subsequent commands check the remembered machine identity before acting, so
repointing an SSH alias does not silently activate a different server.
For an intentional replacement, revoke the old machine's broker credential first
and use `enroll HOST --replace-machine` with a fresh invitation. This explicitly
replaces the alias's inventory entry. Machine-bound CI credentials cannot be
copied through `add --profile`.

The host still needs Python 3.11+, uv, git, systemd user services with cgroup v2
resource controls, KVM access, sufficient disk/RAM/CPU, and the QEMU/cloud-init
tools (or Nix to fetch them). `doctor` reports these requirements. Workers-only
readiness failures do not block CI. Enable lingering for logout/boot persistence.

Enrollment generates and persists the host's credential before redeeming the
invitation, so retrying a lost response does not create a second identity. It
does not enable CI, enable workers, grant a budget, or authenticate any AI agent.
It preserves an existing worker profile and identity. Software updates retain
the enrolled server's credentials without copying the operator machine's profile.
`prepare` currently installs the worker package alongside the CI image, but does
not run workers. A host whose CI is enabled must drain its CI before enrollment or CI
reconfiguration. A host that runs only workers needs no drain: while its CI is disabled and no
guest or registration is outstanding, `enroll`, `prepare` and `enable --ci` change only CI
settings and leave its workers running. Run `update` first, so the release `enroll` installs is
the one the controller runs. Worker settings such as the profile still need a drain.

Every slot has a separate GitHub registration and pending-registration record.
The service issues class, machine, and instance labels; a PR-only guest never
receives the legacy staging label. Revocation covers all slots, and reconciliation
selects one slot without releasing another slot's ambiguous registration.

A drained host clears definite, unused registration intents automatically. An
ambiguous registration still requires reconciliation before cleanup can finish.
Slot migration is one-way: drain all hosts before rolling back to a broker that
only understands the legacy single-runner record, and migrate stored records back
explicitly. Reverting broker code alone does not restore the old record format.

## Operator controls

```sh
python3 scripts/setup.py hosts
python3 scripts/setup.py revoke --machine-id HEX_ID
python3 scripts/setup.py reconcile --machine-id HEX_ID --slot 0
# Add classes live; removing a class requires retiring the host's registered slots first:
python3 scripts/setup.py capacity --machine-id HEX_ID --kinds pr,infra
```

Revocation immediately rejects future host requests and discards the stored JIT
configuration. It removes an idle GitHub registration when GitHub is reachable;
acquired jobs can finish. Repeat revocation to finish cleanup after an active job
or an upstream outage. It does not remotely terminate a VM or erase credentials
already delivered to a host. Re-enrolling a revoked machine requires operator recovery;
fresh invitations cannot silently undo revocation.

Each host may have one registered runner per locally chosen slot (indices 0–4095).
The service fixes its group, labels,
and name prefix, rechecks trusted main-workflow restrictions before registration,
and filters runner inventory/deletion and job results to that host. It proxies
only specific read-only TauCeti CI metadata endpoints, not arbitrary GitHub APIs.
One-time JIT configurations reach guests; host credentials do not.

An ambiguous GitHub registration reserves capacity and schedules a durable
recovery alarm before making the GitHub request. After two minutes, recovery
checks the complete trusted-group inventory, rechecks and removes only offline
runners with that exact reserved name, and clears the reservation. The host's
existing retries then resume registration without an upgrade or operator action.
Active matches, incomplete inventories, policy errors and upstream outages keep
their reservation and retry with backoff up to fifteen minutes. Recovery runs
without incoming host requests and continues beyond the platform's six automatic
alarm retries. The operator's `reconcile` command uses the same recovery checks.
GitHub API errors never trigger blind registration retries. Definite registration
rejections release their reservation immediately.

The `hosts` command includes pending timestamps, a sanitized original failure,
recovery attempts, the latest recovery error and the last successful recovery.
Logs retain only structured recovery events, GitHub HTTP status and request IDs;
they exclude tokens, callback URLs, exception messages and upstream bodies.
Invocation logs stay disabled to avoid recording enrollment URLs. Every request
that fails with an exception (HTTP 503 `request failed`) logs `request_failed`
from the Worker and, if the Durable Object's code threw, `registry_request_failed`
from the object: method, the matching known route template (else `other`),
error class, GitHub status and request ID, and the platform's
`retryable`/`overloaded` flags. Only a Durable Object platform error keeps its
message (overload, reset, lost connection). An exception leaves the object as a
message-free `RegistryFailure`, since Cloudflare logs uncaught exception
messages even with invocation logs off. Workers Logs keeps these for the plan's retention, 7 days on
Workers Paid; query them in the dashboard under Workers, tauceti-ci-broker, Logs.

`/healthz` returns HTTP 503 if the App is unconfigured or a registration remains
pending for ten minutes. It exposes only aggregate counts and adopts existing
reservations that predate automatic recovery. The `CI broker health` GitHub
Actions workflow checks this endpoint every ten minutes, including availability
and response shape. Normal Actions failure notifications apply; operators should
subscribe to workflow failures in their GitHub notification settings. Scheduled
runs can be delayed by GitHub. This check detects broker availability and stuck
registrations; it does not assert that every volunteer host is online or that a
CI job has completed successfully.
The host persists its runner request identity before registration and retains
local ownership when broker retirement fails, so interrupted registration and
retirement can recover without requesting extra capacity.

The service stores ownership for the latest 4096 issued runners per host, which
bounds record size. A sufficiently old deferred result can therefore age out.
Each host record shares the [2 MB SQLite key/value limit](https://developers.cloudflare.com/durable-objects/platform/limits/); very large hosts may require separate slot records.
The service deliberately serializes decisions in one Durable Object; revisit
sharding if fleet size makes this a throughput bottleneck.
Authenticated host requests have a burst allowance of 32 and replenish one
request per ten seconds per active slot, counting between one and 32 slots.
Empty slot records do not increase this request allowance. This throttle does
not limit how many runners a host can register.
Readiness policy is cached for at most one minute;
registration and reconciliation always verify a fresh policy.

CI hosts require trusted operators. The build workflow supplies a separate CI
status App private key to its runner, and the host can also falsify build results.
Keeping Fleet administration credentials on the broker does not remove that
existing trust in the build server. Invitations should be issued only for hosts
whose operators are trusted with the CI workflow's credentials and results.

## Priority PR builds

GitHub gives a free runner to the oldest queued job its labels match, so Fleet PR builds start
in queue order. While TauCeti's `FLEET_PRIORITY_LABEL` Actions variable names a PR label (empty
is off), TauCetiTools' picker sends the PR builds of PRs carrying it to the
`tauceti-fleet-pr-priority` class instead of `tauceti-fleet-pr`. Every PR runner the broker
registers offers both classes, so a priority build can use any of them.

A host may ask for a priority-only runner (`priority_only` on `POST /v1/runners`, PR runners
only). It offers `tauceti-fleet-pr-priority` and none of the build classes, so only a priority
build can take it, however many ordinary PR builds queued first. Updated PR-only hosts with a
github-state credential ask for one when a general PR slot frees while more priority builds
wait than their unassigned priority-only guests cover. They read the queue by asking
github-state for a refresh (at most one scan per two and a half minutes) and fall back to its
cache. A priority-only guest still unassigned 90 seconds after coming online is retired, and its
slot registers an ordinary guest next. A lost reply is replayed with the same choice; the other
choice cannot reuse the slot's registration. Staging, mixed PR and staging, reserved and special
slots never register priority-only runners, so staging capacity is unchanged.

The share of a host's PR slots that may be priority-only is bounded, so the rest register
runners that take any PR build, oldest first. Every priority-only guest the host holds, busy or
idle, counts against the bound, as does a pending priority-only registration (it is replayed
with the same choice); once the bound is reached, freed slots register ordinary runners however
many priority builds wait. The bound is `ci_priority_max` in `host.json`. Unset, it is half the
host's PR-only general slots, rounded down, and at least one when there are any: 7 of 15 on
chungus5. Set it with `tauceti-fleet priority-max HOST --slots N` (`0` registers no new
priority-only runners; any value from the slot count up to 4096 allows every slot), restore the
default with `--default`, and show it with no flag. The change applies live on the controller's
next pass, with no drain, admission change or guest restart. Lowering it retires nothing:
priority-only guests above the new bound finish their builds, or retire unassigned as above,
and their slots then register ordinary runners.

## Special runner classes

Operator hosts can be authorized for `queue-control` and `pr-status` as well as
`pr` and `staging`:

```sh
python3 scripts/setup.py invite --name tauchonki2 --kinds pr,staging,queue-control,pr-status --expires-in-days 1
```

The broker, never the host, chooses each runner's group: `pr` and `staging` go to
group 3 (`TauCetiFleet`), `queue-control` to group 6 (`TauCetiQueueControl`) and
`pr-status` to group 7 (`TauCetiPRStatus`). One runner carries either build
classes or exactly one special class. Before each registration and each recovery
the broker freshly checks the target group: its name, workflow restriction and
selected workflows, and for groups 6 and 7 selected-repository visibility with
exactly `TauCetiProject/TauCeti`. Group 6 must select TauCeti's `pick-runner.yml`,
`pr-build.yml` and `publish-lake-cache.yml` at main, and may add only the shared
harness entries below. Group 7 must select exactly TauCeti's `pr-status.yml` and
`pr-labels.yml` at main. A widened group stops registration in that group only.
Pending reservations record their group, and recovery rechecks it and removes
only same-named runners in that group; reservations from before this change are
group 3. Runner inventory lists the groups of a host's classes and registered
slots (group 3 alone for build-only hosts), so special runners can be observed,
retired, suspended and recovered like any other, a special group's outage does not
affect build-only hosts, and runners in other groups are never touched. `/v1/policy` keeps `runner_group_id: 3` and adds
`groups: {"queue-control": 6, "pr-status": 7, "infra": 8, "docs": 9, "nightly": 10}`, which hosts compare with their
local `ci_protected_slots`. `/v1/groups` returns that mapping and the host's
classes without the group 3 check, so group 3 drift does not stop special slots. The `control` and `roadmap` classes (TauCetiRoadmap)
are outside the App installation and stay unsupported.

The `docs` class runs TauCeti's API docs build in group 9 (`TauCetiDocs`). The broker
requires selected-repository visibility with exactly `TauCetiProject/TauCeti`, and exactly two
selected workflows: TauCeti's `api-docs.yml` and the shared harness's `api-docs.yml`, both at
main. Runners carry `tauceti-fleet-docs`; hosts run them in protected slots
(`ci_protected_slots` kind `docs`), in a fixed-size VM.

The `nightly` class runs TauCeti's clean from-source verification in group 10
(`TauCetiNightly`). The broker requires selected-repository visibility with exactly
`TauCetiProject/TauCeti`, and exactly two selected workflows: TauCeti's
`nightly-verify-schedule.yml` and the shared harness's `nightly-verify.yml`, both at main.
Runners carry `tauceti-fleet-nightly`; hosts run them in protected slots
(`ci_protected_slots` kind `nightly`), in a fixed-size VM with its own disk.

The `infra` class runs CI for our own infrastructure repositories (TauCetiCI,
TauCetiFleet, TauCetiTools, TauCetiWorker and embeddings) in group 8 (`TauCetiInfra`).
Those repositories take pull requests only from us and our agents, so the group has no
workflow restriction; instead the broker requires selected-repository visibility
with exactly those five repositories, checked like the other special groups.
Their workflows target the group only for same-repository pull requests and
pushes, and the repositories require approval before fork pull request workflows
run. Hosts run infra in protected slots (`ci_protected_slots` kind `infra`) on the
native-disk backend, below PR builds' CPU weight. The App installation does not
cover these repositories, so Fleet records no per-job result for infra slots.

## Shared-harness entries

TauCeti runs its shared harness from TauCetiTools `main`. `TauCetiFleet` admits
`TauCetiProject/TauCetiTools/.github/workflows/pr-build.yml@refs/heads/main`,
`api-docs.yml@refs/heads/main` and `nightly-verify.yml@refs/heads/main` (TauCeti's API-docs and
nightly verification jobs, once their TauCeti files are stubs calling Tools), and
`TauCetiQueueControl` admits `pr-build.yml` and `publish-lake-cache.yml@refs/heads/main`.
TauCetiTools' `workflow-contract.yml` checks that every Tools job reaching a restricted group is
defined in a file the group's entry here admits.
These are static entries an organization owner sets once; the broker never edits
runner groups. Host and broker policy accept no other harness entry: no exact
revision, no other branch and no fork.


```sh
npm ci
npm test
python3 scripts/setup.py prepare
# Open the printed one-hour link in your signed-in GitHub browser and create the App.
python3 scripts/setup.py collect
# Open the printed organization App settings link and install only on TauCeti.
python3 scripts/setup.py inspect
python3 scripts/setup.py activate
```

`prepare` deploys the service and uploads the admin credential. GitHub requires
browser creation/installation. The callback checks a one-hour random state and
stores only the one-use manifest code; `collect` exchanges it and saves credentials
privately on the operator's machine. It persists the conversion response before
converting the private key so recovery does not consume a second code. `activate`
verifies installation permissions, selected repository, and runner group 3 before
uploading the App credentials as secrets. Raw credentials never appear in command
arguments, logs, public responses, or repository files. Request logging is disabled.

For later code changes, `npm run deploy` preserves configured secrets. Run
`npm test` first. The existing PAT/SSH deployment path remains available for
previously configured hosts.

Temporary placement suspension uses authenticated `POST /admin/hosts/ID/suspend`;
`POST /admin/hosts/ID/resume` restores it. Suspension retains the host credential,
blocks new runner/JIT registrations and retires idle registrations. GitHub JIT
labels are read-only; busy one-job runners finish and deregister normally. Acquired jobs continue; monitoring, inventory and
retirement remain available. No host reinstall or re-enrollment is required.
Check `cleanup_pending` and retry a partial operation before treating exclusion
as complete. Resume unblocks registration with the same credential and existing authorized
CI classes; it does not restore a revoked credential.
