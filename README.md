# TauCetiFleet

Deploy TauCeti workers and disposable CI runners under an ordinary Linux account.
Each host manages its own resources. GitHub assigns CI jobs; there is no fleet
server, enrollment token, or SSH connection from CI to the hosts.

Installation is inactive by default. It does not enable production CI, start paid
workers, change existing worker definitions, or copy budget grants.

## Install and inspect

For a volunteer contributing CI without AI workers, use [host enrollment](services/ci-broker/README.md):
an operator supplies a one-time code, and the volunteer runs `tauceti-fleet enroll local`
on the server, or `tauceti-fleet enroll SSH_HOST` from a machine with SSH access.
The host needs no GitHub login, model credentials, or budget. It receives only a
revocable credential for its own disposable runner; the GitHub App key stays on
the enrollment service. Enrollment installs inactive services; `prepare` and
`enable local --ci staging` remain explicit.

Install with `uv tool install git+https://github.com/TauCetiProject/TauCetiFleet.git`
(or `uv tool install .` from a checkout). From the operator's
machine, use existing SSH aliases, authentication, and known-host verification:

```sh
tauceti-fleet add kim@big-server
tauceti-fleet add kim@small-server --no-ci
tauceti-fleet doctor big-server
tauceti-fleet prepare big-server
tauceti-fleet doctor big-server --smoke
tauceti-fleet status
```

`add local` installs on the current account. Hosts require Python 3.11+, Linux
x86-64, systemd user services, and usable CPU/memory cgroup controls; a Mac can
take the workers role alone, see [macOS hosts](#macos-hosts). The operator
needs `gh` to reuse a selected stored GitHub credential. `prepare` installs the
latest Worker main revision using user-local uv, and fetches pinned QEMU/cloud-init
tools through an existing Nix installation when necessary. Without Nix, provide
`qemu-system-x86_64`, `qemu-img`, and `cloud-localds` in the user's PATH. No command
automatically invokes host sudo or installs a privileged container daemon.

The first preparation downloads a checksum-verified Ubuntu image and Actions
runner plus pinned GitHub CLI, boots a 2-vCPU/2-GiB guest to prepare the base image, and tests two fresh
overlays. Smoke tests verify guest execution, the offline filesystem sandbox,
and disk replacement without registering with GitHub or calling a model.

PR-dedicated CI slots use [disk-backed native runners](docs/native-runners.md)
by default. After `prepare`, `enable HOST --ci pr` automatically prepares their
private OS image before registration; there is no separate native opt-in.
`prepare` also exports that image for an already configured PR role. Standard
live updates provision a missing native image before controller handover, leaving
healthy jobs and admissions running. The prepared image and host role persist
across restarts. Staging and mixed PR/staging registrations remain on VMs; a mixed
host with reserved staging slots uses native for its other slots.


`doctor` reports evidence, the affected role, a next step, and an administrator
request where necessary. For example, lack of `/dev/kvm` access blocks CI but
does not require a workers-only host to obtain virtualization access. Missing
lingering produces a persistence limitation and the request
`loginctl enable-linger USER`; the installer does not attempt that privileged
operation. Existing administrator resource allocations remain authoritative.
Worker readiness also checks `gh`, `git`, `uvx`, `jq`, `lake` (elan), and the
profile's agent CLI (`claude`, `codex`, or both for `auto`) in the account's PATH,
plus `bubble` and `incus` when the profile selects the bubble sandbox. Missing
tools block worker activation with a remedy.

On the SSH control host, install the CI autoscaler as a persistent user service with:

```sh
tauceti-fleet install-ci-autoscale chungus5 --machine-id MACHINE_ID --minimum 1 --maximum 15
```

The unit runs `tauceti-fleet ci-autoscale` from the installed Fleet release, so a restart after
`update local` picks up new code; rerun the installer to change its bounds. It loads
`github-app.json` and `github-private-key.pem` from `--github-app-dir` (default
`~/.config/tauceti-queue`, the queue App, which has `actions: write` on TauCeti) with
`LoadCredential=`. Its recovery writes (force-cancel, rerun) then use a TauCeti-only installation
token; reads use tauceti-ai-for-science. The installer refuses to run while a drop-in exists for
`tauceti-ci-autoscale.service`. The App path needs the `cryptography` package (the `app` extra,
`pip install 'tauceti-fleet[app]'`, or a system Python that has it); without it the writes fail with
that message rather than falling back. It reads the host's existing
telemetry every 15 seconds, trims idle general capacity during RAM pressure, and
adds at most one slot after three minutes with spare memory for both guest growth
and compiler headroom. Build guest launches still obey the host's ten-second settling interval and
startup memory gate. One general slot is retained alongside staging reservations, even when reducing
capacity; an existing staging-only ceiling can recover a general slot when memory
allows it. The configured maximum is an experimental ceiling, not a reservation; normal worker and CI admissions remain enabled.

A recovery requires fresh telemetry, at least 90 seconds without CI admission,
no observed executing Lean processes, very low CI CPU, low RAM, and another 30
seconds of confirmation. Only a nonreserved guest individually using less than
0.2 CPU cores is eligible. The operator verifies the current runner/job ownership
and a `pull_request_target` event before recording a durable cancel/retire/full-run
retry transaction. Staging is never selected. GitHub requests happen only during
recovery, with exponential backoff up to five minutes on failures. An unavailable
write API still allows the verified stalled PR guest's RAM to be released; its
resubmission remains pending in durable state. Fresh cached capacity observations continue while a retry is pending; additional
recovery and growth wait for its resubmission. Restarting the service resumes that
transaction and verifies the increased run attempt before cleaning up registration.
`status` reads a prepared autoscale summary and identifies stale controller reports.

Directly administered hosts can set `ci_idle_pool: true` in their private
`host.json`. This keeps the reserved staging slots and one general idle guest,
grows the pool as jobs arrive, and counts running or assigned jobs anywhere in
the pool against `ci_max_jobs`. Reducing that limit preserves existing builds.
A fresh complete cached queue observation must confirm that no job targets an
idle runner before GitHub deregistration and VM teardown. GitHub refusal to delete
a busy runner leaves its VM running. Retired identities are retained for 48 hours:
if a picker races deletion and queues against an old instance label, the controller
recreates that identity within the shared cap, preserving its original CI classes.
This avoids changing GitHub's read-only JIT labels. Missing queue observations
retain guests and block pool growth, with an error in status.
The controller reads the existing capacity cache at most once per 30 seconds;
foreground status performs no new requests. Broker-enrolled hosts retain their
existing pool behavior.

## macOS hosts

A Mac takes the workers role and nothing else. `add`, `doctor`, `prepare`,
`enable --workers`, `workers`, `focus`, `status`, `drain` and `update` work
against it as they do against a Linux host:

```sh
tauceti-fleet add kim@mac-studio --no-ci
tauceti-fleet prepare mac-studio
tauceti-fleet enable mac-studio --workers
```

- **Services.** launchd agents stand in for the systemd units:
  `org.tauceti.fleet` (the controller) and `org.tauceti.fleet.observe` (status
  observations every five minutes) in `~/Library/LaunchAgents`, and
  `org.tauceti.fleet.workers` (the worker manager), which the controller loads
  from `~/.config/tauceti-fleet/launchd` so that it never starts without the
  controller. Their output goes to `~/.local/state/tauceti-fleet/logs`.
- **Login session.** LaunchAgents run only while the account is logged in at
  the Mac's desktop. `doctor` blocks without that session and notes when
  automatic login is off, since the services then wait for a login after a restart.
- **No CI.** `add` needs `--no-ci`; `enroll`, `enable --ci`, `native-runner`,
  `reserve-staging` and `doctor --smoke` are refused, and `doctor` lists no CI checks.
- **No CPU or memory limits.** macOS has no slices, so admission counts each
  worker as 4 GiB of memory. The controller admits at most as many workers as
  total memory less the OS reserve holds, and admits an idle worker only while
  free memory less the reserve holds another; a worker with a live round in
  progress (a heartbeat from the last 30 seconds) costs nothing. As on Linux, no
  new round starts while available memory is below the reserve. `status` shows
  the count and its reason and has no worker memory section.
- **Sandbox.** Rounds run on the host, the worker's default `host` sandbox.
- **Moving Fleet's directories.** launchd keeps the worker manager's loaded
  definition, which names the `TAUCETI_FLEET_*` directories, until it is
  unloaded, and Fleet keeps it loaded so that rounds survive `drain` and
  `update`. While it is loaded, `add` and the controller refuse other
  directories: drain the host, wait for its rounds to end, run `launchctl
  bootout gui/$(id -u)/org.tauceti.fleet.workers` on it, then repeat `add`.
- **PATH.** The agents inherit the PATH of the SSH session that installed them.
  That non-interactive PATH (zsh reads `~/.zshenv`) must provide Python 3.11+,
  `uv`, and the worker tools `doctor` lists.

## Profiles

The default `ai-for-science` profile reuses the existing science worker's key-file
path, GitHub identity, model settings, and shared GitHub-state service settings.
It transfers only the selected credentials, over SSH, into private host files.
It does not copy a whole home/config directory or embed secrets in process
arguments, unit files, logs, or repository configuration.

Override the default or add profiles in `~/.config/tauceti-fleet/profiles.json`:

```json
{
  "personal": {
    "anthropic_api_key_file": "/home/operator/.config/secrets/personal-anthropic",
    "github_account": "operator",
    "author_model": "YOUR_CLAUDE_MODEL"
  }
}
```

Then deploy with `--profile personal`. Repeating `add` on an active host applies a profile's
worker definition settings (`max_open_prs`, `author_model`, `author_effort`, `github_state_url`)
and credentials live, between rounds; other profile or resource changes need a drained host. Model credentials, GitHub identity, model,
and effort are independent settings.
Secret files must be private (`chmod 600`). A `github_token_file` may replace a
stored gh credential; `ci_token_file` separately supplies runner administration
permissions, and `runner_group_id` selects the trusted group described below.
`incidents` and `hold_declined` are described under [Attention](#attention).

Profiles default to Claude API billing. These optional keys describe a fleet on
Claude or Codex subscriptions; each applies to every worker slot:

```json
{
  "subscription": {
    "github_account": "operator",
    "claude_billing": "subscription",
    "agent": "auto",
    "sandbox": "bubble",
    "pace": "0:10,50:70,90:90"
  }
}
```

| Key | Values | Default |
| --- | --- | --- |
| `claude_billing` | `api`, or `subscription`: no API key is read or transferred, and workers follow the provider's quota windows instead of [grants](#grants) | `api` |
| `agent` | `claude`, `codex`, or `auto` (the worker chooses per round); `codex` and `auto` require `subscription`, and `auto` excludes `author_model` and `author_effort` | `claude` |
| `sandbox` | `host` or `bubble`. The worker runs only review rounds in Bubble and refuses work rounds there, so a `bubble` profile authors nothing. Bubble containers run under the Incus daemon, outside the worker slice, so its memory ceiling and CPU weight do not apply to them and host headroom at admission is their only bound; `doctor` warns | `host` |
| `pace` | Subscription pacing curve as `time%:budget%` points | the worker's curve |
| `progress_repo` | The TauCetiProgress repository progress rounds run, as `OWNER/NAME`; added to each worker's `env` as `TAUCETI_PROGRESS_REPO` | the worker's pin |
| `progress_ref` | The revision of it, as a full commit id; written as `TAUCETI_PROGRESS_REF` | the worker's pin |

With these keys alone a subscription profile carries no model credential. Sign
in to `claude` or `codex` as the host account before enabling workers; each
worker copies that login into its own home once and keeps following that
location. Unlike a model change, changing any of these keys on an active host
requires a drain before repeating `add`. A key removed from the profile returns
to its default.

Two more keys let a subscription profile carry the Claude sign-in, so the host
account needs none of its own:

```json
{
  "claude_token_file": "~/.config/tauceti-fleet/claude-setup-token",
  "claude_usage_credentials_file": "~/.config/tauceti-fleet/claude-usage/.credentials.json"
}
```

| Key | Holds | Lasts |
| --- | --- | --- |
| `claude_token_file` | The token `claude setup-token` prints. Every Claude agent on the host runs on it; it never rotates, so the workers share it | A year from when the file was saved |
| `claude_usage_credentials_file` | The `.credentials.json` of an ordinary sign-in to the same account, made for one host's fleet alone: `CLAUDE_CONFIG_DIR=~/.config/tauceti-fleet/claude-usage claude auth login`. A setup-token cannot read subscription usage, so workers read their quota windows through this login and renew it themselves (`auto_refresh`). Requires `claude_token_file` | About four weeks from the sign-in |

Both files must be private and are transferred like the other credentials. On
the host they are stored under `secrets/claude/` and `secrets/claude-usage/` in
the shape Claude Code reads, and `workers.toml` names only those paths
(`CLAUDE_CONFIG_DIR`, `TAUCETI_CLAUDE_USAGE_CREDENTIALS`). `doctor` and `status`
report the days left on each. The token gets a note thirty days before it
expires and the usage login four days before it stops renewing, each with the
command that replaces it; a lapsed one blocks worker activation.

Renewing a login replaces its refresh token, so once a worker has renewed the
usage login the operator's copy no longer works. A repeated `add` therefore
leaves the host's login in place unless the profile's file holds a different
sign-in. For the same reason a usage login renews on one host only: the
setup-token may go to every host, but `add` records in
`claude-usage-hosts.json` which host each usage login is sent to, before
sending it and whether or not `add` then succeeds, and refuses it to any other,
so give each host its own profile and sign-in. When the login is
due, either sign in again on the operator's machine and repeat `add`, or run
`tauceti-fleet claude-usage-login` on the host, which runs `claude auth login`
for the stored login and records when, so `doctor` counts the four weeks from
then; a profile may name a file the operator's machine does not hold when the
host is signed in that way. Adding or removing either key takes a
drained `add`; replacing a credential does not. A worker slot keeps the Claude
credential directory it first ran with, so give a host these keys before its
workers first start. On a host whose workers have already run, `add` with
`claude_token_file` refuses and names the slots that ran with another
directory, as does an `add` that removes both keys from a subscription host
whose slots ran with the stored token. Fleet keeps the directory each slot was
given in `claude-sources.json` in its state directory, so this holds across a
spell of API billing in between, which keeps a slot's source. A slot the
manager has retired loses its status file but keeps its isolated home, so it
counts as having run while that home holds `.tauceti-creds-source`. To move them, keep the workers role stopped and, for each named slot,
delete `.credentials.json` and `.tauceti-creds-source` from its isolated Claude
config directory (`state/<slot>/home/.claude` under the worker's data root,
which the refusal names: `TAUCETI_LEGACY_DATA_ROOT` when `worker_env` sets it,
else Worker's per-user root while that holds state and `worker-data/root` in
Fleet's data directory holds none, else the latter; the per-user root is
`$XDG_DATA_HOME/tauceti`, taking `XDG_DATA_HOME` from `worker_env` when that
sets it, even to an empty value, or `~/.local/share/tauceti` in the account's
passwd home when the value is unset, empty or relative) and its status file
`workers/<slot>.json` in Fleet's state directory; then repeat `add`. The slot
copies the stored token, or the host's own login, at its next start. The usage login is never copied: each
worker reads it where it is stored, so changing it reaches every slot at its
next start.

`slots` gives groups of slots their own agent and work phases in place of one
agent for all; see [Slot groups](#slot-groups).

## Protected roadmap capacity

Two existing CI slots can be reserved without another scheduler. The host's
`ci_protected_slots` configuration maps slot numbers to a class and runner group:

```json
{
  "0": {"kind": "control", "runner_group_id": 5},
  "1": {"kind": "roadmap", "runner_group_id": 4}
}
```

Use the actual IDs of the `TauCetiControl` and `TauCetiRoadmap` runner groups.
Both groups allow only the TauCetiRoadmap repository. Repository isolation
keeps TauCeti out without coupling runner policy to workflow pins or filenames.
Every job runs in a disposable VM; ordinary builds select the roadmap class or
Namespace, while small automation selects the control class. This setup uses the operator host's existing
direct runner credential, not the volunteer registration broker.

A broker-enrolled host may also reserve `queue-control` and `pr-status` slots
when its enrollment allows those classes. The host keeps its slot map; the broker
registers `queue-control` runners in group 6 and `pr-status` runners in group 7,
and `/v1/policy` reports that mapping in `groups`. The host refuses to start a
reserved slot whose class the enrollment lacks or whose `runner_group_id`
differs from the broker's group. `control` and `roadmap` slots still require
direct runner credentials.

The control guest has 2 CPUs and 4 GiB; the roadmap guest has 16 CPUs and 32 GiB.
Both slots stay warm independently of TauCeti's capacity discovery and cannot
be borrowed by its builds or recovery. The existing slot ceiling, launch pacing,
memory checks, and disposable guest lifecycle still apply. Use the lowest slot
numbers after any reserved staging slots so protected guests start first.
Set these reservations before routing workflows to their groups. Existing work
finishes normally; configure currently free slots or allow busy slots to finish
before relying on the reservation. Ordinary roadmap PR builds use shared
Namespace capacity; merge-group builds use the protected roadmap slot.

## Roles, resource priority, and activation

For routine production updates, the operator prefers live updates with normal
worker and CI admissions left enabled, followed by checking and repairing any
fallout. Do not drain or pause the fleet merely as a deployment precaution:
this confuses other agents monitoring the system. Use a drain only when
explicitly requested or when a concrete constraint prevents a safe live update,
and explain that constraint first. `update` performs a live controller handover.

```sh
tauceti-fleet enable big-server --ci staging
tauceti-fleet enable big-server --workers
tauceti-fleet update big-server
```

Enable is explicit and refuses missing required capabilities. A `--no-ci` host
never registers a runner. Drain prevents new rounds/CI guests and lets active
work finish. Update keeps admissions enabled, preserves configuration and
credentials on the host, and leaves CI guests and worker processes running.
It resolves TauCetiWorker `main` once and stages that exact commit in a separate
worker virtualenv before switching the launcher. Fleet releases do not pin Worker.
The installed commit is recorded in `worker-runtime.json` and returned in the
update result. Repeating an update with unchanged Fleet code still checks Worker
`main`; a lookup or installation failure leaves the selected runtimes unchanged.
A healthy status from the new controller confirms the handover;
failure restores the previous release and attempts to recover its controller.
An interrupted SSH connection is not retried automatically: inspect `status`
and the host's `current` release before repeating an update.

Before handover, the staged release checks the host configuration with the same
checks its controller applies on every loop, and refuses the update if they fail.
Releases record the Fleet commit they were packaged from (a clean checkout or a
`uv tool` install from git). `update` refuses to ship a release that does not
descend from the commit recorded on the host, or whose own commit is unknown, unless
`--allow-downgrade` is given. Hosts whose release predates these records are updated
without the check.

Already running worker managers and workers retain their existing Python runtime;
the staged worker version takes effect at a future manager start. The update
result reports that scope explicitly. Existing CI backing images are preserved;
the updater exports a missing native image from the verified base when PR slots
need it. Replacing the base image remains a separate `prepare` operation. `prepare` also selects current Worker
`main`, rather than restoring a revision recorded by an older Fleet release.
Existing releases and worker runtimes
are retained while processes may still reference them.

TauCeti's API docs build can reserve `ci_protected_slots` with `kind = "docs"` in the
`TauCetiDocs` runner group (group 9), on a broker-enrolled host whose enrollment allows
`docs`. The group must select only `TauCetiProject/TauCeti` and exactly TauCeti's
`api-docs.yml` and TauCetiTools' `api-docs.yml`, both at `refs/heads/main`. Its runners carry
the label `tauceti-fleet-docs`, which only docs slots offer, so docs builds land only on hosts
the operator grants the class to and never on contributor hosts. The guest is a VM of fixed
shape, 32 vCPUs and 24 GiB, with the host's `ci_disk_gib` of disk; the VM size is a hard memory
ceiling for the build, which peaks at about 5.6 GB. The guest does not reserve that RAM, but
free-page reporting returns only freed pages, not the guest's page cache, so a long docs build
comes to hold most of the guest's size on the host. With other CI on the host the shared CI
ceiling can still be reached first. The docs QEMU then has the highest kernel OOM score
(`OOMScoreAdjust=1000`), ahead of staging and control guests, and its next run resumes from the
last saved docs state. systemd-oomd ignores OOM scores and has no `prefer` setting, and a
pressure kill only chooses among the pressured slice's own descendants, so pressure in
TauCetiWorker's repair slice kills repair workers, never the docs guest. A small docs guest
reduces that pressure; it cannot rule it out while a large staging guest shares the host.
doc-gen4 runs its own executable, not `lean`, so the Lean pressure gate
does not admit its processes; the guest's CPU weight is the PR builds' 100, below staging and
infra. The slot stays warm and PR recovery cannot borrow it.

TauCeti's nightly verification can reserve `ci_protected_slots` with `kind = "nightly"` in the
`TauCetiNightly` runner group (group 10), on a broker-enrolled host whose enrollment allows
`nightly`. The group must select only `TauCetiProject/TauCeti` and exactly TauCeti's
`nightly-verify-schedule.yml` and TauCetiTools' `nightly-verify.yml`, both at `refs/heads/main`.
Its runners carry `tauceti-fleet-nightly`, which only nightly slots offer, so the clean
from-source build lands only on a host the operator chose for it. The guest is a VM of fixed
shape, 48 vCPUs and 64 GiB, with its own 320 GiB disk rather than the host's `ci_disk_gib`: the
build needed about 120 GiB of disk in November 2026 and grows by 1 to 2 GiB a day, and on shared
PR runners it ran out of 100 GiB guest disks, hit a 54 GiB memory cap with 96 CPUs exposed, and
was starved of CPU on a busy host. The qcow2 disk allocates on write, and the job runs once a
day, so between runs the slot holds only an idle warm guest. Like PR guests, the nightly QEMU
keeps `ManagedOOMPreference=avoid`, so systemd-oomd prefers other units under pressure. That
does not change the kernel's choice at the shared ceiling, where guest RAM is overcommitted: a
nightly guest near its 64 GiB and a PR guest near 55 GiB together fill a 112 GiB ceiling, and
at equal OOM scores the kernel kills the larger, the nightly (tauchonki, 17 Dec 2026). So the
nightly QEMU runs at `OOMScoreAdjust=100`, the lowest a user manager grants, and VM guests
that take PR jobs at 500, level with worker processes. The gap is 0.4 of the ceiling, so a PR
guest goes first unless it holds about 45 GiB less than the nightly; TauCeti's PR CI recovery
re-dispatches a head left without a build status. Scores are set when a guest launches; a live
update leaves running guests with the scores they started with. The nightly
runs at the PR builds' CPU weight within the CI slice, which outranks the worker slice. Fleet
has no on-demand protected slots: the guest stays warm, and PR recovery cannot borrow it.

A host can make its shared CI slots stand aside while its nightly slot runs its job:
`tauceti-fleet nightly-yield HOST --on` (`--off` to stop, no flag to show the setting). It sets
`ci_pr_yields_to_nightly` in `host.json`, is off by default, and applies live: no drain, no
admission change, no guest restart. While the nightly guest is busy, each shared slot that takes
PR jobs starts no new guest once its current one ends; when the nightly job ends, the slots start
guests again within a controller pass. Nothing running or registered is touched: a PR build
finishes, and a guest already online when the nightly starts may still take one job. Retiring idle
runners was rejected: a deregistration can race a job GitHub is assigning, and a replacement may
not fit the memory left. A recovery that recreates a runner identity a queued job already targets
never waits. Staging on those slots waits too. Advertising staging only during the nightly would
need the slot's guest swapped twice a day, with the same retirement risks, and a staging-only guest
left behind (for example after a rollback) would hold the slot until a staging job came. TauCeti's
`staging_order` sends staging only to tauchonki2, so on a host outside it nothing waits; do not
enable the option on a host that `staging_order` names. Anything uncertain behaves as without the
option: no nightly slot, an unreadable or foreign nightly state, no known job start, a nightly unit
systemd does not confirm active, or a nightly job older than 8 hours. Protected and reserved
staging slots never wait. `tauceti-fleet status` shows the setting and whether the nightly is
holding new guests back. Decision 421 enabled it on tauchonki, whose nightly guest plus one PR
guest left its 60 workers without memory for about 5 hours a day (December 2026).

PR-status reconciliation can reserve `ci_protected_slots` with `kind = "pr-status"`
in a separate `TauCetiPRStatus` runner group. These disposable guests have two CPUs
and 4 GiB RAM, stay warm independently of the build backlog, and cannot be borrowed
by PR recovery. The group must select only `TauCetiProject/TauCeti` and exactly
`pr-status.yml@refs/heads/main` and `pr-labels.yml@refs/heads/main`. They execute trusted
base and pinned policy code, never candidate checkouts. This gives the label/App
credentials their own runner boundary and preserves the existing queue-control
guests for pickers and staging finalizers.

An update deploys the version of Fleet running the command. To upgrade an older
drain-only installation without draining, run the new CLI once from upstream:

```sh
uvx --from 'git+https://github.com/TauCetiProject/TauCetiFleet.git@main' tauceti-fleet update local
```

`update local` uses this account's host identity even without an operator
inventory. The new controller runs under the Python that runs the update. Under
`uvx` that may be a uv-managed CPython, which cannot find NixOS's CA certificates
(uv prefers it even with `--python python3`); a host with a CI broker refuses such
an update before any change. On NixOS run `python3 -m tauceti_fleet update local`
from a clean checkout of main instead. The launcher then keeps
`/run/current-system/sw/bin/python3`; `uvx --python-preference only-system` would
pin a Nix store path that garbage collection can later remove. The new updater also supports SSH targets running the old controller:
it restarts only that controller's main process via its existing systemd restart
policy. Later updates use SIGHUP and preserve admission leases during re-exec.

The host uses separate user slices: CI CPU weight 1000, the complete worker
fleet weight 10 (except bubble containers; see `sandbox`). Disk-native PR jobs have a 96 GiB whole-job RAM cap (bounded by the CI slice ceiling) and no
reserved workspace RAM. The default VM shape for staging/mixed registrations is
32 vCPUs / 64 GiB, with 2 GiB additional host overhead per job. `--max-jobs` sets one shared concurrency limit across
PR and staging jobs; it defaults to one. `--ci pr`, `--ci staging`, or `--ci both`
explicitly declares which jobs the machine accepts. Guest vCPUs are shared by
the host kernel without per-guest CPU quotas or core pinning. Their total may
exceed the host's CPU count: a quiet host lets a guest use up to its configured
vCPUs, while concurrent guests share the available CPU. More vCPUs do not
guarantee faster builds; excessive build parallelism can increase memory and
scheduling overhead. By default, CI and workers share a parent memory ceiling
that preserves host OS headroom; bubble containers are outside it. An explicit
`--ci-memory-budget-gib N` additionally bounds the whole CI child slice at N GiB and permits
guest RAM overcommit. Accumulated guest memory use and simultaneous peaks can OOM guests; measure useful
completions and memory events when choosing concurrency. Workers use currently
available memory under the same parent ceiling. CI receives
priority over this fleet, not an entitlement over other users' allocations.

Choosing slot types: for PR build capacity, use native PR slots (`--ci pr`).
They are the recommended default for typical hosts. The host reclaims a native
job's clean file cache directly, while a VM guest's file cache stays charged to
QEMU until the guest releases it and reports the freed pages, and every ordinary
VM exposes the shared CI RAM ceiling (or `--ci-memory-gib` if higher; that flag
is a floor, not a cap). In practice the same hardware runs many more native
builds: chungus5 (96 threads, 125 GiB) runs 15 native PR slots, while verdandi,
the same model, stalled on memory with 7 VM slots on 18 Dec 2026. Native jobs
run in a private rootless namespace, which shares the host kernel. VM slots are
the paranoid option: staging-capable registrations (`--ci staging` or `--ci both`)
use them, and on a mixed host `reserve-staging` keeps the remaining ordinary
slots native. Choose VMs for PR work only when a host's owner specifically
requires VM isolation, and then size them by measured guest memory.

`--ci-pr-memory-gib N` (`ci_pr_memory_gib` in `host.json`) caps the RAM of the VM
guest of every ordinary slot that takes PR jobs, including a slot that also
advertises staging, at N GiB, with its vCPUs cut in about the same proportion
(rounded down, at least one) so each Lean process keeps roughly the uncapped shape's
share of guest memory. A PR guest's QEMU keeps the
RAM its build touches until the job ends, so on a host that also runs workers an
uncapped guest can hold the workers' admission reserve for the whole job (tauchonki,
26 Dec 2026: a 112 GiB guest touched 42 to 64 GB and kept 60 workers at zero). The
cap is fixed: it does not follow free memory. N is a whole number of GiB, at least 16
and at most the uncapped shape. `enable` refuses another value, checking it against the saved
configuration before writing any slice and again under the host lock, but a saved
cap never blocks: a guest whose cap is invalid boots at the
uncapped shape, and `doctor` warns. Doctor's aggregate CI memory
checks keep using the uncapped shape, so a cap never makes enabling stricter. `0` removes the cap; unset, guests keep the
uncapped shape. Protected (nightly, docs, control, infra), reserved staging and native
guests are never capped. The change needs no drain: each guest is sized when it boots,
so the cap reaches every PR slot as its current one-job guest retires. Each start attempt reads
the saved cap from `host.json` before it takes its slot's lock, so an attempt that
begins after `enable` returns gets the cap; one already under way may still launch
at the old size. One `enable` runs at a time on a host, so no other `enable` can
change the CI budget between a cap's check and the slice write. On an enabled
host, an `enable` that changes only the cap writes it alone and restarts no service
(if another call changes the host meanwhile, it takes the ordinary path);
`enable` without the option leaves a saved cap as it is. The CLI refuses the option for
a host whose revision predates it, and fails unless `enable` reports, as a whole number, the cap it set. For example,
`tauceti-fleet enable local --ci both --ci-pr-memory-gib 32` gives a 96-CPU, 125 GiB
host 27 vCPU, 32 GiB PR guests. The measured worst TauCeti file needs 8.8 GiB, and the
guest's compiler check starts a compiler only with room for one such file, so a
smaller guest runs fewer compilers at once; it is slower, and a build needing more
than the cap holds can still fail. Choose N from measured builds.

Example CI configurations for dedicated volunteer hosts:

```sh
# Typical prepared PR build host (recommended): up to 12 native PR slots. Tune the
# ceiling by completed builds per hour, job latency and memory pressure.
tauceti-fleet enable local --ci pr --max-jobs 12
# VM examples, for hosts that must also take staging:
# 64 cores / 500 GB RAM: up to 12 VM jobs.
tauceti-fleet enable local --ci both --max-jobs 12 --ci-vcpus 16 --ci-memory-gib 32
# 88 cores / 1 TB RAM: up to 24 VM jobs.
tauceti-fleet enable local --ci both --max-jobs 24 --ci-vcpus 16 --ci-memory-gib 32
# 32 cores / 128 GB RAM: up to 3 VM jobs.
tauceti-fleet enable local --ci both --max-jobs 3 --ci-vcpus 16 --ci-memory-gib 32
# Explicit memory-overcommit trial: up to 12 VMs at 80 GiB of virtual RAM each share an 80 GiB physical CI ceiling.
tauceti-fleet enable local --ci both --max-jobs 12 --ci-vcpus 16 --ci-memory-gib 32 --ci-memory-budget-gib 80
```

Before enabling memory overcommit on an existing installation, update and load
the new controller first, then verify its revision, and only then raise the slot
count with the explicit budget. Older controllers do not understand that budget.
For rollback, restore the prior slot count and budget configuration before
restoring an older controller. Keep busy guest services and worker admissions
enabled during a live controller handover. In explicit-budget mode, a confirmed
QEMU OOM is recorded without triggering the host-wide CI cooldown; other host
faults retain that cooldown. New guests enable virtio free-page reporting.

These are starting points for otherwise available machines, not measured
optima. Keep the existing OS headroom and check actual RAM and disk availability
with `doctor`. The default virtual disk limit is 200 GiB per slot. A PR build
without the host's shared tree restores every TauCeti and Mathlib artifact into its
guest, and in November 2026 that outgrew 100 GiB guests (the earlier default), whose
builds then fail with "No space left on device". Doctor warns when PR guests get less
than 200 GiB. Hosts enrolled with the old default can raise it live, keeping their
current `--ci` class: `tauceti-fleet enable local --ci pr --ci-disk-gib 200`. Running
guests keep their disks; each slot's next guest gets the new size. QCOW2 overlays
allocate on write, so doctor requires up to 4 GiB of startup space per slot on
the guest overlay filesystem, rather than the sum of virtual disk limits. Each launch
also checks that headroom before registering a runner. Monitor actual overlay
growth: the startup check does not guarantee that every guest can fill its disk.
Guests report disk I/O errors instead of silently pausing on a full host disk.
Increase or reduce
concurrency based on completed jobs per hour and job latency under load, rather
than treating virtual CPU counts as physical CPU reservations.

After upgrading an already running installation, restart its controller with
`systemctl --user restart tauceti-fleet.service` before raising capacity above
16 slots. This loads the new slot validation; upgrading the CLI alone leaves
the old Python controller running. Existing CI guests run in separate transient
services and survive the controller restart. No drain or guest restart is needed.

Reserve staging capacity on a mixed host with
`tauceti-fleet reserve-staging HOST --slots 1`. The first slot's future guests
advertise staging labels only; other slots retain the host's configured classes.
The shared job ceiling and worker admissions stay enabled. Existing guests finish
with their original classes, and the command reports slots awaiting replacement.
Use `--slots 0` to remove the reservation as guests are replaced.

To stop a mixed host with a staging reservation taking PR jobs, run
`tauceti-fleet enable HOST --ci staging` live. A staging-only host with a reservation
runs staging in its reserved slots only: they and any `ci_protected_slots` keep their
guests, while each other slot retires its idle runner and lets a busy one finish its
job, then stays empty. Nothing is cancelled.

The reverse is live too: `tauceti-fleet enable HOST --ci both --max-jobs N` adds PR
without a drain to a staging-only host that has a staging reservation, or whose
current slots are all `ci_protected_slots` (such as a host running only a nightly
slot), provided the guest shape is unchanged and N is no lower than the current slot
count. The reserved and protected slots keep their guests, labels and CPU weight, so
staging keeps its priority over PR builds. The other slots start PR guests (disk-native
PR-only runners on a host with a staging reservation, which can lease the shared build
tree when `ci-tree HOST --on` is set; PR-and-staging VMs otherwise); a staging guest
still in one of them finishes its job first. The broker enrollment must already allow
PR; otherwise the command fails before changing anything. On a host with infra slots,
keep the slot count (omit `--max-jobs`) so the infra slots stay on top.
`tauceti-fleet enable HOST --ci staging` undoes this live on a host with a staging
reservation, even while low available memory would block enabling more CI (only
while CI is enabled and the host is not draining; every other readiness check still
applies); a host
widened only through its protected slots has no reservation, so undoing it needs a drain.

Reserved staging slots used to keep a persistent `warm.qcow2` disk for reusing a
batch's build tree between attempts. TauCetiTools no longer uses it, so guests get no
such disk, and a slot deletes its leftover `warm.qcow2` when it next starts a guest
(before its free-space check). A leftover that cannot be opened (for example one a
QEMU still holds) is left for the next start.

Reserved staging guests otherwise see the aggregate CI RAM ceiling, so on a busy
host they and the other CI guests together overcommit its RAM. `--memory-gib N`
gives future reserved staging guests exactly N GiB of virtual RAM instead
(`--memory-gib 0` restores the shared ceiling), for example
`tauceti-fleet reserve-staging HOST --slots 1 --memory-gib 64`. Running guests
keep their size and are reported as awaiting replacement. Unused guest RAM is
shared anyway, so a smaller N only caps the staging build; leave it at the
shared ceiling unless a specific constraint calls for less.

Increase `--max-jobs` live when the guest shape and accepted job classes are
unchanged: existing builds keep running and the controller starts the added
slots independently. Enabling does not restart the controller. Other changes to guest
shape or job classes (apart from dropping or adding PR on a reserved host, above), and
reductions in the slot count, still require retiring the current guests first. Each host chooses its runner count with local
`--max-jobs`; there is no separate broker or dispatcher ceiling for a machine.
Enrollment authorizes job classes, and a host can select a subset of them.
The slot format supports up to 4096 jobs per host. Each guest has its own
registration intent, state, event
socket, and startup retry. Drain, prepare, and enrollment inspect all
slots, including a guest left outside the current configured limit. A fault's
cooldown remains shared by the machine. Enabling fresh CI registers and starts the first guest;
the controller starts the remaining slots after the role is enabled. Build starts
hold the shared gate for ten seconds after launch. Small isolated control,
queue-control, and PR-status VMs hold it for two seconds when memory can be
measured, and ten otherwise. Until each control VM is observed online or starts
a job, admission reserves its configured RAM minus memory already charged to its
cgroup. The pacing file records measured memory and the boot reservation;
interrupted starts retain ten-second crash recovery. Deferred starts do
not block the controller. The shared gate survives controller restarts and also
covers enable, retries, and recovered placements; existing guests are adopted
immediately without consuming another startup turn.
A draining worker pool must finish before its memory reservation can shrink.
Destination selection belongs to the
existing `pick-runner.yml` dispatcher and its shared selector/recovery scripts;
Fleet advertises and enforces each machine's capacity.

While CI builds are active, the worker reserve and the worker soft memory budget
leave the compiler gate's headroom plus a 1 GiB cushion. Below that reserve the
worker allowance shrinks in proportion to the shortfall (see the memory section
below) rather than closing, so workers still admitted may start rounds while it
lasts; a lasting shortfall takes the allowance to 0. Existing rounds keep
running and the hard worker memory limit remains unchanged; when CI finishes,
workers return to the ordinary host headroom policy.

Workers start one at a time, at most one per minute, up to eight by default.
Memory pressure stops new admissions; an active CI build limits fresh worker
rounds. Already-admitted paid sessions finish. A stale/missing controller policy
blocks new rounds and paid launches instead of accidentally admitting a full
fleet. Runtime decisions and reasons appear in status output. Host settings are
in `~/.config/tauceti-fleet/host.json`; role/resource changes should be made while
drained. Fleet worker state is separate from the account's existing manager.

A reduced allowance (a memory shortfall or pause, a lowered ceiling) admits the same number
of workers, but chooses them by work already invested. Live workers it admitted last pass
keep their places, so the admitted set only grows as fast as the allowance does; a
restarted controller keeps the cohort of a decision that has not expired. Places the
allowance adds go first to rounds that prepared a checkout and builds and hold their first
paid launch for capacity (oldest hold first), then to other rounds under way, then to the
rest in configured order. Workers only trade places with workers of the same definition
and slot group, so each group, the maintenance and both-forge slots and the Forgejo-routed
slots keep the share the configured order gives them. A held launch gives up after ten
minutes and its round's preparation is lost; in configured order, idle low-numbered
workers took the allowance and started new rounds instead (tauchonki, 14 Dec 2026).

## Worker controls and memory observations

`status` also reads the worker installation's prepared activity summary: finished
rounds by type, authored/landed PRs over 3h/24h/7d and recorded totals, and current
open PRs. Preparation happens in `tauceti`, not during status. The summary shows
its age, the activity start time and current PR state/landing evidence. Full worker
history and PR inventories are not transferred by status.

Activity starts with native round tracking. To import PR creation receipts from
that point onward:

```sh
tauceti activity refresh --config ~/.config/tauceti-fleet/workers.toml --backfill
```

The worker manager maintains the cache in background. `tauceti activity
install-timer` is optional for installations without a running manager. Shared
server reporting reads stored facts only; missing/stale data never triggers
GitHub fallback or reconciliation. `status` includes cached cost estimates,
landed authored LOC, review/assist counts, budget balances and local CI history.
It never scans ledgers, opens reporting databases or invokes the budget command.
The shared presentation/aggregation module is vendored from the pinned worker.
Missing finish records show counts by round start time over 1h and 24h, the
retained total, and the latest affected worker and round for checking logs. Exit
times and causes are unknown; legacy summaries mark recent timing unavailable.
PR freshness stays silent within the normal hourly reconciliation cycle. It
warns only when an unresolved PR's evidence, or its wait for a first observation,
exceeds two hours. Closed and verified landed PRs do not produce age warnings.
Activity tables use 1h, 3h, 24h, 7d and All time columns; cost/output uses 24h,
7 days and All time. The cost total follows its additive components; settled and
recovered estimate subsets remain available in JSON.

`tauceti-fleet workers HOST --max N` sets the worker admission ceiling while CI
stays active. Zero pauses new work; admitted paid sessions finish. Existing live
worker definitions are retained when lowering the ceiling, and their workers keep
running and waiting for admission, since the ceiling is a pause that is raised
again. A shrunk [slot group](#slot-groups) does stop the workers it gives up.

`tauceti-fleet status HOST` reports the configured ceiling, current admissions,
worker states and resource measurements. "Starting new work" shows how many workers
may start new rounds and why; existing paid sessions finish even if that allowance
falls. Budget checks still apply before paid work starts.
All configured workers may start work immediately when memory is safe. CPU idle
and memory-reclaim stalls do not reduce admissions: mostly network-bound API
sessions can keep running while CI builds. CI has CPUWeight 1000 and workers 10. This prioritizes CPU contention; I/O and
memory-bandwidth isolation are not provided. CI throughput must be measured
under representative load; scheduling weights alone do not guarantee a runtime.

A worker that TauCetiWorker stops for its identity on a forge is listed by
`status` as `halted (<forge> <reason>)` with the worker's description and what
to put right first. On GitHub the reasons are a login other than
`github_account` (`identity-mismatch`), a rejected token (`invalid-credentials`)
and a suspended or locked account (`account-halt`); on a Forgejo source they are
a user other than `TAUCETI_FORGEJO_USER_ID`, a rejected token, and a refused
account or a token without `read:user`. A worker release from before Forgejo
identity checks writes the reason without its forge, which `status` reads as
GitHub's. `status --json` carries `halt_reason`, `halt_forge` and
`failure_reason` on that worker's entry under `status.workers`. The worker
manager does not start a halted worker again by itself. Once the account is in
order:

```sh
tauceti-fleet clear-halt big-server                    # every halted worker on the host
tauceti-fleet clear-halt big-server fleet-1a2b3c4d-2   # one worker
```

For each worker this runs `tauceti workers clear-halt ID` (`tauceti work
--worker-id ID --clear-halt` with a worker release that lacks it) and `tauceti
workers restart ID` on the host, with the worker runtime the running manager was
started from and, where its process shows it, that manager's environment in place
of Fleet's own; it requires that manager to be running. The fallback adds the
worker definition's `env`, so a data root set in `worker_env`, or only in the
manager's environment, names the same `halt.json` the worker reads. When the
manager's environment cannot be read, `clear-halt` refuses unless every worker
it clears uses the worker's own clear and its runner reported the `halt.json` it
stopped on, which that clear removes whatever its environment. A restarted worker gets its
GitHub token from the manager, which reads `github_token_file` when it starts, so
after that file is replaced `clear-halt` refuses for a GitHub halt until
`systemctl --user restart tauceti-fleet-workers.service` has run on the host. That
restart leaves scoped workers running (see below); a worker whose status shows
degraded isolation runs inside the manager's service and its round ends with it.
A Forgejo source reads its token file (`TAUCETI_FORGEJO_TOKEN_FILE`, by default
the `~/.config/tauceti-forgejo/worker-token` that `--forgejo-workers` requires)
at every identity check, so a Forgejo halt needs only `clear-halt` once that
file holds the new token.
A worker whose account is still wrong halts again. Worker releases without identity halts never
report the state, and `clear-halt` then finds nothing to clear.

Each worker runs in an independent systemd scope inside the same worker slice;
memory remains pooled. A manager-service restart preserves scoped workers. Scope
setup failures report degraded isolation and continue the same process. Whole-host
worker shutdown stops the worker slice, including detached children and workers
that outlived the manager. Live updates leave that slice running.
Status reports recent userspace OOM kills separately from kernel OOM counters.
CI VM units use `ManagedOOMPreference=avoid` and keep guest RAM
resident with `MemorySwapMax=0`. CI CPU priority remains in effect.
The common parent slice bounds actual combined RAM use. Root-owned ancestor monitors can ignore user preferences: verify
CI reclaim activity and throughput during rollout rather than treating the
preference as an unconditional exemption from OOM kills. With administrator access,
[`docs/oom-pressure-policy.nix`](docs/oom-pressure-policy.nix) is an optional NixOS
policy that moves the root-owned `user.slice` pressure monitor to each delegated
`user@.service` at the current 80% threshold. It is not an admission prerequisite.

Lean starts wait when recent CPU use exceeds 90%, or available RAM falls below
slightly more than twice the fixed worst-file RSS measured on 2026-11-03.
The memory-use threshold has a 60% floor for small machines. Retries sleep for
independent random 1–5 second intervals. Local CPU checks reuse counters shared
between invocations, and sample briefly only when that history is missing or stale. Both host workers and newly started CI
guests receive `LAKE_OVERRIDE_LEAN=true` and the standalone wrapper. Workers use
a scoped PATH alias and toolchain overlay. A CI-only Bash hook wraps the prepared
watchdog entry point, so capacity waits do not spend the compiler's execution
deadline. It leaves the
official Lean installation untouched, preserving toolchain snapshot cache hits.
Metadata probes stay fast and ordinary waits stay silent for `lake build --iofail`.
Waits are bounded, because a held compiler has not yet reached the watchdog's timeout.
Once a guest's host pressure signal, or its admission broker, has been unavailable for
5 minutes, its compilers start on local checks instead. After 50 minutes, any compiler starts
on those checks, whatever the shared margins, CPU use or admission queue say. The local
checks still need one measured worst file of free RAM in the guest, and on the host while its
signal is fresh, and allow one such start per guest every 30 seconds. A compiler held for
5 minutes writes a line to Lake's own stderr every 5 minutes, plus a `::warning::` when it
starts on the local checks, so a stalled build shows in its log. These lines bypass the
compiler's captured output, so `--iofail` results do not change; they are written only to a
pipe or terminal, and dropped when the pipe is full.
Already-running guests finish with their existing setup before replacement.

CI guests use the host's CPU and memory pressure rather than their own utilization
percentages. A separate user service samples the host ten times per second, inside
the same ancestor memory limits as CI, and broadcasts a small JSON frame over
dedicated virtio serial ports. Guests send only a bounded numeric request ID for
the next compiler start. The host grants starts fairly across waiting guests,
limiting bursts using current free RAM and a quarter-second startup allowance.
This is transient admission accounting, not a physical resource reservation.
It accepts no guest commands and makes no network or GitHub API requests.
A root guest service caches the frame under `/usr/local`,
readable through the existing offline sandbox's read-only `/usr` mount. Missing,
invalid, or ten-second-old observations make new compilers wait; existing
compilers continue. Guest file caches are released at most once per 30 seconds
when the host needs RAM, allowing free-page reporting to return it to the host.
Every guest also requires enough guest-local absolute RAM for one measured
worst-case file; a guest's old 60% utilization threshold no longer applies.

Staging compiler starts bypass CPU-utilization sleeps and need one measured
worst-file RAM margin before starting instead of two for ordinary CI. On a
112 GiB shared ceiling this allows roughly 91% use (about 10 GiB free before
admission), compared with 83% (about 19 GiB) for ordinary CI, so a staging build
slows at the ceiling instead of having its VM OOM-killed there. Already-running
compilers can still grow together past it. The reserved staging guest can boot with
14 GiB of free RAM instead of 20 GiB, retaining room for guest preparation.

A PR guest keeps the RAM its build touches until its job ends, so on a host that
also runs workers a shared slot's VM guest that takes PR jobs boots with at most the
RAM that would, if it and the host's other live VM guests touched all of theirs (plus
2 GiB for its QEMU), still leave the workers' admission reserve (`worker_headroom`
with CI busy) and one worker's 2 GiB footprint above it, so a host at zero workers can
still admit one, and CI's two-file compiler margin under the CI slice's memory
ceilings. Its vCPUs are cut in the same proportion, and the fit is checked again with
fresh measurements just before QEMU starts, shrinking the guest if memory went
meanwhile. When less than `ci_pr_min_memory_gib` (default 32, at least 16; 0 turns
this off) would fit, the start waits up to `ci_pr_memory_defer_seconds` (default 300)
for memory to return, then boots at that minimum if CI's hard ceilings have room for
it now, leaving the other guests' growth out. Where CI's ceilings could not hold that
minimum even with nothing else running, it is capped at what they could hold (at least
16 GiB), and the `ci_pr_guest_fitted` event records the cap. A ceiling that cannot be
read caps the guest at the minimum without blocking its start. The wait is
kept in the slot's state, so a failed launch or a controller restart does not start it
again; one not retried for 15 minutes does. The size is fixed at boot, so an idle
guest keeps it until its job ends. Protected and reserved staging slots keep their
shape. Both are `host.json` keys; the `ci_pr_guest_fitted` event records each smaller
guest. The fit's systemd queries share a 30-second budget per controller pass and stop
two minutes into it. Within a pass every slot reuses the shared start check's systemd
lookups, failures and timeouts included, so slots deferring at the fit never repeat
them and delay the pass's worker admission decision, and no slot is skipped. A launch
the ceilings can no longer hold after registration is withheld as an ordinary deferral.
Staging guests receive CPUWeight=10000 versus
1000 for infra guests and 100 for PR guests; this is scheduling precedence, not a physical CPU reservation.

On hosts which run workers, the controller sets `ci_starved_memory_relief` in its
status, and the pressure publisher gives an ordinary CI guest (nightly, PR, infra)
staging's one-file margin once that guest's compilers have waited for starts for two
minutes without a gap of a minute. Waiting compilers count from broker requests and from
the guest's statistics, since compilers held back by the two-file margin never reach the
broker. Worker compilers keep the two-file margin, so freed RAM goes to the starved CI
build first instead of racing worker rounds for it (on tauchonki on 2 Dec 2026, about 35
nightly compilers waited against 12 running while worker admission flapped between 0 and
60 and about 20 rounds stayed in flight). Running rounds keep going: their compilers
wait, and launched API sessions continue whatever worker admission says. New rounds wait
while available RAM is below the worker reserve, as they would anyway. While any worker
compiler has waited three minutes, ordinary CI returns to the two-file margin until it
starts, so CI and workers compete on equal terms again; unknown worker waits (no
statistics collector) hold relief off too. Like staging, relieved CI accepts that
compilers already running can grow together past the shared ceiling. Relief keeps
ordinary CI's CPU check and priority. While any staging guest is waiting for a start,
ordinary CI keeps the two-file margin, so the band between the margins stays staging's.
Relief ends when the controller status is more than 30 seconds old; new starts then use
the two-file margin at once, and running compilers finish. Guests take the one-file
margin from the host frame's `memory_margin`, so guests booted before Fleet 3a23ab9
ignore it. `status` shows a `CI memory relief` line while it applies or while worker
waits hold it off.

The host serves staging compiler requests first and accounts for all grants in
one shared ramp allowance: starts granted in the last quarter second count against
free RAM above the guest's margin at 2 GiB each, the peak RSS of a typical file
(above 99.5% of the files measured on 3 Nov 2026), provided that one measured worst
file among them would still leave the one-file margin free. With less than one worst
file free above the guest's margin, or too little above the one-file margin for a
worst file and a typical one, each start counts as a worst file, as before, so starts
are no faster when RAM is short. Two worst files among a window's starts still fit
in the RAM free when it opened. Ordinary CI leaves each window's last start to staging
and relieved guests, as before. A guest releases at most one worst file and otherwise
typical files' worth of compilers per host permit, by its own free RAM, so a smaller
guest is not handed a batch it cannot hold (guests booted before this change release
the host's whole batch). Margins stay as described above, so a genuinely large file
still finds room. With about 30 GiB available this allows five or six starts per
quarter second instead of two or three; on tauchonki on 2 Dec 2026 the
nightly's small files waited 1 to 3 s each for a start with 28 to 30 GiB free.
`lean-host-pressure.json` reports the window as `start_pacing`. Reserved staging guests need no API classification;
shared guests are classified once per job from trusted GitHub event/title data
and a matching active runner assignment,
with a two-minute retry backoff on read failures. Guest notices cannot assert
staging priority. The active CPU/RAM policy is included in prepared status data.
Existing guests receive unrestricted host-memory admission capacity over the
serial link without restarting the guest or build. Actual RAM is retained in
`measured_memory_available`; historical gates use the compatibility fields.
An existing guest retains its installed absolute guest-local exhaustion check
until it finishes. New staging wrappers also bypass that local check. Protected
control/roadmap jobs retain their memory admission policy. Host reports always
show actual measurements. Live priority updates preserve running guests.

`status` also shows compiler throttling statistics in Workers/CI columns: observed
invocations, current waiters and executing compilers, the fraction that waited,
waiting share of elapsed time, approximate p50/p95 waits, maximum and oldest
active waits, and wait causes (CPU, RAM, missing signal, or admission queue).
Immediately below the current counts, `Last admission seen` reports how long ago
the host observed a confirmed admission counter increase, separately for workers
and CI. The timestamp survives observer restarts. Existing history seeds a baseline;
if no new admission has been observed, the cell says `none in …` for the observation
window. Replayed snapshots, archival, and permits do not count as new admissions.
`CPU active (cores)` shows the cached CPU-time rate for the complete worker and
CI slices, including native compilation and artifact preparation. A zero Lean
running count with high CPU usage therefore identifies activity outside the
instrumented compiler stream. First samples, stale samples, and counter resets
show unknown instead of inventing a rate.
Waiting share is summed capacity-wait seconds divided by summed wait plus
execution seconds, including live invocations. It is neither host CPU utilization
nor a percentage of the report's wall-clock interval. The CPU sampling delay
(taken only without recent shared CPU history) is counted separately. Quantiles cover admitted invocations that waited;
active and abandoned waits still contribute elapsed waiting time. The timing
start and CI guest coverage are explicit; pre-instrumentation worker processes
have separate observed counts and lower bounds for their current waits.

Optional Unix-socket observation survives the compiler's existing `exec`, so no
parent process is added. Closing that descriptor measures lifetime, including
the existing watchdog and descendants that inherit it. A failed collector does
not change compiler behavior. Guests send bounded cumulative histograms over the
existing serial link; retired guests are folded into one archive. The host saves
aggregate counters across publisher restarts, marking interrupted observations as
timing gaps while compiler processes continue, and prepares a small report once per second. `status` and JSON
snapshots read only that prepared file, with no process scan or API requests.
The sandbox requests starts through a Unix socket under the same read-only
`/usr` mount; its network namespace stays isolated. CPU samples exclude the
low-priority worker slice, which yields to CI. `status` reports signal freshness,
connected guests, and waiting guests using cached data only. Host and guest wall
clocks must agree within two seconds; guest monotonic time additionally expires
the local cache.

Fresh guests expose effective host CPUs (up to QEMU's 255-CPU limit) and the aggregate CI RAM
ceiling, rounded up to GiB. `ci_vcpus` and `ci_memory_gib` are minimum virtual
sizes. No CPU pinning or memory preallocation is added. The physical parent and
CI slice limits remain the shared emergency bounds. Existing guests retain
their sizes and admission setup until they complete and are replaced.

Workers and CI can use whatever RAM is currently free. The parent
`tauceti.slice` limits combined resident memory to host RAM minus the OS
reserve and 1 GiB swap allowance. It holds `tauceti-fleet.slice` and, where
TauCetiWorker's queue repair workers run, their `tauceti-repair.slice`, so the
repairs share the ceiling with the VMs and yield to them: VM memory is never
swapped, the repair builds' compiler wrapper measures the same ceiling, and every
five seconds the controller sets the repair slice's `memory.high` to its pinned
memory plus the free memory under the ceiling, less 21 GiB (the new-guest start
requirement plus 1 GiB). The repair units run at `OOMScoreAdjust=1000`, so an OOM
kill under the ceiling takes a repair process rather than a VM (with the
host's swap counted in OOM scores, as on tauchonki2). `enable` and a live
`update` both write the ceiling. Worker hard limits no longer reserve CI's full
configured RAM in advance. CI defaults to the same shared ceiling; an explicit
`ci_memory_budget_gib` still applies to its child slice. CPU priorities are
unchanged. Concurrent compilers can still grow after passing
the gate, so the aggregate emergency bound remains necessary. Worker processes
have `OOMScoreAdjust=500`, biasing kernel OOM victim selection toward workers
over staging and control guests (PR guests run at the same 500, the nightly at 100);
this does not guarantee protection for large CI guests.

Worker RAM includes cached file data. Estimated working memory subtracts cold
clean inactive file cache, retaining dirty/writeback data. Reclaim wait percentages
are informational. The controller refreshes worker MemoryHigh from current host headroom every five seconds,
without double-counting reclaimable artifact cache or dropping below pinned memory
plus a 1 GiB cushion (subject to the hard ceiling). Raising it allows workers to
recover when CI releases RAM. MemoryMax is independent of startup availability and
preserves at least 10% of host RAM (minimum 4 GiB) for the OS through the shared
parent ceiling. A 1 GiB swap cap is included within the worker
reservation, deducted from its resident RAM limit; swapped bytes also count in
the estimated working set. This bounds zram use outside resident accounting.

Host available memory below the worker reserve (the OS reserve, or the compiler gate's
two-file headroom plus 1 GiB while CI is busy: 12.5 and 20.0 GiB on a 125 GiB host) reduces
the worker allowance in proportion to the shortfall instead of pausing every worker. Each
worker counts at its footprint: the workers slice's pinned memory per round under way, at
least 2 GiB (also the figure while fewer than four rounds run) and at most 6 GiB. The
allowance drops by the number of footprints the shortfall needs, rounded up, at once when a
shortfall begins or deepens, and again every 30 seconds while it lasts, so a lasting
shortfall still reaches 0; a shortfall broken by a pass at or above the reserve does not
count as lasting. At or above the reserve it grows, 30 seconds after its last
change, by the number of whole footprints of headroom above the reserve, at most a sixth of
the configured maximum at a time, and never past that maximum; within one footprint of the
reserve it holds. Until headroom has stayed at or above the reserve for 30 seconds, a new dip
cuts only for the part deeper than the one already cut. So memory moving across the reserve moves the allowance
by a few workers instead of between 0 and the maximum: hosts held the full count 5 to 21% of
the time while above the reserve 38 to 82% of it under the earlier pause, which also needed
max(2 GiB, 5% of host RAM) above the reserve to resume (20 Dec 2026). Worker working memory at
90% of its hard RAM limit still pauses every worker, until it falls below 85%; the allowance
then grows back the same way, and a restarted controller keeps that pause until the 85% level.
A host memory reading that fails pauses every worker. Existing paid sessions
finish. After other pauses the allowance is restored immediately, to the memory limit if one
is in force. External admission leases
and manual pauses retain their existing semantics. JSON status includes the decision under
`worker_admission` (state `reduced` while memory limits the allowance), and its reason gives
the available memory, the reserve, the footprint and the allowance, for example `host memory
headroom below reserve: 17.6 GiB available against a 20.0 GiB reserve at 2.0 GiB per worker;
58 of 60 workers allowed`. The decision also records the memory limit (`memory_limited`,
`memory_target`, the time of its last change and the shortfall it was cut for), which a lease,
schedule, disk or drain pause keeps while it lasts and a restarted controller resumes. While a
stale CI runner list holds admission below the memory allowance during a shortfall, cuts are
from the held count.

Memory pressure acts on the same allowance, with the available-memory reserve above as its
floor. Each pass the controller reads two "full" PSI lines (the share of time every non-idle task
in scope stalled on memory): Fleet's own slice's (`memory.pressure` of `tauceti-fleet.slice`
under the user manager, which holds the CI and the workers; found from systemd's
`ControlGroup`, else from the user manager the controller runs under) and the host's
(`/proc/pressure/memory`, other users' processes included). The slice's reading acts, so
another user's stall does not cut the workers: on chungus5 on 23 Dec 2026 another user's
parallel Lake build kept the host at 10 to 12% while the workers slice was at 0.02%, and the
host reading had cut 35 workers to 4. The host's reading acts instead when it is high (10% or
more, below) and would act more strongly than the slice's (a confirmed cut before a hold, then
the higher 60-second average), and either available memory is under one and a half times the
reserve or the slice's own pressure is outside its low band (3% or more, below): our own CI can
stall the host more than the slice's "full" line shows, and a host near its reserve is short for
everyone. Once the host's reading acts, available memory must clear one and three quarters of
the reserve before the slice's reading takes over again, so memory at the edge does not
alternate cuts with growth; a restarted controller keeps which reading acted last. Without a reading of the slice the host's reading acts alone. The rules
below apply to whichever reading acts. When its 60-second average is at or above 10% and
the 10-second average is too, the allowance is cut at once by avg60 / 40 of itself, rounded up
(a quarter at 10%, at most half from 20%), and again every 30 seconds while both stay there;
no pressure cut comes within 30 seconds of the last one, and a restarted controller resumes
that pacing. A pressure cut delays growth, not the shortfall's own cuts. While a stale CI runner
list holds admission, the cut is taken from the held count. When avg60 is still at or above 10%
but avg10 has dropped below it, the earlier cuts are working, and the hold below applies. Between 3 and 10% the allowance holds: available memory can still cut it but not grow
it, except that an allowance below a sixth of the maximum may grow back to that sixth, so a
host whose CI alone keeps pressure in that band does not sit at 0 workers. A host can instead
let the allowance creep up in the band with `worker_psi_hold_growth` in `host.json` (workers per
30 seconds, default 0 to hold). It creeps only while both averages are below 10%, and only by
whole footprints of headroom above the reserve. tauchonki ran all 60 workers at avg60 0.4 to 9%
for hours on 20 Dec 2026 with no OOM, but under a strict hold it sat at 10 of 60 while avg60
was 5 to 7%. With both averages
below 3% available memory alone decides, as above. A full allowance is left alone below 10%.
Without either reading (no PSI support, unreadable or malformed files) the rule above applies
unchanged. The reason names the reading that acted first and the other after it, for example
`fleet memory pressure high: 40.0 GiB available against a 20.0 GiB reserve at 2.0 GiB per
worker, fleet memory pressure 20.0% (PSI full avg60, host 4.0%); 30 of 60 workers allowed`, or
`host memory pressure high: ... host memory pressure 20.0% (PSI full avg60, fleet 5.0%); ...`
(`fleet slice unreadable` when it had no reading). The decision records the acting reading as
`memory_psi`, where it came from as `memory_psi_source` (`fleet` or `host`), and both readings
as `fleet_memory_psi` and `host_memory_psi`. The
levels come from 20 Dec 2026: avg60 sat at 3 to 9% on tauchonki and chungus4 in normal
running and at 15 to 34% on chungus5 with all 35 workers admitted on more than 20 GiB
available; at 22 to 27% on chungus4 the shortfall cut alone took 2 minutes to go from 28 to
19 of 50 workers. Admission gates new sessions, not running ones, so pressure falls as those
finish; the 10-second confirmation stops repeated cuts once it does.

However a memory-limited allowance grows (headroom recovering, the one-step catch-up under
pressure, the hold-band creep), it grows by at most 4 workers in any 3 minutes, so a reopening
admits a few new rounds at a time instead of a cohort. Cuts are not paced by it. The reason
says `host memory headroom recovering, pacing new rounds` while the ramp holds growth back, the
decision records the recent growth as `ramp_grown`, and a restarted controller keeps it.
While a stale CI runner list holds admission, the allowance does not grow past the held count,
so the list's return does not release growth that accrued behind it.
`worker_ramp_workers` (a whole number, 0 for the earlier pace of a sixth of the maximum every 30
seconds) and `worker_ramp_seconds` (more than 0, at most 86400) in `host.json` override it. On 21 Dec 2026 chungus5 went from
6 to 35 allowed in 3.5 minutes and its workers' memory rose by 24 GiB over the next 20 minutes
before pressure cut it to 0, and tauchonki started 62 rounds in 11 minutes; those cohorts swapped
and prepared their caches together, and their roadmap rounds took 80 to 100 minutes against
about 50. At 4 every 3 minutes chungus5 takes about 18 minutes to go from 6 to 34 and tauchonki
about 36 from 10 to 60. Pauses that are not about memory (disable, drain, lease, schedule, disk)
still restore the allowance at once when they end.

Ad hoc scheduling, capacity experiments and their reports belong to external
operator scripts. The dated script under `experiments/` records the October 2026
capacity investigation and is excluded from installed releases.
When the experiment reaches a CPU, memory-stall, budget, or configured-ceiling
limit, it stops increasing capacity and releases its admission lease. The current
worker ceiling remains under the ordinary controller and budget checks. Queue
overload, an OOM kill, disabled workers, or lost observations can explicitly
pause new work. Stopping the experiment itself preserves the current ceiling.

## Several installs on one machine

Several Unix accounts can each run their own install on one machine: units,
slices, state and the host identity all belong to the account. Each controller
still measures the whole machine. Where an administrator limits each account's
user slice, every install already sizes itself inside its own limit. Without
administrator access, the installs can divide the machine among themselves by
naming one directory in each account's `host.json`:

```json
{"shared_host_dir": "/srv/tauceti-fleet-shared"}
```

The running controller picks the setting up at its next five-second cycle, with
no restart; removing it returns the install to sizing itself alone. The directory
must already exist and be writable by every fleet account. Fleet never creates
it or changes its permissions. Set the sticky bit so that no account can replace
another's file, use the directory for nothing else, and keep it on local storage:
it is read and written inside the controller loop.

Each cycle the controller writes `<machine_id>.json` there, mode 0644:

```json
{"version": 1, "expires_at": 1762750000.0, "workers": 8, "ci_busy": false}
```

`workers` is the install's worker ceiling while workers are enabled and inside
any weekly schedule, or the number of its workers still alive if that is larger. `ci_busy` reports a CI job
running in that install, or, while its runner list is unavailable, any live CI
guest, which that install already counts as busy for its own reserve. A claim expires after 15 seconds, so an install whose
controller has stopped drops out. Each cycle starts by publishing the claim from
the install's own job records and the job starts its guests have announced,
before any request to GitHub, and a background thread renews it every five
seconds, so a cycle that waits on GitHub or fails keeps a running CI job's claim
alive. Each renewal also marks CI busy when a job record or a native runner's
start hook shows a job that began during the wait; a VM guest's start, and the
end of any job, show at the next cycle. The other installs' claims change two
decisions:

- The worker soft memory limit grows by the install's share of spare RAM, its
  `workers` over the sum of everyone's, where an install alone grows by all of
  it. The share is of the RAM spare at that moment and is recomputed each cycle,
  so RAM that an idle install leaves unused goes to the others over successive
  cycles.
- A CI job in any install raises the worker reserves in all of them as an
  install's own CI does: admission pauses at the compiler gate's headroom, and
  the soft limit keeps one worst-case Lean file free.

Everything else stays per install. Each account's `tauceti-fleet.slice` keeps
its own hard limit of host RAM minus the OS reserve, so across accounts the
reserve rests on the soft limits and on every install pausing at the same
measurement. Each install admits its own `max_workers`; choose ceilings that fit
the machine together. CI compiler permits, the ten-second spacing of guest
starts and guest sizes are per install, and CPU weights rank CI above workers
only inside one account. Lean starts on workers need no claim: each waits on
machine-wide CPU use and available RAM. Claims are taken on trust: an account
that publishes a false one can hold the other installs' workers back.

`status` shows the number of other installs, their workers and this install's
share; `doctor` adds a `shared-host` check. An unusable directory appears in
both, and until it is repaired the install sizes itself alone.

## GitHub CI setup

The controller reconciles each guest with the existing GitHub runner inventory.
JIT runners serve one job and disappear after completion. If a guest remains
alive after its registration disappears, fresh complete inventories must confirm
the absence across ten minutes before the controller retires it and provisions
a replacement. The result identity is retained for normal result collection.
Registered runners, including offline runners, are preserved: neither VM age
nor a guest completion message authorizes stopping a build. Failed or incomplete
inventory reads do not authorize cleanup. Job timeouts remain the workflow's
responsibility. Orphan retirements appear as `ci_orphan_retired` in local events.
An offline runner that remains registered waits for GitHub's ephemeral-runner
cleanup; the controller does not infer job completion from lost connectivity.

The controller admits no new worker round while a filesystem its workers write has
less than 20 GiB free: the home directory, Fleet's state and data, and the workers' data root, build
cache, Mathlib pool, repository snapshots and GitHub gateway cache, each where the worker's
environment places it (`TAUCETI_LEGACY_DATA_ROOT`, `TAUCETI_BUILD_CACHE_ROOT`,
`TAUCETI_SHARED_MATHLIB_ROOT`, `TAUCETI_SHARED_REPOSITORIES_DIR`) or at its default. A store
not yet created counts as the filesystem it will be created on, and each directory directly under
the data root counts too, since a part moved elsewhere leaves a link there. A data root the
controller cannot locate (an `XDG_DATA_HOME` under an unknown account's `~`, say) holds new
rounds back the same way, without stopping the controller or CI. Rounds already running finish, and admission
returns on the first pass that finds the space back. Set the floor with
`worker_disk_floor_gib` in `host.json` (0 turns the check off); `status` shows the
filesystem and its free space as the admission reason.

When the runner inventory fetch fails (a CI broker 503, for instance), the
controller keeps AI workers admitted for a grace period, 15 minutes by default,
set by `ci_inventory_grace_seconds` in `host.json` (0 disables it). During the
grace it starts no CI guest and retires none on inventory evidence, counts every
live guest as busy for the worker memory reserve, and admits at most the workers
the last pass with a fresh inventory admitted; memory, schedule, lease and
manual pauses still apply. It retries the fetch every 10 seconds. Status shows
the failure under `ci_errors.inventory` and `ci_inventory_grace`, and local
events record `ci_inventory_unavailable` and `ci_inventory_recovered`. Past the
grace, or after a controller restart with no good inventory yet, workers pause
with `controller error; run doctor` until the inventory returns.
For broker-enrolled hosts, deploy the accompanying broker change before updating
hosts: inventory observations must retain ownership until explicit retirement,
so a runner omitted once can appear again on the next observation.

The [companion TauCeti PR](https://github.com/TauCetiProject/TauCeti/pull/16862)
extends the existing runner picker. Worker integration is in
[TauCetiWorker #270](https://github.com/TauCetiProject/TauCetiWorker/pull/270). With
`FLEET_CI_ENABLED` unset/false, production routing is unchanged. Before enabling:

1. Configure an organization runner group named `TauCetiFleet`, restricted to
   `TauCetiProject/TauCeti/.github/workflows/pr-build.yml@refs/heads/main`. The
   host verifies this policy before registration.
2. Supply the host profile's `runner_group_id` and a credential with organization
   self-hosted-runner write permission. Worker GitHub permissions alone may not
   provide this. Only an encoded, single-job JIT configuration reaches a guest. Use a fine-grained or App token
   scoped to Self-hosted runners; do not use a broadly scoped admin token for CI reads.
3. Keep production routing disabled while enabling a prepared host's CI role and
   manually dispatching `nightly-verify.yml` on main. This registers a disposable
   runner but starts no paid agent. Verify runner acquisition and completion.
4. Configure TauCeti's `FLEET_RUNNER_GROUP_ID` variable and `FLEET_READ_TOKEN`
   secret (runner read permission), then explicitly set `FLEET_CI_ENABLED=true`.

Initial bors attempts prefer online, idle fleet runners. Incomplete inventories,
API errors, disabled routing, and busy/offline hosts select the existing
Namespace configuration. GitHub makes the actual assignment within the trusted
group. An unacquired fleet job is bounded to two minutes, then force-canceled to bypass always-running finalizers and rerun under
the **same workflow run ID** once cancellation is confirmed. Failed handoff posts
a verified staging failure so bors can recover instead of waiting indefinitely. Second attempts
always use Namespace. This preserves bors's unique staging-run identity;
run-attempt fencing protects status publication. Acquired builds and ordinary
validation failures remain with the existing failure/recovery pipeline. After a
fleet infrastructure failure, its host stops registering capacity for 15 minutes, allowing
fresh bors retries to choose Namespace. Candidate proof failures keep the host
available. An explicitly identified GitHub API quota failure also keeps a
healthy host available: moving the same request to Namespace cannot repair a
shared API quota. This exemption requires the trusted workflow's dedicated quota
step and a clean host service exit; unrelated setup failures still cool down.
A confirmed Bors cancellation keeps a healthy host available in any job phase,
including setup and cache publication. Host faults and actual infrastructure
step failures still take precedence. Cancellation classification reuses the
existing host receipt, successful runner completion and bounded GitHub metadata reads.
The cooldown survives controller restart.

Guests have private writable overlays and unprivileged networking, with no
shared host directory or host administrative credentials. Each handles one job
and shuts down. Host-side cache publications are not introduced; the existing
trusted publication workflow remains separate. Worker-built artifacts never
seed CI's trusted caches. QEMU user networking provides outbound connectivity;
it also exposes the host loopback through its virtual gateway, so host-local
services must authenticate callers. The workflow filesystem/network sandbox
remains the boundary for candidate code inside a guest.

## Grants

```sh
tauceti-fleet budget server1 --grant 100
tauceti-fleet budget server1 --set-grant 0
tauceti-fleet budget server1 --grant-rate 10
tauceti-fleet budget server2 --grant-rate 10
tauceti-fleet budget
```

These wrap the existing local grant ledger; `--set-grant` sets the balance (for example to 0, so only the rate funds new rounds) through a logged adjustment. New hosts start with zero credit
and replenishment; existing budgets are retained. Grants require one explicit
host and are never automatically retried after an ambiguous SSH response.
Queries can aggregate hosts. API-billed workers on a host share its budget;
subscription workers do not draw on it. Estimated
session costs reserve funds before launch; receipts settle actual costs. Credits
accumulate while idle. Grants govern admissions, not a hard billing cap, and
active sessions may settle into a deficit.

## Status and cost estimates

```sh
tauceti-fleet status
tauceti-fleet status server1
tauceti-fleet status server1 server2
tauceti-fleet status --json
tauceti-fleet status --all-jobs
tauceti-fleet status --workers
tauceti-fleet status -f
tauceti-fleet status server1 --follow
```

`status` is the single machine/fleet reporting command. Without a host argument,
it includes fleet totals when multiple distinct machines are enrolled. Host
aliases never multiply costs or output. Offline hosts retain their last small
status snapshot with an explicit age and unavailable-host error; new machines
without a snapshot contribute no invented financial totals.

Naming several hosts shows them together: the CI lines once, a worker total, one
column per host (report freshness, workers alive/working/idle, admission limit,
CPU idle, worker memory, rounds, PRs, spend and budget), then the fleet totals and
merge queue. Hosts are queried in parallel; an unreachable host shows its cached
snapshot or `unreachable` and does not delay the others. It combines with `-f`,
`--json` and `--workers`. One named host keeps the full single-host view.

The CI pool activity table uses the same public aggregate as `/ci`: running and
waiting builds, latest completion and outcome, oldest running/waiting job ages,
and finished totals for 1h/3h/24h with failure and cancellation counts. Builds are
the default; `--all-jobs` includes control jobs in the same table. JSON includes
both scopes, all completion outcomes, and exact job identities and URLs under
`_ci.pool_activity`. Coverage and observation age are explicit. An unavailable
public source retains the last cached summary with an error; missing observations
under partial coverage are unknown. Host-specific status still shows every pool.

Known GitHub zombies never enter the text: jobs queued for over 24 hours, and
workflows queued with no jobs that long, are left out of Run/Wait, the oldest
wait and the backlog line, and the text does not mention them. JSON keeps their
`stale_waiting` counts. They hold no runner and block nothing. We never file
GitHub support requests about them; TauCetiWorker
`docs/queue/github-zombie-runs.md` records the policy and the known runs.

The operator client fetches one public manifest and its jobs summary per status
invocation, independently of host count. It does not fetch job-detail pages or
scan GitHub. This table needs only the updated operator CLI; hosts need no change.

`status -f` / `--follow` opens a live, scrollable view. Use arrows or j/k,
Page Up/Down, Home/End (g/G), and q or Ctrl-C to quit. Left/right scroll wide
reports. Each host uses one persistent SSH connection and sends a new snapshot
when its prepared status, CI overview, configuration, or activity report changes.
File checks are local to that host; follow mode makes no GitHub requests and
does not start host collectors. One client background reader refreshes the public
pool aggregate every 30 seconds; redraws read its prepared cache. Disconnected hosts retain their last
snapshot while the stream reconnects with backoff. Hosts need the updated Fleet
CLI for streaming. Without a terminal, follow prints snapshots as they change;
`status --follow --json` emits newline-delimited JSON snapshots.

`--workers` adds a table under each host's worker summary, one row per worker:
state, stage, the PR or target it holds, agent, time in the current round and
its last log line. The workers' latest PR events follow it: opened, pushed,
replied, closed, and a finished round. It combines with `-f`. `status --json`
always carries the same facts: every entry of `status.workers` has `agent`,
`provider` (the agent of the round in progress), `pr`, `round_started_at` and
`log_line`, and `status.worker_events` holds the last 15 events. The controller
prepares them with each report, about every five seconds, from the worker
status files, the last 64 KiB of each worker's console log and the last 128 KiB
of `worker-events.jsonl`; it makes no GitHub request. A round's start is the
time on its opening log line, read in the controller's time zone, and is
unknown once that line lies before the part of the log that is read or when
the latest opening line names another stage or target (a worker closing a PR
after spent repair attempts logs none). Stage,
target and round time appear while a worker reports `running`, `verifying` or
`working`; stage and target also during the back-off after a failed round.
GitHub writes that are neither a reply nor a closure, such as label changes,
are left out of the events.

The first lines report running jobs by runner pool,
the PR-build and other-workflow backlogs, and account authoring pressure
against its configured PR limit. Running-job counts cover all organization
workflows, including small control jobs. Backlog reporting separates pending
and queued workflows. A second line shows verified stuck records and records
without confirmed active jobs; these are not added to waiting work. Verification
requires a complete empty/terminal job inventory and a settled workflow, never
age alone. An old pending workflow remains waiting. Counts come from retained shared
observations before detail-page limits; incomplete observations remain explicit. Authoring pressure uses the workers' complete cached survey:
non-draft roadmap PRs, with the same selected-area and exclusion scope. A focused
worker can have spare authoring capacity even when the account's all-roadmap
limit is reached. Missing facts are unknown; old observations retain their age.

Bors batch sizes and history follow the spending/budget tables. Per-host OOM
events and storage/cache diagnostics appear later, after those tables; the fleet
total does not repeat each host's storage statistics. Storage figures describe
the last background cleanup, and artifact reuse/time counters sum the latest
preparation report per worker rather than measuring current work.
Saved recovery work gets one compact line per host, with nonzero incomplete,
corrupt or error counts. Per-round retry reasons, internal repair states and
cleanup instrumentation remain in `status --json`.

`status` only reads a small prepared file for these lines. The independent
`tauceti-fleet-observe.timer` prepares observations about every five minutes,
with a randomized delay. A nonblocking lock and a persisted attempt deadline
also bound concurrent and failed refreshes. Each refresh uses one Bors snapshot,
the public CI manifest and its prepared backlog summary, the shared service's
**cached-only** running-job snapshot, and existing local worker survey responses.
It makes no GitHub run-count requests and does not scan runs or jobs. The shared snapshot adds no discovery requests and can
remain stale when no scheduler has refreshed it. Existing host-service setup
installs the observation timer; for a live code update, install/start only that
timer while leaving the controller, workers, and CI guests running. JSON status
includes the combined observations under `_ci` and each host's `ci_overview`.

Costs have 24h, 7 days and All time columns. All conversation costs, including reviews
and fixes for others, are amortized over landed PR output. Each window includes
every fleet-created PR that landed during that window, regardless of when it was
opened. Open PRs receive no LOC credit. Older retained creation receipts remain
eligible. Fleet totals pool costs and landed LOC before computing the ratio.
Completed costs and recorded running usage are shown separately.
Missing LOC is estimated from measured landed PRs in that window. Such estimates
show `~` and measurement coverage. With no measured sample, output contributes
zero; positive spending over zero LOC shows `$∞`. Older creation-cohort summaries
show unavailable landed output until their collectors are refreshed.

Updated worker collectors also supply **attributed landed LOC**. This estimates
our share of each landed PR using measured local authoring, fix and review costs
and our fraction of its observed review passes. It credits reviews/fixes of
other contributors' PRs and accounts for outside reviews of our own. Production
cost per LOC and review cost per pass are measured dynamically; there is no fixed
author/reviewer split. Every recorded review pass counts equally.

`Estimated $ / attributed LOC` charges all spending, including unsuccessful work,
`bump`, `progress` and other overhead, against this attributed output. Fleet totals
sum locally estimated credit and dollars before dividing. Attribution coverage
is explicit; missing cost links, LOC, review records or calibration samples add
no credited output. Partial rates are labelled explicitly; all-missing rates are unavailable. Host-local worker/group credits share common denominators and sum to the host total. Cross-host production assists can overlap; no global ownership reconciliation is attempted. Fleet totals still count each landed PR once: updated hosts name the landed PRs behind their counts, and a PR touched by several hosts has attribution data only when every one of them has it. While any host still reports counts without PR names, the fleet's landed PR coverage shows as unavailable rather than an overlapping sum. A host with workers disabled and no prepared activity, such as a CI or queue host, is left out of the fleet totals rather than blanking them. The original authored-LOC rate remains visible. Older hosts
show attribution as unavailable until their worker collectors are updated.
This uses existing local receipts and already-synced review archive records,
with bounded cached reads in the existing worker collector. Fleet status adds
no processes, scans or network requests.

Spending has 3h, 24h, 7d and All time columns: worker-hours recorded, API dollars
per worker-hour and API dollars per elapsed hour, using accrued usage from running, completed and interrupted conversations.
Native final totals correct token-price estimates at the original usage timestamps;
legacy costs without timestamps are spread over the conversation duration.
Budget reservations are excluded from both rates and cost/LOC. A compact quality
note identifies incomplete usage. New machines use elapsed
recorded time; fleet totals pool spending over the longest covered wall-clock
duration rather than averaging machine rates or adding machine-hours.
`Worker-hours recorded` sums recorded round durations across workers, clipped to
each window; capacity/budget/quota waiting does not inflate it. The worker-hour
rate pools spending over summed worker time; the elapsed-hour rate pools spending
over the longest covered wall-clock duration. These values come from the same
prepared worker summary, with no extra collector or GitHub requests.

For a host whose workers run Codex, or Claude under subscription billing,
`status` prints one usage line per provider above these tables, and
`status --json` carries the same figures per host under `subscription_usage`:

```
Claude usage: 5h 62% left, resets in 2h00m; 7d 41% left, resets in 3d08h (read 10m ago)
```

The agents counted are those the worker definitions are written with: the
profile's, or each [slot group](#slot-groups)'s, and an `auto` worker uses both
providers. The figures are the responses the workers' pacer last cached on the host. Fleet sends
no usage request, so a line ages while no worker is checking its quota, and a
window that has reset since the reading shows no figure. Fleet looks for them in
the workers' data root: `worker-data/root` in Fleet's data directory, a
`TAUCETI_LEGACY_DATA_ROOT` set with `workers --env` or in the worker manager's
own environment, and, while it holds worker state and `worker-data/root` holds
none, Worker's per-user root (`$XDG_DATA_HOME/tauceti`, with `XDG_DATA_HOME` from
either place, else `~/.local/share/tauceti`, or on a Mac
`~/Library/Application Support/tauceti/data`). It also looks in the runtimes of
earlier Worker revisions. When Codex reported its
limit reached, the line says so before the percentages, and the JSON reading has
`limit_reached`. Claude readings are looked for beside `~/.claude` and beside
every login a worker recorded as the source of its isolated copy, which is where
a worker started with `CLAUDE_CONFIG_DIR` in its launcher's environment keeps
them. Workers whose agents run on a setup-token read usage with a separate login
named by `TAUCETI_CLAUDE_USAGE_CREDENTIALS`, a login directory or its credentials
file, and keep their readings beside it. Fleet then looks beside that login
instead: the one stored on the host when the profile has
`claude_usage_credentials_file`, else the one that the host's `workers --env`, or
else the worker manager's own environment, names as an absolute or `~/` path.
The caches are kept per access token.
Where the login's credentials file names its token (`.credentials.json`, or the
file `TAUCETI_CLAUDE_USAGE_CREDENTIALS` names; not on macOS for the agents' own
login, where the worker reads the Keychain first), Fleet
hashes it to pick that login's reading: readings under the login's earlier tokens
are left out, and until a worker reads usage under a renewed token the login shows
`no reading under the current token yet` (`"awaiting_reading": true`). Otherwise Fleet cannot tell which credential is
active. A reading is current while the worker would still use it (an hour for
Claude, ten minutes for Codex) or while a window it shows spent has not reset.
While more than one credential has a current reading, each is printed on its own
line under a short credential label, and the JSON value is `{"credentials": [...]}`;
a single reading is printed with its label whenever other credentials have older
ones, which the JSON counts in `other_credentials`.

Native host coding rounds can share immutable extracted Mathlib snapshots with
private copy-on-write builds. The native activity collector prepares the sharing
summary as well; Fleet only renders it. See the worker
[shared Mathlib documentation](https://github.com/TauCetiProject/TauCetiWorker/blob/main/docs/shared-mathlib.md)
for `auto|off|required` modes, capability diagnostics, bounded canaries and rollback.

Bors squash-merges are counted using exact-head promotion receipts imported into
the shared state server's cache by its existing cron, at most once per five
minutes for the whole fleet. This reads Bors's stored journal without GitHub API
calls or changes to merge-queue state. Ordinary closed PRs do not produce a
missing-landing warning.

`tauceti` prepares accounting, LOC observations, review counts and local CI
history in background. Fleet only collects the small prepared summaries.
Neither status nor LOC preparation issues new GitHub API requests. The `budget`
command remains the explicit interface for grants and replenishment changes.

## Status export

A host can keep a world-readable copy of its status for programs run by other
Unix accounts on the same machine, which have neither SSH access to the fleet
account nor a Fleet configuration of their own:

```sh
tauceti-fleet status-export big-server --dir /srv/fleet-status
tauceti-fleet status-export big-server           # show the saved setting
tauceti-fleet status-export big-server --clear   # stop exporting
```

The host saves this as `status_export` in `host.json`. It is unset by default and
changes take effect without a restart or any change to admissions. While it is
set, the controller writes `DIR/<machine_id>.json` at most once every 30 seconds:
a finished temporary file in the same directory, mode 0644, renamed into place,
so a reader never sees a partial file. The directory must already exist. Fleet
never creates it or changes its permissions, so the operator decides who may
read it; several fleet accounts can share one directory they can all write to,
since their machine ids differ. A failed write is reported once in the
controller's log and retried at the next interval; admissions and CI continue.
Use local storage: the write happens inside the controller loop. `--clear` stops
the updates and leaves the last file for the operator to remove.

The file is the per-host object of `tauceti-fleet status --json` (the value under
each host name) with one added key, `exported_at`, the Unix time of the write.
`machine_id` identifies the host; `exported_at` dates the file and
`status.observed_at` dates the controller report inside it. The object holds no
credential contents. It does hold the account's spending, budget balance and PR
counts (`activity`), its GitHub account name (`ci_overview`), and worker and
runner identities, process ids, and paths under the fleet account's home
directory and cgroup (`status`), so export only to a directory whose readers may
see those.

`tauceti_fleet.status_view.render(objects)` returns the text of `tauceti-fleet
status` for a `{label: object}` dictionary of such objects:

```python
import json
from pathlib import Path

from tauceti_fleet import status_view

objects = {path.stem: json.loads(path.read_text()) for path in Path("/srv/fleet-status").glob("*.json")}
print(status_view.render(objects), end="")
```

It uses its argument alone: no Fleet configuration or cached observations, no
SSH, no network requests and no credentials. It therefore draws every section
whose data hosts prepare (running jobs, backlog and authoring pressure, the
per-host report, activity, cost and budget tables, fleet totals across distinct
machines, Bors batches and history, and host diagnostics) and omits the three
that the operator client fetches from public sources: the CI pool activity
table, the merge-queue table and queue history. Labels are the caller's; a
reader that tracks freshness compares `exported_at` with its own clock. The file
format and `render` are interfaces other tools may build on.

## Development

```sh
python -m unittest discover -s tests -v
uvx ruff check tauceti_fleet tests
uv build
# Optional measured user-service contention test; one logical CPU for 3 seconds:
python tests/host_priority.py
```

Configuration: `~/.config/tauceti-fleet`; state: `~/.local/state/tauceti-fleet`;
runtime/images: `~/.local/share/tauceti-fleet`. These roots support corresponding
`TAUCETI_FLEET_CONFIG`, `TAUCETI_FLEET_STATE`, and `TAUCETI_FLEET_DATA` overrides
for isolated tests. To keep a host's data directory on another filesystem, run
`add` with `TAUCETI_FLEET_DATA` set in the host's environment: the host records the
path as `data_dir` in `host.json`, and every later command, unit and `update` uses
it without the variable (the variable still wins where it is set). Choose the
location at the first `add`. Prepared worker runtimes, release links and worker
checkouts record absolute paths, so to move an installed host's directory, drain
its roles, move it, and leave a symlink to it at the old path; repeating `add`
with the variable then records the new path. While a role is enabled or a CI
guest is outstanding, `add` refuses a `TAUCETI_FLEET_DATA` that is not the
directory already in use, before it switches the release or the launcher. `prepare` and `update` rebuild a worker runtime they
find away from the path it was built at. Those overrides do not cover systemd user units, which Fleet
writes under `~/.config/systemd/user` and drives with `systemctl --user`, so every
test module (and `tests/__init__.py`, for `python -m unittest tests.test_x`)
imports `tests/fleet_test_home.py` before any project code: it gives the run a temporary
HOME and XDG directories and a recording `systemctl`, and fails the run if a real
user unit names its temporary directory. Credentials and runtime state are never part of release
archives. `release.json` pins the required TauCetiWorker commit.

Test modules that drive the systemd, cgroup and /proc side set
`hostos.MACOS = False` after their imports, so that on a Mac they cannot take
the launchd side and reach the developer's own `launchctl`; `tests/test_macos.py`
patches it to true and replaces every `run`.

See [local validation](docs/validation.md) for measured rootless tests and the
remaining activation checks.

## Roadmap focus

Steer a configurable share of worker slots toward any set of roadmap directories:

```sh
tauceti-fleet focus big-server --percent 20 --areas PDE,SymplecticGeometry,DGFloer
tauceti-fleet focus big-server --percent 35  # keep the same areas
tauceti-fleet focus big-server             # show the saved setting
tauceti-fleet focus big-server --clear     # return every slot to ordinary selection
```

The host saves this setting in `host.json` and publishes it in its live admission
policy. Changes take effect on subsequent roadmap rounds without rewriting worker
definitions, restarting workers, or changing worker/CI admissions. Focused slots select an area before their survey and run the usual maintenance,
review, and authoring cascade within that area. The remaining slots keep the
existing global maintenance behavior. An explicit
worker `--roadmap-only` still wins, and `--roadmap-skip` exclusions still apply.
Workers require the corresponding TauCetiWorker focus support; older workers
ignore the additional policy field.
A worker that authors from a [target list](#target-lists) takes no focus.

At 40 admitted workers, 20% designates eight slots. These slots draw uniformly
from the eligible focus areas at the start of each round. The other
32 draw from the entire eligible roadmap list for new authoring, including focus areas. The share
therefore reserves attention rather than capping the total attention those areas
receive. It describes slots, not a guaranteed percentage of runtime or completed
PRs. Whole slots are spread through admission order; any fractional remainder
uses one additional slot with a per-round probability. One worker with 20% focus
therefore draws from the focus list on 20% of its rounds on average.
The allocation follows the current admitted capacity automatically. `status` reports how many
rounds in progress (running or surveying) chose a focus area, then the slot count at
the current admission limit. That limit falls to zero while new rounds are paused,
but rounds already running keep the focus they started with. Focused slots
retain the account-wide open-PR limit. When capped with no available maintenance
in the chosen area, they fall back to global maintenance instead of exceeding
that limit. Changing only the areas preserves the saved percentage; the first
configuration defaults to 20%. Invalid saved focus disables only focus, with a
diagnostic in `status`; worker and CI admissions continue.

For an initial PDE and symplectic-topology focus:

```sh
tauceti-fleet focus big-server --percent 20 --preset pde-symplectic
```

The preset contains exactly six roadmaps: PDE, SymplecticGeometry,
HeegaardFloer, DGFloer, HamiltonianFloerOperations, and TaubesGromov.
Supporting analytic and geometric roadmaps remain available to the ordinary pool.
The concrete directory names live in [`focus.py`](tauceti_fleet/focus.py).
Use `--areas` to replace it with any list. Names are case-sensitive top-level
roadmap directories. Unknown or skipped areas are filtered against
the worker's current roadmap inventory; when none remain, it logs the condition
and uses ordinary selection so focus cannot strand a worker. Future roadmap
additions require updating the configured list or reapplying an updated preset.
`status` reports the effective whole and fractional slot allocation.

## Slot groups

Every worker slot runs the profile's agent through the worker's full rotation of
work phases unless the profile divides the slots into groups, each with a count,
an agent, and optionally the phases it is limited to:

```json
{
  "mixed": {
    "github_account": "operator",
    "claude_billing": "subscription",
    "slots": [
      {"count": 6, "agent": "auto"},
      {"count": 2, "agent": "claude", "roles": ["review"]},
      {"count": 1, "agent": "codex", "roles": ["progress"]}
    ]
  }
}
```

`roles` takes the worker's phase names: `rebase`, `bump`, `lint-repair`,
`progress`, `fix-ci`, `fix`, `review`, `overlap-fix`, `overlap-scan`, and
`roadmap`. A group without `roles` runs the full rotation, and one without
`agent` uses the profile's. Fleet writes each group as the `agent` and `only`
keys of its workers' definitions and holds every group to the profile's other
keys: API billing admits only `claude` groups, and an `auto` group excludes
`author_model` and `author_effort`. `doctor` checks the agent CLI of every group,
and `status` shows the subscription usage of every group's agent.

A group whose phases include `progress` can also carry the worker's progress
report settings, which Fleet writes under the same names on that group's
workers:

```json
{"count": 1, "agent": "codex", "roles": ["progress"],
 "progress_strategy": "threshold", "progress_max_open": 3, "progress_skip": ["Sandbox"]}
```

`progress_strategy` takes `threshold`, `progress_max_open` a positive integer,
and `progress_skip` a list of roadmap directory names; the worker's reference
describes each. They need a TauCetiWorker release that reads these keys (an
older one refuses the whole `workers.toml`) and, for `threshold`, a
`progress_ref` whose `plan` has the strategy. `progress_repo` and `progress_ref`
are profile keys and apply to every worker on the host. The longest wait
between two `threshold` plans is the worker's `TAUCETI_PROGRESS_POLL`, set
with `workers --env`.

The same list can be read and replaced on a running host, without a drain:

```sh
tauceti-fleet slots big-server            # the groups, their workers, and how many are admitted
tauceti-fleet slots big-server --group 4:auto --group 4:claude:review --group 1:codex:progress
tauceti-fleet slots big-server --clear    # every slot alike again
```

Each `--group` is `COUNT:AGENT[:ROLE,ROLE...][:KEY=VALUE...]`; an empty agent,
as in `2::review`, keeps the profile's. A further setting follows as
`KEY=VALUE`, a list joined by commas:
`1:codex:progress:progress_strategy=threshold:progress_skip=Sandbox,Drafts`.
The groups given replace the saved list.
Repeating `add` applies the profile's `slots` the same way when the profile has
the key, and leaves the host's groups alone when it does not.

Worker ids stay positional (`fleet-<machine>-<n>`). An edit keeps every worker
in a group that still describes it and rewrites only the definitions that
change group: going from the profile above to the command above rewrites two of
the nine. The worker manager restarts a worker whose `agent`, `only` or
progress setting changed once its round in flight finishes. Fleet admits a
worker whose agent or phases were rewritten, including by `--clear`, only once
its live status shows the new ones, so one that has not started yet waits for
its first pass after it does.

A group that shrinks gives up admissions and keeps its definitions, so no
other worker's id changes. A definition left outside every group is written
`enabled = false` once its worker is neither admitted nor in a round, and the
worker manager then stops that worker; one in a round finishes it first. The
definition stays disabled until a group that grows takes it, before any
definition is added, and its worker starts again. `slots` lists these workers
under `outside`, as `stopped` or `finishing`. `--clear` enables them all again.

The counts say how many slots exist; `workers --max` remains the admission
ceiling, so raise it when the groups total more. A ceiling below the total
admits each group within one slot of its proportional share, and raising the
ceiling only adds slots: a ceiling of five on the profile above admits three
`auto` slots, one reviewer, and the progress slot. [Roadmap focus](#roadmap-focus)
takes its share from the admitted slots whose phases include `roadmap`.

Groups and `--maintenance-workers` both set work phases, so a host takes one or
the other: give the maintenance slots a group with their roles instead. The
both-forge and forge-preference counts still apply to the lowest-numbered slots,
whatever group holds them, and pass over the definitions outside every group:
`--both-forge-workers 12` means twelve workers that a group holds. A definition
outside every group keeps the forge settings it was last written with.

## Target lists

Have every worker on a host author from an operator target list: a markdown file
of milestones on the way to one goal, grouped by roadmap, each naming the items
that have to land first. TauCetiWorker's `docs/target-lists.md` defines the
format and how a worker chooses from it.

```sh
tauceti-fleet targets big-server --file goal.md                       # transfer this file
tauceti-fleet targets big-server --file /srv/lists/goal.md --on-host  # use a file on the host
tauceti-fleet targets big-server                                      # show the list and its counts
tauceti-fleet targets big-server --audit                              # compare it with the host's files
tauceti-fleet targets big-server --audit --apply                      # compatibility option; currently no automatic rewrites
tauceti-fleet targets big-server --clear                              # workers choose areas themselves again
```

`--file PATH` reads the file on the machine where the command runs and stores a
private copy on the host at `~/.config/tauceti-fleet/roadmap-targets.md`; a later
transfer replaces that copy. With `--on-host`, `PATH` is an absolute path on the
host and the workers read that file in place, which suits a list kept in a git
checkout there or shared by several installs. A symlink is saved as the file it
names when the list is set, since workers resolve the path when they start; after
repointing the link, set the list again. A transferred list is at most 256 KiB,
the room it has inside the request to the host; a list on the host may be up to
16 MiB. Either way the list must carry the `<!-- tauceti-targets:v1 -->` marker.
Fleet invokes the Worker's versioned, offline `_targets-inspect` interface: the
same strict parser that workers use rejects duplicate slugs, malformed items,
missing prerequisites and dependency cycles. Fleet has no separate list parser.
The worker validates roadmap availability during selection.

The host saves the path in `host.json`, and the controller writes it into every
worker definition as `roadmap_targets` on its next pass. No drain is needed.
The worker manager restarts a worker whose definition changes once its round in
flight finishes, so setting, moving or clearing a list applies from each
worker's next round; workers read the file at
the start of each roadmap round, so new contents at the same path, including
every repeated transfer, change no definition and restart nothing. The installed
TauCetiWorker must report `roadmap_targets` and `targets_inspect` in its Fleet
protocol. A running manager must also advertise those capabilities and
`graceful_restart` through its live socket, which a live update leaves in
place. Fleet refuses to set a list otherwise, because a worker manager that does
not know the key loads no worker from definitions that name it; restarting
`tauceti-fleet-workers.service` moves the manager to the installed runtime.
Workers in their own scopes keep running and the new manager adopts them; a
worker whose status shows degraded isolation runs inside the manager's service
and its round ends with it.
`doctor` blocks worker activation for the same reason or when the saved list has
become unreadable.

`status` adds the list under the focus line:

```text
Target list: 12 items in 3 areas: 4 done, 2 in flight, 3 eligible, 3 blocked
  Counted from the file's marks and this host's rounds; workers separately resolve open and merged pull request markers at any age
  Rounds in progress: fleet-0123abcd-3 Probability/strong-law
```

Done and in flight are the file's `[x]` and `[~]` marks, plus the items that
rounds in progress on this host hold (each worker reports its item as
`roadmap_target`). An open item is eligible when everything it needs is done
and blocked otherwise. The controller reads only the list and the worker status
files for this. Workers additionally treat an item as in flight while an open
pull request carries its marker and as done once one has merged, so they may
see fewer eligible items than this line. `targets HOST` prints the same counts
per area.

`--audit` validates the list with the canonical parser and reports active
rounds whose item is missing or marked done. It is offline and does not rewrite
the list. The old prepared activity inventory cannot prove a complete target
marker or distinguish partial landings, so it is not evidence for ticking an
item done. `--apply` remains accepted for compatibility but reports zero
corrections. Workers resolve complete versus partial merged markers on the
appropriate forge, including completion older than their broad listing window;
Fleet's displayed file-only counts deliberately do not claim that live view.

A worker under a target list takes no roadmap focus. With both set, `focus`,
`targets` and `status` say that the focus share is not applied; it applies again
after `targets HOST --clear`.

## Goals

A goal is a target list kept in the roadmap repository as `goals/NAME-items.md`
(the roadmap repository's `goals/README.md` describes goals, and TauCetiWorker's
`docs/target-lists.md` how a worker chooses from one). Have every worker on a
host author from it:

```sh
tauceti-fleet goal big-server                  # show the goal
tauceti-fleet goal big-server some-goal        # author from goals/some-goal-items.md
tauceti-fleet goal big-server --only           # with no eligible item, author nothing
tauceti-fleet goal big-server --clear          # workers choose areas themselves again
```

With no eligible item a round authors an ordinary roadmap round in one of the
goal's areas; `--only` makes it author nothing instead, and `--no-only` undoes
that. Either may accompany a name. A name is letters, digits, `_` and `-`,
starting with a letter or digit. A goal and a target list are exclusive: `goal`
refuses while a list is set and names `targets HOST --clear`, and `targets`
refuses while a goal is set and names `goal HOST --clear`.

The host saves `goal` and `goal_only` in `host.json`, and the controller writes
them into every worker definition on its next pass. No drain is needed: the
worker manager restarts each worker once its round in flight finishes. Each
round reads the items file from its own roadmap checkout, so Fleet never opens
it and shows no item counts; `goal HOST` and `status` show the name, whether
`--only` is set, and the rounds in progress that hold an item. Setting a goal
needs the installed TauCetiWorker to report `goal` in its Fleet protocol and a
running manager to advertise `goal` and `graceful_restart` for the same
`workers.toml`; clearing needs only `graceful_restart`. `doctor` blocks worker
activation while a goal is set and the installed worker has no goal support.
As under a target list, workers take no roadmap focus while a goal is set.

## Weekly schedule

Admit new worker rounds only during chosen parts of the week:

```sh
tauceti-fleet schedule big-server "Mon 23:00 -> Thu 07:00"
tauceti-fleet schedule big-server "Mon 23:00 -> Thu 07:00" "Sat 09:00 -> Sun 21:00" --timezone Europe/Berlin
tauceti-fleet schedule big-server          # show the saved slots, the current slot and the next boundary
tauceti-fleet schedule big-server --clear  # admit at any time again
```

The host saves the slots in `host.json` as `worker_schedule`; a host without one
behaves as before. Outside every slot the controller uses a worker ceiling of
zero in its ordinary admission decision: admitted rounds finish, no new round
starts, and the manager, the worker definitions, `workers --max` and CI
admissions are untouched. Inside a slot the schedule changes nothing. A change
applies on the controller's next pass, a few seconds later, without a restart or
a timer unit.

Slot times are wall-clock times in the host's local time zone, the zone its
controller runs in. `--timezone` names an IANA zone to use instead and is saved
with the slots; setting slots without it returns to host local time. Across a
daylight-saving change a slot is an hour shorter or longer, and a time the
change skips counts as the end of the skipped hour. Days are English
names or their first three letters and times are 24-hour. A slot whose end is
earlier in the week than its start runs past Sunday midnight, and slots that
touch or overlap count as one. Several slots are separate arguments or one
comma-separated argument, given before any option.

`status` shows the zone, the current slot and the next boundary:

```
Starting new work: paused; outside the weekly schedule
Weekly schedule (host local time): outside every slot; next slot starts Mon 23:00 CET (in 2d 3h)
```

JSON status has the same facts under `status.worker_schedule`, with the boundary
as `boundary_at` in epoch seconds. A saved schedule the controller cannot read
admits nothing and is reported there; `--clear` or a new set of slots replaces
it. `schedule.seconds_until_slot_ends(config)` gives other host-side code the
admission time left in the current slot.

## Attention

`attention` lists what on a host is waiting for a person:

```sh
tauceti-fleet attention                    # every enrolled host
tauceti-fleet attention server1
tauceti-fleet attention server1 --lookup   # ask each pull request's forge about it
tauceti-fleet attention server1 --ack 412  # archive the records for pull request 412
tauceti-fleet attention server1 --ack all
tauceti-fleet attention --json
```

The list is built from three sources
([`attention.py`](tauceti_fleet/attention.py)):

- Halted workers: each worker reporting `halted`, with the forge and the reason
  it names (`github:invalid-credentials`, `forgejo:identity-mismatch` and so on;
  an unqualified reason from an older worker release is GitHub's), what to put
  right on that forge, and the `clear-halt` command. A Forgejo token is replaced
  in the file the worker's `TAUCETI_FORGEJO_TOKEN_FILE` names on the host.
- Claude credentials: a profile's setup-token or usage login inside its notice
  period, lapsed or missing, with the sign-in that replaces it.
- The worker's incident records: a `rebase`, `fix` or `fix-ci` round that ended
  with nothing on the forge (`declined`, with the agent's final message, the pull
  requests it named and the transcript path), and a stage that has used its
  attempts on a pull request head (`budget-spent`). The format is
  TauCetiWorker's `docs/incidents.md`. A worker release without incident
  records ignores the setting, and this source stays empty.

The first two need no setting and leave the list by themselves, once the halt
is cleared or the credential replaced; `--ack` applies to incident records only.

A record names its pull request's forge, GitHub or a Forgejo instance. A Forgejo
item, whose origin is the one the worker writes (HTTPS, or HTTP on a loopback
host, IPv6 in brackets), is listed as `PR #412 on Forgejo <origin>` with its
Forgejo link and an `ack id` such as
`git.example.org/TauCetiProject/TauCeti#412`; so is a record of a GitHub
repository other than the workers' own, with an id such as
`TauCetiProject/TauCetiRoadmap#12`. `--ack` takes that id, and the bare number
acknowledges only the workers' own GitHub repository. A record of any other
forge is listed under its key and never looked up.

Records are off until the host's profile sets `incidents`:

```json
{
  "personal": {
    "github_account": "operator",
    "incidents": true,
    "hold_declined": true
  }
}
```

With `incidents` true, every worker definition gets
`TAUCETI_INCIDENTS_DIR=~/.local/state/tauceti-fleet/incidents` and
`TAUCETI_HOLD_DECLINED=1` in its `env` table. The second variable keeps a stage
off a pull request head that a `declined` record names, so a decline waits for a
person and is not retried at that head; it also withholds the closure `fix`
makes after spent attempts on that head. `hold_declined` false writes
`TAUCETI_HOLD_DECLINED=0` instead, so a value in `worker_env` or in the worker
manager's own environment cannot turn the hold back on: records are still
written, and a declined head is retried until its attempts run out, each retry
rewriting the record. Fleet's two variables replace any of the same name in
`worker_env`, and `attention --json` reports the hold the definitions carry.
Both keys change worker definitions, and unlike the profile's model keys they
still take a drained `add` on an active host. Set
`incidents` to false to turn the records off; removing the key from the profile
leaves the host as it was.

`--ack` moves the matching live records into `incidents/acked/` and deletes
nothing. An acknowledged `declined` record still holds its head, and an
acknowledged `budget-spent` record is not written again for that head; delete
the file to release either. When `acked/` already holds a record of the same
name, that one is kept as `<name>.1`, `<name>.2` and so on, which the worker
does not read, so only the latest acknowledged record holds a head. Each
acknowledgement holds the directory's `.records.lock` while it does this, so
overlapping ones run one after the other. `--ack` needs an explicit host.

An item leaves the list by itself once its pull request is merged, closed or at
a different head than the record names. The evidence is pull request state
already on the host, read from the worker's prepared activity database, and only
an observation from a later second than the record's `last_at`, which has
whole-second resolution, counts; a `--lookup` answer is dated from when its
request started. That database covers GitHub pull requests this host's workers
opened, and is never matched against a Forgejo record. For the rest, `--lookup`
asks the record's forge: GitHub with the host's credential, a Forgejo instance
anonymously through its REST API, so a private Forgejo repository cannot be
looked up. It asks once per listed pull request, once per pull request an item
names until that one is known to be merged, or closed since the record was last
written, and once per dropped record whose pull request has not merged, since it
can reopen at the same head. That is at most 100 requests a call, each pull
request asked about least recently first, so repeated calls reach every one. A
forge that fails leaves the other's requests to go ahead and is asked after them
in later calls, and a pull request its forge will not show (HTTP 404, or 403 on
Forgejo) is reported and asked again in turn without stopping the rest of that
forge. The answers are kept in `~/.local/state/tauceti-fleet/attention/`, where
overlapping lookups keep, per pull request, the answer whose request started
last; the worker's live record files are never rewritten. Nothing else in `attention`
or `status` contacts a forge. `--ack all` also archives the records the list had
already dropped.

Once a minute the host controller moves the records whose pull request has
merged into `incidents/acked/`, each with an `overtaken` field giving the time
and `merged`; a record a person acknowledged has no such field. A record the
controller cannot both move and mark is left live, with any earlier archive as
it was, for the next pass; one a stopped controller left moved but unmarked is
marked by the next pass. A record dropped because its pull request closed or
moved to a new head stays live, since the pull request can come back to that
head, and `--lookup` asks about it again.
The controller makes no forge request for this: a record judged from a
`--lookup` answer is moved on the next pass.

In the same pass the controller counts the listed items, and `status` shows the
count above the host's worker lines, with the command:

```text
Needs you: 4 items (1 budget-spent, 2 declined, 1 halted)
  tauceti-fleet attention server1
```

A host with `incidents` unset shows the block only while a worker is halted or
a credential is due.

An incident directory Fleet cannot list is an error in `attention` and a
`Needs you: unavailable` line in `status`, never an empty list.

## Worker progress alerts

`tauceti-fleet install-fleet-alert` on the operator's control host installs a systemd timer
that runs `tauceti-fleet fleet-alert` once a minute from the installed Fleet release, so
`update local` takes effect at the next run. Each run reads every inventory host's status, as
`status` does, and judges hosts whose workers are enabled and admitted. Such a host has a
problem when at least 80% of its live workers (and at least three) are in backoff or blocked
(`waiting-*` states other than the capacity, budget and quota admission waits), when no worker
is alive, or when its workers have finished no round without failure (or with an unconfirmed
outcome) in the last hour after an hour of admitted observation. A problem lasting 15 minutes sends one alert. Recovery
needs 15 minutes of positive evidence (such a round in the last hour, or an explicit
admission pause, or most workers waiting for capacity, budget or quota) and sends one message; disabling
the host's workers closes the alert at once. Unreachable hosts, cached or stale controller
reports, missing fields and stale round counts neither open nor close an incident, and five
minutes without a fresh report restarts any pending period. State
lives in `~/.local/state/tauceti-fleet/fleet-alert.json`.

The same run checks TauCeti's API docs build at most once an hour, with two unauthenticated
reads of the public `api-docs.yml` run list on `main` (the 20 newest successful and finished
runs, taking whichever finished last, so a rerun of an older run counts). When the newest finished run did not succeed
and the last success is more than 24 hours old, it sends one alert; the next successful run sends
one recovery message. An unreadable run list neither opens nor closes the alert.

Once an hour it also reads the public CI pool summary that `status` shows (two reads of
ci-data.taucetiproject.org, no GitHub requests) and judges each host's pool on its builds'
successes against successes plus failures; cancellations and skips do not count. A pool alerts
once when, in its 3 h or 24 h window, it finished at least 10 such builds with under 10%
successes, its 3 h window is also under 10%, and the rest of the fleet in the same window
finished at least 10 with over half succeeding and is not under half in the last 3 h either (so a
broken `main` is not blamed on one host). The shared pools count toward the rest of the fleet.
A slot whose guest cannot build fails fast, so the 3 h window catches it within a few hours
while a healthy slot finishes only a handful of builds in 3 h; the 24 h window catches slower
failures. The alert closes with one message when the pool's latest build succeeded after the
alert opened and its 3 h window is at least half successes; after that, only windows that start
after the recovery (by the summary's own observation time) can reopen it. The shared pools
(`self-hosted`, `github`, `namespace`, `unknown`) are not judged. A partial, stale or
unreadable summary, one missing a window, or a pool that finished nothing in 3 h neither opens
nor closes an alert.

Without `--zulip-config` the messages go only to the unit's journal
(`journalctl --user -u tauceti-fleet-alert`). With it, they are posted as a Zulip bot,
each opening with ":robot: Claude says:". The file
must be mode 0600 and names either a stream and topic or a user to message privately:

```json
{"site": "https://leanprover.zulipchat.com", "email": "BOT_EMAIL", "api_key": "BOT_API_KEY", "stream": "STREAM", "topic": "TOPIC"}
```

Use `"recipient_id": USER_ID` in place of `stream` and `topic` for a direct message; this is
the format of the queue's `TAUCETI_QUEUE_ZULIP_CONFIG`. A failed post is retried on the next run.

## Cloudflare spend alerts

`tauceti-fleet install-spend-alert --zulip-config FILE` on the operator's control host installs
an hourly systemd timer running `tauceti-fleet spend-alert` from the installed Fleet release. Once
per UTC day, from 02:00 UTC, it reads the previous day's Durable Object SQLite rows (by namespace)
and R2 operations (by bucket and action) for the TauCeti account from Cloudflare's GraphQL
Analytics API. When Durable Object rows written exceed 30 million or R2 Class A operations exceed
3 million (`--rows-written-threshold`, `--class-a-threshold`), it sends one message, in the
fleet alert's Zulip format, naming the largest namespaces and buckets with their counts and an
estimated cost at list prices before free allowances. A day is reported once; a failed read or
post is retried every hour for up to three days, and a reply lost after delivery repeats the
message rather than dropping it. A result that fills a whole page counts as a failed read, never
as complete totals. Without `--zulip-config` the totals and messages go only to
`journalctl --user -u tauceti-spend-alert`, recorded apart from delivered days, so configuring
delivery later still sends that day's message. State lives in
`~/.local/state/tauceti-fleet/spend-alert.json`.

The credential is wrangler's OAuth login on the account (`~/.config/.wrangler`, whose
`account:read` scope covers analytics), so `wrangler` must be on the `PATH` the installer
records. The alert only reads that file: when the access token has expired, or Cloudflare rejects
it, it runs `wrangler whoami` once to let wrangler refresh it. Redirects are refused, so the
token goes only to `api.cloudflare.com`. `--token-file` uses a mode-0600
Cloudflare API token with Account Analytics read instead. `tauceti-fleet spend-alert --dry-run
[--day YYYY-MM-DD]` prints the totals and the message that would be sent, sending and recording
nothing; `--day` is accepted only with `--dry-run`.

## Public operations telemetry

The existing Tau Ceti `/ci` page can display approved host observations alongside
queue and GitHub jobs. `tauceti-fleet monitoring --help` runs an independent,
read-only publisher. It consumes the existing prepared status stream, never
resource probes, GitHub discovery or admission mutations.

For an operator-controlled bridge, provide a private JSON registry containing
`{alias, machine_id, target}` rows. Every permanent ID must be the full verified
identity, and every alias must be approved for publication. Duplicate identities
are rejected. Run `tauceti-fleet monitoring --registry FILE --state-file FILE
--publish-url https://ci-data.taucetiproject.org/ingest/operations/hosts
--token-file PRIVATE_GRANT`. One persistent identity-checked SSH stream serves
each host. Viewer traffic opens no connections. Fact observation age and stream
heartbeat age are distinct; disconnects retain the last facts.

An operator bridge registry may set a host's `target` to `null` when no bridge
connection is configured. It publishes that host as unobserved and opens no SSH
connection; a broker-enrolled host can independently start pushing later. The
bridge also forwards only numeric cloud-pool counts from the already-prepared
shared capacity cache, preserving its observation time and scope. It performs
no new capacity discovery.

Enrolled volunteers need only the usual package reinstall and
`tauceti-fleet enable ...` command. Enable automatically provisions the independent
telemetry sidecar. The sidecar obtains its approved alias from its own enrollment
broker; volunteers do not receive an extra token, registry file or install command.
Telemetry setup or publication failure cannot prevent enable or interrupt work.

The sidecar uses the existing host-bound enrollment credential only at that host's
own broker. The broker forwards sanitized observations with a separate grant to
CI; it never sends the host credential to CI. Monitoring/policy requests bypass
the runner-registration serial queue and do not call GitHub. Worker-only/direct
hosts can use the operator's bridge with a separate telemetry-only grant.

The broker's `OPERATIONS_PUBLIC_HOSTS` variable is the approved public
`[{machine_id,alias}]` registry. Its `OPERATIONS_INGEST_TOKEN` secret is the CI
receiver's host telemetry grant. Keep public aliases/configuration separate from
private SSH targets and credentials. Configure both readers before starting
producers; empty/unconfigured public scopes fail closed.

Public projections contain permanent host and VM/runner identities, coarse
worker states, prepared CPU/memory/compiler pressure, worker task counts and
task-limit rejections, per-drive I/O rates and latency under kernel device names
(`nvme0n1`, `sda`, `md127`, `dm-0`; the broker rejects any other name) and source
freshness. They
exclude private paths, raw errors, process arguments, credentials, environment,
prompts and model output. Unsupported metrics remain unknown. Slot absence and
observer failure do not establish free capacity. Historical telemetry starts only
at activation; the earlier period is unknown.


The broker operator configures telemetry once with
`python services/ci-broker/scripts/setup.py monitoring`, after deploying the CI
reader. Its private setup directory contains `operations-hosts.json` with only
approved `{machine_id, alias}` rows and `operations-ingest-token`, copied from the
CI reader's telemetry-only host grant. The setup command validates these files,
sets the forwarding secret and deploys the public policy. It never changes host
admissions or enrollment credentials. Later ordinary broker deploys retain this
explicit policy (`keep_vars`). Removing an alias disables new publication for
that host; remove it from the CI reader's public scope to revoke public reads.


`status` includes a detailed merge-queue table from the prepared public operations
snapshot: head and sealed-successor roles, PR counts, live repair/preparation claims,
Lake build-task counters, CI phases and their times, waiting PRs, worker activity and
the last confirmed landing. Prior preparation is distinguished from later additions.
These reads use only the public snapshot and bounded immutable detail pages; they do
not query GitHub or run worker collectors. A failed refresh retains the last facts
with their original observation time and an explicit cached/stale label. Follow-mode
redraws use the same local cache, refreshed by its existing background reader.

Merge-queue timestamps default to `Australia/Sydney`, displaying AEDT or AEST as
appropriate. Use `tauceti-fleet status --timezone UTC` to override it; the option also
applies to `--follow`. JSON includes the same queue facts under `_ci.queue`.
Lake counters count build tasks, can have growing totals, and are not CI verdicts.


Current queue details and rolling history have their own caches, so an older follow
client refreshing the CI-pool cache cannot remove them. The `Queue history` table
reads the current controller's read-only `/statistics` ledger projection; the retired
Bors statistics feed is not a current queue history source. It reports distinct PR
landing receipts, landed batches, completed CI attempt outcomes and workflow-run
p50/p95 durations for 1h, 3h, 24h and 7d. Run durations include setup, reporting and
publication, and are labelled separately from build-only time. Failed refreshes keep
the original facts visibly cached/stale. Existing follow processes need a restart
to load a new client release.

`status` opens with a project-wide throughput line, for example `Merged last 24 h:
1,070 PRs, 380,885 Lean LOC (as of 08:03 AEDT)`, and `--json` has the same figures,
with per-batch rows, under `_ci.merged_24h`. It covers every PR the queue merged into
TauCeti main, not only Fleet-authored ones. The window is the 24 hours up to the public
queue snapshot's observation time. PRs are the distinct members of the batches that
landed in the window with a landing receipt, less members the queue removed or
withdrew; this matches the `PRs landed` 24h ledger count. `lean_lines_inserted` is
the lines inserted in `*.lean` files by each landed batch's `base..tip`, from
Forgejo's compare diff (`git diff -M --histogram`, so renamed files count only their
edits; deletions are not subtracted), summed over the batches. A line replaced later
in the window counts each time it lands, so the sum can slightly exceed one diff
across the whole window. The window's landings must form one unbroken chain of base
and tip commits from the landing before it, and diffs are checked against their hunk
headers and declared length; otherwise the refresh fails rather than undercounting.
Commits pushed to main outside the queue are not counted, and the line says so when
main's tip is not the last landing. Each landed batch is measured once and cached in
`status-cache/merged-24h.json`, including batches measured by a refresh that failed
or hit its 30-second limit. Later refreshes read only the public queue snapshot and a
few batch shards, at most every five minutes (every minute after a failure), one
process at a time. A failed refresh keeps the last figures marked cached with the
reason, and `STALE` once they are over an hour old.

The queue table labels the oldest sealed non-head batch `next head`, with later
sealed batches `sealed, waiting`. A sealed batch has fixed membership even when
its preparation has finished; only unsealed batches receive incoming PRs.

Enable locally verified PR labeling with `tauceti-fleet workers HOST --self-tested`, or disable it with `--no-self-tested`. This persists `self_tested = true` in the host’s generated worker definitions. Workers apply the `self-tested` label only after the normal successful local verification; reviews and staging tests remain required. Install a Worker release supporting `--self-tested` and hand over the running manager to that runtime, preserving worker scopes, before enabling this setting. The command checks the installed runtime and running manager for support. The admission ceiling and active rounds are preserved.

Gradually move worker slots to Forgejo with `tauceti-fleet workers HOST --forgejo-workers 1`.
The highest-numbered selected slots discover, maintain and author PRs on Forgejo using the ordinary
worker source flags; remaining slots continue on GitHub. Set the count to `0` to return
them to GitHub. Lower-numbered GitHub slots retain admission priority under pressure.
With [slot groups](#slot-groups), the selected slots are the last ones admitted under the
ceiling, and each keeps its group's agent and phases.
This does not change the admission ceiling, CI routing or active rounds.

Keep some slots tending existing PRs on both forges with `tauceti-fleet workers HOST --maintenance-workers 10`.
The lowest-numbered selected slots rebase, repair, fix and review existing PRs on GitHub and Forgejo
(`rebase`, `bump`, `lint-repair`, `progress`, `fix-ci`, `fix` and `review`; no `roadmap` or overlap
stages), so they author no new mathematics PRs (globally paced `progress` reports still open
TauCetiRoadmap report PRs) and keep admission priority under pressure; they take precedence over
`--forgejo-workers` for those slots. Set the count to `0` to return them to ordinary routing. Like the
other worker policies this survives controller rewrites and does not change admissions or active rounds.

Run ordinary workers on both forges with `tauceti-fleet workers HOST --both-forge-workers 40`.
The slots right after the maintenance slots work existing PRs on GitHub and Forgejo like the maintenance
slots, and when neither forge has claimable PR work they author roadmap PRs on Forgejo
(`new_pr_forge = "forgejo"`); every stage runs, including `roadmap` and the overlap stages. They also
take precedence over `--forgejo-workers` for those slots. The maintenance and both-forge counts together
cannot exceed `--max`. Set it to `0` to return those slots to ordinary routing. To switch a host whose
maintenance slots should all author, run `tauceti-fleet workers HOST --maintenance-workers 0
--both-forge-workers N` in one command.

Give the lowest-numbered maintenance or both-forge slots a GitHub-first preference with
`tauceti-fleet workers HOST --github-first-workers 15`. Those slots walk GitHub's rebases,
re-reviews, fixes and first reviews before any Forgejo work (automatic bumps still come first on
either forge), and fall back to Forgejo when GitHub has nothing claimable; the other maintenance
slots keep one closeness-to-landing order across both forges. The preference covers the maintenance
slots first, then the both-forge slots, so the count cannot exceed `--maintenance-workers` plus
`--both-forge-workers`. Set it to `0` to remove the preference. It needs a Worker release and
running manager that support `prefer_forge`; workers pick it up between rounds.

Reserve a few maintenance or both-forge slots for reviews with `tauceti-fleet workers HOST --review-first-workers 5`.
The slots right after the GitHub-first ones offer re-reviews, then first reviews, on either forge before
any rebase or fix (automatic bumps still come first), and fall back to the normal landing order when no
review is claimable, so approvals keep reaching the queue while long rebases hold the other slots. The
GitHub-first and review-first counts together cannot exceed `--maintenance-workers` plus
`--both-forge-workers`. Set it to `0` to
remove the reserve. It needs a Worker release and running manager that support `review_first`; workers
pick it up between rounds.

Give the maintenance or both-forge slots after the review-first ones a Forgejo-first preference with
`tauceti-fleet workers HOST --forgejo-first-workers 20`. Those slots walk Forgejo's rebases,
re-reviews, fixes and first reviews before any GitHub work (automatic bumps still come first on
either forge), and fall back to GitHub when Forgejo has nothing claimable. Forgejo has no per-account
posting limit, so these slots keep producing approvals while GitHub's limit holds GitHub reviews. The
GitHub-first, review-first and Forgejo-first counts together cannot exceed `--maintenance-workers` plus
`--both-forge-workers`, so the three never share a slot. Set it to `0` to remove the preference. It
needs a Worker release and running manager that support `prefer_forge`; workers pick it up between
rounds.

The worker hard-links build outputs from a shared cache (`TAUCETI_BUILD_CACHE_ROOT`, default
`~/.cache/tauceti/builds` in the account's passwd home) into checkouts under the worker's data
root: `worker-data/root` in Fleet's data directory, or `TAUCETI_LEGACY_DATA_ROOT` when set with
`--env`, or `~/.local/share/tauceti` while only that holds worker state. The pool, that root's
`checkouts` and `state` (each where it really is, when it is a symbolic link), and a
`LAKE_CACHE_DIR` set with `--env` in place of `state`, must be on one filesystem. `doctor` reports `worker-build-cache`
as blocked, which also refuses `enable --workers`, when they are not or when one cannot be
inspected; point the cache at the data filesystem with `--env TAUCETI_BUILD_CACHE_ROOT=PATH`.
`--env TAUCETI_SHARED_ARTIFACTS=0`, or an empty `LAKE_CACHE_DIR`, turns the sharing, and with it the requirement, off; a `bubble`
profile's rounds prepare no host cache, so the check does not apply to them.

Set an environment variable for every worker with `tauceti-fleet workers HOST --env NAME=VALUE`,
and remove one with `--unset-env NAME`; both repeat. The host stores them as `worker_env` and
writes them into each generated worker definition's `env` table, so they survive the controller
regenerating `workers.toml` on start. Hand edits to that table do not. Workers pick up the change
between rounds. The worker refuses to load a definition whose `env` table is over 16 KiB (each name
and value plus two), so Fleet refuses a `--env`, `progress_repo` or `progress_ref` change that would
take `worker_env` and the variables Fleet adds to it past that. Names the worker or Fleet sets (`TAUCETI_FLEET_*`, the worker slice, state and
runtime directories, OOM score, grant ledger `TAUCETI_BUDGET_DIR`, GitHub state service,
`GH_TOKEN`, `GH_CONFIG_DIR`, `PATH`), the stores Fleet reads (`TAUCETI_ACTIVITY_DIR`,
`TAUCETI_GITHUB_SHARED_DIR`, `XDG_STATE_HOME`) and the login locations `CLAUDE_CONFIG_DIR`,
`CODEX_HOME` and `HOME` are refused; a worker keeps the login it was first seeded from.

The worker manager's `PATH` is Fleet's `bin` directory, then `~/.local/bin` when the
controller's `PATH` lacks it, then the controller's `PATH` in its own order. So an agent CLI
installed in `~/.local/bin` (the native Claude Code installer, `uv tool`) wins over an older
system package of the same name. The controller's `PATH` is the one `add` or `enable` ran
with on the host; for a remote host that is its non-interactive SSH login. A controller start,
such as `update`, rewrites the worker manager unit, but a running manager keeps its old `PATH`
until it restarts (`tauceti workers --config ~/.config/tauceti-fleet/workers.toml manager-stop
--leave-workers`, then `systemctl --user start tauceti-fleet-workers.service`), and each worker
takes it at its own next restart.

Set the swap the workers slice may use with `tauceti-fleet workers HOST --swap-gib N` (default 1).
The host stores it as `workers_swap_gib`, rewrites only that line of its workers slice unit and
reloads systemd, so the running slice takes it immediately; workers and admissions continue.
The installed Worker and running manager must advertise source-selection support;
changes take effect between rounds. Provision the private Forgejo worker credential
before enabling native slots: an owned file of mode 0600 at `~/.config/tauceti-forgejo/worker-token`,
or at the absolute path the worker environment's `TAUCETI_FORGEJO_TOKEN_FILE` names. Raising a
Forgejo, maintenance or both-forge count, or changing the worker environment while one is nonzero,
refuses what the worker would refuse when those slots start: `TAUCETI_PR` with maintenance or
both-forge slots (it targets one forge), and, for a `TAUCETI_REPO` other than TauCeti or another
Forgejo server, a missing origin or native repository ID (`TAUCETI_FORGEJO_REPOSITORY_ID`). The
default credential file is used only while `TAUCETI_FORGEJO_ORIGIN` is unset or exactly
`https://git.taucetiproject.org`: the worker resolves it under each slot's own home for any other
spelling of the same server, so those need `TAUCETI_FORGEJO_TOKEN_FILE`. Setting a count to `0`
is never refused. `doctor` reports both as `worker-forgejo-slots` and `forgejo-token`, which block
`enable --workers`. Increase the count only after checking useful
work, queue admission, Forgejo latency and server resource pressure.
Before downgrading to a Worker release without source-selection support, set the count
to `0` and wait for those workers to adopt their GitHub definitions. Keep at least one
native worker elsewhere while native PRs still need maintenance. A routing rollback
takes effect at safe idle windows; it is not an emergency stop for an active round.

A host's workers act as one account, so they share one repair attempt budget per PR: each
generated worker definition's `env` table sets `TAUCETI_SHARED_ATTEMPTS_DIR` to
`worker-attempts/` in the Fleet state directory, created mode 0700. The manager replaces a
running worker whose definition changed after its current round, including one that outlived a
manager restart. A manager without `graceful_restart` support would instead stop those rounds at
once, so Fleet adds the default only when the running manager's ping reports that support, or, with
no manager running, when no worker is alive or the installed Worker reports it. Otherwise, and when
the manager does not answer, the definitions keep their current environment until Fleet next
writes them (controller start, `enable` or a `workers` policy change). Point the workers elsewhere
with `--env TAUCETI_SHARED_ATTEMPTS_DIR=PATH` on a local filesystem, or give each worker its own
budget again with `--env TAUCETI_SHARED_ATTEMPTS_DIR=`. The workers read the directory from their
own process on the host, never from inside a Bubble sandbox, so it needs no mount. A Worker
release without shared attempt budgets ignores the variable, so this is safe to deploy before it.

## Lapsed contributors

`tauceti-fleet contributors` reports people whose sustained PR or review volume stopped or fell
sharply, from GitHub (GraphQL), Forgejo and the merge queue ledger, with their open PRs and weekly
series. It only reads. [docs/contributors.md](docs/contributors.md) gives the sources, measures and
thresholds.
