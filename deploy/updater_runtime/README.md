# Protected updater runtime source

This directory is a review/distribution artifact. **Never point a root service
at this checkout.** Production executes only a root-owned copy at:

```
/usr/local/libexec/isadoraair-updater/
```

The initial privileged bootstrap uses fixed system tools only after an
unprivileged user has materialized and reviewed the exact release Git tree. Do not
run `sudo install` with source paths inside the live application checkout, use a
glob for privileged input, or execute a repository-owned installer. The exact
file-by-file commands, ownership/modes, disarmed-first sequence, PING probe,
sudo-policy verification, and final arming gate are maintained in
`docs/UPDATE_CENTER.md`.

The operator must edit the root-owned station identity deliberately, install a
reviewed/rendered copy of `deploy/isadoraair-updater.service`, and complete the
unrestricted-sudo remediation described in `docs/UPDATE_CENTER.md` before
arming update execution. Protocol v3/v4 maintenance requests may be exercised
while the updater remains disarmed; `START_UPDATE` cannot.

Runtime v4 keeps protocol v3 and formalizes two boundaries discovered during
the first r0005 production update. The shipped service grants root only the
ambient `CAP_SETUID` and `CAP_SETGID` needed for `/usr/sbin/runuser`; it retains
`NoNewPrivileges=true`, `UMask=0077`, and the existing `Protect*`/`Restrict*`
sandbox. Daemon construction then runs the fixed, bounded command
`/usr/bin/id -u` as `application_user` and refuses to create its socket unless
the returned UID is exact. The application-user child does not retain those
capabilities.

Materialized job directories are explicitly corrected to mode `0711` after
creation, despite the service UMask. This permits traversal of the known
read-only `source/` path without permitting directory listing. The staged
source tree remains `0555`/`0444` (or `0555` for executable files), and
`target.tar` remains root-only `0600`.

Any release whose predecessor diff touches `deploy/updater_runtime/**` must set
`manual_bootstrap_required: true`. Both the Django planner and this protected
runtime derive and enforce that fact independently. The protected helper never
self-updates. The exact r0005-to-r0006 bridge and the manual systemd capability
acceptance procedure are in `docs/UPDATE_CENTER.md`.

r0022 (companion-unit support) is itself one of those `deploy/updater_runtime`
changes, so it too requires `manual_bootstrap_required: true` and a manual
bridge before it takes effect — it never self-installs. It bumps
`MANIFEST_PROTOCOL_VERSION` 3 → 4 (a release-manifest execution-semantics
number, deliberately kept separate from the socket wire `PROTOCOL_VERSION`
above, which stays 3) and replaces "every `systemd_units_new_required` unit
gets `enable --now`" with a closed, protected-runtime-compiled policy map,
`release.MANAGED_UNIT_POLICIES`: `ENABLE_NOW` (unchanged existing behavior —
the explicit core services, and a companion `.timer`) or `INSTALL_ONLY`
(installed and daemon-reloaded, but never enabled or started — a
`Type=oneshot` companion `.service` meant only to be triggered by its own
paired `.timer`). `_cross_check()` also now permits a manifest to promote an
already-tracked, byte-unchanged unit template into that required contract
without a fake content edit — allowed only for a unit name already in
`MANAGED_UNIT_POLICIES`. Full detail, including exactly why the two protocol
numbers must stay independent, is in `docs/UPDATE_CENTER.md`'s "Managed-unit
activation policy" and "Release-manifest protocol version" sections.

If the trusted upstream uses SSH, provision a dedicated root-owned read-only
deploy key and known-host entry separately. Do not reuse an application-owned
SSH key or place credential material in `station.json`.

Generation 8/runtime 9 is the r0092 approval-bootstrap recovery. It accepts
wire v3 and v4; v4 adds only `APPROVE_MIGRATION_PLAN`. The authoritative
approval store is derived from `jobs_root` at sibling
`migration-approvals/`, root-owned 0700 with 0600 atomic records. The staged
Django probe never reads approval state. For an r0088 application, an OS-root
operator reviews and approves a terminal discovery job with this generation's
`updaterctl.py migration-review` and `approve-migration-plan` commands, then
starts a distinct execution job. Full commands and trust-boundary details are
in `docs/UPDATE_CENTER.md`.

Generation 9/runtime 10 is the r0093 protected-runtime idempotency recovery.
Before publishing an inactive candidate slot, the executor obtains the
supervisor's authoritative active generation and descriptor. An exact match to
the freshly trusted plan is recorded as the distinct durable
`runtime_already_authoritative` proof and satisfies the same mutation invariant
without staging, activation, or handoff. Same/higher non-matches fail closed.
Genuine forward candidates are signature/inventory/bundle verified while still
under `.staging`, before the prior-LKG slot is replaced. Wire protocols remain
3 and 4; manifest protocol remains 5.

Generation 17/runtime 14 holds background work while a release is applied:
`analyzer.py` places a hold on the analyzer's and the backup's units, waits for
work that is already running, and releases the hold only when the installed code
and the database are known to belong together. Nothing is held before the
supervisor names this generation as the active one. `chain.py` reads the release
chain in one pass and compares every manifest with its Git object; whatever it
cannot settle is decided by `release.py`, which is unchanged. New closed actions
exist in wire v4 only and are listed by `PING`. Both protocols stay. Operation:
`docs/UPDATE_CENTER.md`, "What an update does with the analyzer and the backup".
