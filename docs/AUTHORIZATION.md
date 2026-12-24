# Authorization — capability architecture (Roadmap 2.5)

This document covers what exists **today**, after Phase 2.5E (final
library authorization closeout). See
`PROJECT_NOTES.md`'s "Roadmap 2.5" section for the full audit history, the
operator's binding corrections to the original design, and the
phase-by-phase continuation record. This document is the durable,
git-tracked contract; `PROJECT_NOTES.md` is the working scratchpad.

## Operator procedure: enabling scheduled enforcement

```
Upgrade/install (enforcement defaults OFF -- current behavior preserved)
   ->
verify Roles (Config > Roles -- confirm Contributor/Remote Host/Station
   Administrator capabilities match what you expect)
   ->
configure active Talent Assignments (Django Admin > Authentication and
   Authorization > Users > the account's Talent Assignments inline, or
   Config > Talent Assignments station-wide) for every account that needs a
   requires_schedule=True capability (today: Remote Host)
   ->
review pre/post allowances (Django Admin > Config > Schedule Access)
   ->
enable Scheduled Talent Enforcement (the same Schedule Access page's
   checkbox -- refused if
   any account would be immediately locked out; see "Safe activation"
   below)
   ->
verify Remote DJ access (have a real Remote Host attempt to connect
   inside and outside their configured window)
```

Do not enable step 5 before step 3 is genuinely done for every existing
Remote Host -- the form itself refuses to let you, but the underlying
reason (a real account would be locked out) is what to actually check.

## The central distinction

**Page/workspace reachability is not the same thing as permission to
perform an operation.** IsadoraAir has two independent authorization
layers, and they must never be collapsed into one:

- `library.models.GroupAccess` (existing, unchanged by 2.5) — coarse,
  per-Group URL-prefix/exact/regex reachability, enforced by
  `library.middleware.GroupBasedAccessMiddleware`. Answers "can this
  user's browser reach this URL at all."
- `authz` (new, roadmap 2.5) — a capability evaluator answering "may this
  user perform this specific operation," enforced by an explicit
  `authorize()` call inside the view/service itself. A URL being reachable
  via `GroupAccess` never, by itself, implies any `authz.Capability`.

## Data model

```
User
  |
  +-- Group(s) ---- GroupAccess (unchanged: coarse reachability)
  |       |
  |       +-- GroupRole (one per Group, optional)
  |              |
  |              +-- Role
  |                     |
  |                     +-- RoleCapability -- Capability
  |
  +-- TalentAssignment(s) -- WHEN a schedule-restricted capability
         the user already holds may be exercised (roadmap 2.5B)
```

- **`Capability`** (`authz.models.Capability`) — a fixed, code-referenced
  vocabulary (see below). `requires_schedule=True` marks a capability
  that additionally requires an active `TalentAssignment` covering the
  current station-local moment (2.5B; see "Scheduled authorization"
  below).
- **`Role`** (`authz.models.Role`) — an admin-named bundle of Capabilities,
  via the `RoleCapability` through table.
- **`GroupRole`** (`authz.models.GroupRole`) — binds exactly one `Role` to
  one `auth.Group` (`OneToOneField` on `group`). A Group with no
  `GroupRole` row grants no capabilities at all, independent of whatever
  `GroupAccess` grants it.
- There is no direct User↔Role relationship. A user's effective
  capability set is always the union, across every Group they belong to,
  of that Group's bound Role's capabilities.
- **`TalentAssignment`** (`authz.models.TalentAssignment`, roadmap 2.5B) —
  a user's scheduled on-air window. **Not a role-grant mechanism**: there
  is no `role`/capability field on this model, and none should ever be
  added. It is temporal *scope* over a capability the user already holds
  through the Group→GroupRole→Role→RoleCapability chain above — it can
  never grant a capability the user otherwise lacks. See "TalentAssignment
  semantics" below for the full model.
- **`ScheduleAccessConfig`** (`authz.models.ScheduleAccessConfig`, roadmap
  2.5B) — singleton, station-wide `pre_schedule_allowance_minutes` /
  `post_schedule_allowance_minutes`. See "Scheduled authorization" below.

## The evaluator

`authz.evaluator.authorize(user, capability_slug, *, resource=None,
context=None, now=None, schedule_policy="enforce", bypass_cache=False)
-> AuthzResult` is the one authoritative place every view, and (2.5C) the
Remote DJ signaling server and the engine's periodic re-authorization
tick, ask "may this user do this." `AuthzResult` is `(allowed: bool,
code: str, reason: str)` and is truthy/falsy directly, so
`if not authorize(...):` works as a one-line guard. Stable `code` values:
`allowed`, `unauthenticated`, `disabled_account`, `capability_missing`,
and `no_assignment`, `outside_schedule_window`, `inactive_assignment` —
see "Scheduled authorization" below for exactly when each of the three
schedule-related codes is returned.

`authorize()` takes a plain Django user object, never an `HttpRequest` —
required because 2.5C calls it from the Remote DJ signaling server and
engine tick, which run on their own thread/GLib loop entirely outside any
Django request/response cycle (see `library/services/remote_dj_signaling.py`
and `library/services/engine.py::_remote_dj_authorization_tick`). `now`,
when given, must be an aware `datetime` and is used as "the current
instant" for schedule evaluation instead of the real wall clock — for
deterministic tests, and for any future caller that already has its own
authoritative instant in hand rather than wanting the evaluator to call
`django.utils.timezone.now()` itself.

**`schedule_policy`** (roadmap 2.5C) — one of three module constants,
controlling how a call site relates to the station-wide activation switch
(see "Safe activation" below):

- `SCHEDULE_POLICY_ENFORCE` (`"enforce"`, the default) — respect
  `ScheduleAccessConfig.scheduled_enforcement_enabled`. OFF: a
  `requires_schedule=True` capability behaves like an ordinary one
  (compatibility bypass — capability possession is still mandatory, the
  assignment/window check is skipped). ON: full schedule evaluation. Every
  real production call site (views, token issuance, signaling admission,
  the session re-authorization tick) uses this default.
- `SCHEDULE_POLICY_STRICT` (`"strict"`) — always fully evaluate the
  schedule window regardless of the station switch. Used by tests
  asserting the scheduling *mechanism* is correct independent of
  activation, and by the activation-safety validation itself.
- `SCHEDULE_POLICY_IGNORE` (`"ignore"`) — never evaluate the schedule
  window; capability possession alone is sufficient. Used for
  page-reachability-style checks (`library.views.remote_dj_page`) where
  the UX goal is "a Remote Host can always see their own console," with
  the real schedule gate enforced at the actual privileged operation
  (token issuance) instead.

This is a *different* knob from the staff/superuser bypass or ordinary
capability check — `scheduled_enforcement_enabled` being OFF never means
"authorization is off." Capability possession, `is_active`, and
`is_authenticated` are checked unconditionally regardless of
`schedule_policy` or the station switch.

**`bypass_cache=True`** (roadmap 2.5C) skips the process-local
Group→capability cache and reads fresh from the database. Real Django
request handlers never need this (the cache is correctly invalidated by
Django signals within that process). It exists for the Remote DJ
signaling admission check and the session re-authorization tick, both of
which run inside the separate `manage.py run_engine` process — a Role/
GroupRole edit made through the web (gunicorn) process's admin fires
Django signals only in *that* process, so the engine process's cached
copy would otherwise never see the change short of an engine restart.

**`authorize_many(user, capability_slugs, *, now=None,
schedule_policy="enforce", bypass_cache=False)`** (r0159) returns
`{slug: AuthzResult}` with exactly the decision `authorize()` gives each
slug, but reads the shared facts (Capability rows, granted capabilities,
`ScheduleAccessConfig`, TalentAssignments) at most once per call. Nothing
is kept between calls. It is for advisory presentation only: the Console
status poll uses it for the Fade to Stop control flags. Command admission
and the engine keep calling `authorize()` for every capability they
enforce, so a status flag never admits a command.

View-side convenience: `authz.evaluator.forbidden_response(result, *,
user=None, capability_slug=None)` turns a denied `AuthzResult` into the
right `JsonResponse` (401 if never authenticated, 403 otherwise). When
`user`/`capability_slug` are given (every 2.5C call site passes both),
it also records a lightweight audit event — see "Audit trail" below.

### Staff/superuser compatibility

`user.is_superuser` remains IsadoraAir's unconditional break-glass
authority and never needs a Role. Ordinary `user.is_staff` retains the
historic compatibility bypass for every operational capability except these
two live-session emergency powers:

- `remote_dj.emergency_mute`
- `remote_dj.force_disconnect`

For exactly those capabilities, ordinary staff follows the normal
`User -> Group -> GroupRole -> Role -> RoleCapability` path. This makes an
Admin grant genuinely configurable and revocable while leaving every other
legacy staff behavior unchanged. Staff still bypasses `GroupAccess`
reachability, but reachability is not authority: an ungranted staff account
can open the Console and still cannot see, submit, or execute these controls.
The emergency exception is centralized in `authorize()`; views, templates,
and the engine do not implement a separate staff rule.

**The implication is strictly one way.** Staff/superuser status never comes
from a capability. A Role grant does not confer `is_staff`, `is_superuser`,
Django Admin access, or Update Center authority. The ordinary staff bypass
continues to cover schedule-restricted capabilities (2.5B), so staff are not
required to hold a `TalentAssignment`; the two emergency capabilities are
not schedule-restricted. Superuser break-glass remains unconditional.

## Scheduled authorization (Phase 2.5B)

A `Capability` with `requires_schedule=True` requires, in addition to
ordinary Role/Group possession, an active `TalentAssignment` whose
**effective window** currently covers the moment being evaluated:

```
account valid
+ capability possessed (Group -> GroupRole -> Role -> RoleCapability)
+ an active TalentAssignment whose effective window covers "now"
= allowed
```

Capability possession is checked **first and independently**. A missing
`TalentAssignment` can never be compensated for by holding the
capability; holding the capability is never skipped just because a
matching assignment exists. Concretely, `authorize()` returns:

- `capability_missing` if the Role/Group chain doesn't grant the
  capability at all — before any assignment is even looked up.
- `no_assignment` if the capability IS granted but the user has zero
  `TalentAssignment` rows.
- `outside_schedule_window` if the user has at least one assignment, but
  none of them currently cover "now".
- `inactive_assignment` if an assignment would otherwise cover "now" but
  is marked `active=False` — a more specific diagnosis than
  `outside_schedule_window` for exactly this case (useful for "why can't
  this DJ connect" troubleshooting).
- `allowed` if an *active* assignment's effective window covers "now".

### TalentAssignment semantics

Fields: `user`, `day_of_week` (recurring, 0=Monday..6=Sunday) OR
`specific_date` (one-off override) — a `CheckConstraint` enforces
**exactly one** of the two, mirroring `library.models.ScheduleBlock`'s
own exclusivity pattern (the vocabulary is shared; the model is not —
see the audit finding in `PROJECT_NOTES.md` on why `ScheduleBlock`'s
hourly, row-per-hour content-scheduling shape is not an appropriate
parent for a human show assignment) — plus `start_time`, `end_time`, and
`active`. No `role` field, deliberately, and none should ever be added.

**Cross-midnight**: if `end_time <= start_time`, the assignment is
interpreted as crossing midnight (`TalentAssignment.crosses_midnight`
property). Saturday 22:00→02:00 means Saturday night through Sunday
02:00.

### Effective window (half-open interval)

```
effective_start = scheduled_start - pre_schedule_allowance
effective_end   = scheduled_end   + post_schedule_allowance

authorized iff:  effective_start <= now < effective_end
```

The **end is exclusive** — deliberately, so two back-to-back assignments
can never both claim the exact boundary instant. Example (schedule
18:00–20:00, pre=10min, post=15min): `17:49:59` denied, `17:50:00`
allowed, `20:14:59` allowed, `20:15:00` denied. Works identically when
either allowance is `0` (e.g. schedule 18:00–20:00, pre=post=0: `18:00:00`
allowed, `19:59:59` allowed, `20:00:00` denied).

### Cross-midnight / allowance-boundary algorithm

Rather than special-casing "this assignment crosses midnight" separately
from "an allowance pushes the window across a calendar-day boundary,"
`authz.evaluator._assignment_covers()` checks each assignment against
**three candidate calendar-day anchors** — yesterday, today, and tomorrow
relative to station-local "now" — and computes the effective window
fresh for whichever anchor(s) the assignment recurs/applies on. This one
mechanism, uniformly, handles:

- an ordinary same-day assignment;
- a recurring or specific-date assignment that itself crosses midnight
  (anchor = yesterday, e.g. "is this Sunday 00:30 covered by Saturday's
  22:00→02:00 assignment");
- a pre-allowance pulling a just-after-midnight assignment's window back
  into the previous calendar day (anchor = tomorrow, e.g. "is Friday
  23:55 covered by Saturday's 00:05 assignment with a 15-minute
  pre-allowance");
- a post-allowance pushing a late assignment's window into the next day
  (anchor = today, e.g. "is Thursday 00:04 covered by Wednesday's
  22:00–23:50 assignment with a 15-minute post-allowance").

Explicitly rejected as an implementation approach: filtering only
"today's" assignment rows at the database level and applying allowances
afterward — this misses every boundary-crossing case above. Assignment
row counts are small for a real station, so this is deliberately a plain
Python loop over `TalentAssignment.objects.filter(user=user)`, not a
clever, boundary-crossing-unsafe SQL query.

### Station time authority

`authz.evaluator._station_local_now()` converts to the configured
station timezone (`library.middleware.get_station_timezone()` /
`library.models.StationTimeConfig`) directly via `zoneinfo` — **not**
`django.utils.timezone.get_current_timezone()`, which depends on a
per-request `timezone.activate()` call that never happens outside a
Django request (required for 2.5C's engine/signaling-server caller).
Local wall-clock times are attached to the station zone via plain
`datetime.combine(...).replace(tzinfo=...)` and compared as aware
datetimes — standard zoneinfo/Django behavior, using Python's default
(`fold=0`) interpretation for the rare instant that falls in a
DST-transition's ambiguous or nonexistent hour. No separate DST
disambiguation policy exists; a station whose scheduled handoff moment
lands exactly inside a DST transition is a known, accepted edge case,
not specially handled.

### Station-wide access allowances

`ScheduleAccessConfig` (singleton, same `pk=1` `load()`/`save()` pattern
as `library.models.StationTimeConfig`) — `pre_schedule_allowance_minutes`
(default **10**) and `post_schedule_allowance_minutes` (default **15**).
Both are `PositiveIntegerField` (accepts `0`, rejects negative), editable
only through Django Admin, never hard-coded in the evaluator. Station-wide
only — no per-user or per-assignment override in 2.5B; not justified by
any repository finding, and would make the first implementation harder
for a small-station operator to reason about. The 10/15 defaults match
the exact example numbers used throughout the roadmap 2.5 audit and
workorder discussion.

### Safe activation (roadmap 2.5C, tightened in 2.5D)

2.5B established the mechanism but deliberately called it from no real
endpoint (every existing `remote_dj` account had zero `TalentAssignment`
rows, and enforcing on day one would have locked every one of them out).
2.5C wires the mechanism into every real endpoint (see "Endpoint-to-
capability mapping" below) but keeps the SAME safety property by gating
all of it behind one station-wide switch:

`ScheduleAccessConfig.scheduled_enforcement_enabled` (`BooleanField`,
**default `False`** on every existing and fresh install — added by
`authz.migrations.0005`, a schema-only migration; `AddField` backfills
the existing singleton row with the default automatically, so an
upgraded station's behavior is byte-for-byte unchanged until an operator
deliberately flips it):

```
enforcement OFF (the default):
    user must still possess the capability (Group -> GroupRole -> Role)
    the TalentAssignment/window requirement is compatibility-bypassed

enforcement ON:
    user must possess the capability
    AND satisfy the TalentAssignment/window requirement
```

**Admin validation before enabling**: `authz.admin.ScheduleAccessConfigForm.
clean_scheduled_enforcement_enabled()` refuses to save the field as `True`
if `authz.evaluator.users_missing_talent_assignments_for_scheduled_
capabilities()` returns any account — every active, non-staff,
non-superuser user who holds a `requires_schedule=True` capability
through their ordinary Group→Role chain but has **zero active**
`TalentAssignment` rows. This is an *active-row existence* check, not a
live-window check: an active future specific-date assignment or an active
recurring assignment satisfies it (a DJ scheduled for next Tuesday should
not block activation today), while inactive-only rows do not. Turning
enforcement back **OFF** is never blocked and never touches any
`TalentAssignment` row.

**The evaluator's `requires_schedule` semantics were never weakened** to
make this safe — `schedule_policy="strict"` (used by tests and by the
validation function itself) always evaluates the real window regardless
of the switch; only `schedule_policy="enforce"` (the default at real
call sites) respects it. The mechanism is fully, unconditionally correct
wherever it is asked to be strict; the switch only controls whether
ordinary production call sites ask for that yet.

### Production transition policy: existing Remote Hosts — CLOSED in 2.5C

Every real endpoint named in "Endpoint-to-capability mapping" below now
calls `authorize()` with the default `schedule_policy="enforce"`. Because
the station switch defaults to OFF, this is **not a behavior change** for
any existing production station until an operator deliberately: (1)
configures `TalentAssignment` rows for their real Remote Hosts, and (2)
flips the switch, which the Admin form will refuse to accept until step 1
is genuinely done. See the "Operator procedure" section at the top of
this document.

## Capability vocabulary

| slug | requires_schedule | Enforced at a call site? |
|---|---|---|
| `library.view` | no | no (existing checks unchanged) |
| `library.upload` | no | no (existing checks unchanged) |
| `library.manage_tracks` | no | **yes** (2.5A) |
| `library.manage_categories` | no | **yes** (2.5A) |
| `schedule.edit` | no | **yes** (2.5D) — schedule and PlaylistLog mutations |
| `rotations_playlists.edit` | no | **yes** (2.5D) — rotation and playlist-definition mutations |
| `voicetrack.record` | no | **yes** (2.5C — `_can_edit_voicetracks` now calls `authorize()`) |
| `remote_dj.connect` | yes | **yes** (2.5C) — token issuance, signaling admission, session re-check |
| `playout.control` | yes | **yes** (2.5C) — seek, deck commands (transport control; operator-only) |
| `playout.queue_manage` | yes | **yes** (2.5C, new — see below) — queue insert, force-next, playlist play-now |
| `playout.start_next` | yes | **yes** (2.23, `authz.0009`) — Start Next soft transition only; implies no deck, seek or mic authority |
| `playout.manual_mode` | yes | **yes** (2.5C) |
| `remote_dj.mic_gate` | yes | **yes** (2.5C) |
| `studio.mic_ptt` | yes | **yes** (2.5C) |
| `fx.fire` | yes | **yes** (2.5C) |
| `fx.manage_carts` | no | no (existing staff-only check unchanged) |
| `reports.view` | no | no (existing staff-only check unchanged) |
| `webrequests.administer` | no | no (existing staff-only check unchanged) |
| `monitoring.restart_service` | no | **yes** (2.5A) |
| `monitoring.reset_listener_counters` | no | **yes** (2.5D) — peak/TLH resets |
| `aircheck.control` | no | **yes** (2.5D) — start/stop Aircheck recording (the independent recorder's command endpoint since 2.1-A); since the 2.1-B Release D corrections, Stop only of a manual recording the same account started |
| `aircheck.stop_any` | no | **yes** (2.1-B Release D corrections, `authz.0011`) — station override: stop or cancel any Aircheck recording (another account's, scheduler-owned, or carrying scheduled coverage); confirmed and audited; requires an explicit role binding for ordinary staff |
| `active_message.produce` | no | **yes** (2.22D1) — prepare urgent/public-address messages, bind media (`active_messages.services`; see docs/ACTIVE_MESSAGES.md) |
| `active_message.control` | no | **yes** (2.22D1) — activate, Replay Now, clear, expiry, domain policy |
| `system.administer` | no | no (reserved; nothing is gated on it yet) |

**Vocabulary correction in 2.5C** (`authz.migrations.0006_correct_remote_host_
playout_capability`): 2.5A's seed migration granted the Remote Host Role the
single, bundled `playout.control` capability ("queue/seek/deck commands").
Re-auditing the real endpoints before wiring them up (per the workorder's own
instruction) found this would have been a real permission *expansion* once
`playout.control` was actually enforced at `api_engine_seek`/
`api_engine_deck_command` — `remote_dj_page`'s own docstring is explicit that
remote_dj mode "hides ... deck eject/pause, waveform click-seek" (operator-
only), while separately keeping "force-next" and "Play Now" available. 2.5C
therefore split the vocabulary: `playout.control` now means transport
control only (seek, deck pause/resume/eject — Station Administrator only,
matching today's real `GroupAccess` grant, which never included those
paths); the new `playout.queue_manage` covers queue insert, force-next, and
playlist play-now, and is what the Remote Host Role actually holds. This is
a correction to an inaccurate mapping discovered before it caused harm, not
an expansion of anyone's real access.

## Endpoint-to-capability mapping (roadmap 2.5A–2.5E)

Every mutation/control endpoint below enforces `authorize()` server-side;
none of them rely on `GroupAccess` for anything but coarse page
reachability (which remains independently required — see "The central
distinction").

| Endpoint | Capability | Notes |
|---|---|---|
| `POST /api/remote-dj/token/` (`api_remote_dj_token`) | `remote_dj.connect` | `schedule_policy="enforce"` (default); 2.17A: CSRF-enforced, and also returns the attempt's Remote Mic `control_key` (see "Remote Mic session binding") |
| `GET /remote-dj/` (`remote_dj_page`) | `remote_dj.connect` | `schedule_policy="ignore"` — reachability only, see "Safe activation" |
| `POST /api/engine/queue/set-next/` (`api_engine_set_next`) | `playout.queue_manage` | |
| `POST /api/engine/queue/insert/` (`api_engine_insert_track`) | `playout.queue_manage` | |
| `POST /api/playlists/<pk>/play-now/` (`api_playlist_play_now`) | `playout.queue_manage` | found during the 2.5C re-sweep, see below |
| `POST /api/engine/seek/` (`api_engine_seek`) | `playout.control` | |
| `POST /api/engine/deck/<slot>/` (`api_engine_deck_command`) | `playout.control` | |
| `POST /api/engine/start-next/` (`api_engine_start_next`) | `playout.start_next` | 2.23; CSRF-enforced; `remote_dj` reaches it through one exact GroupAccess path (`library.0092`) |
| `POST /api/engine/manual-mode/` (`api_engine_manual_mode`) | `playout.manual_mode` | |
| `POST /api/engine/remote-dj-gate/` (`api_engine_remote_dj_gate`) | `remote_dj.mic_gate` | 2.17A: CSRF-enforced; only the connected DJ's own browser, for its own active session — see "Remote Mic session binding" |
| `POST /api/engine/remote-dj-admin/` (`api_engine_remote_dj_admin`) | `remote_dj.emergency_mute` (`emergency_mute`, `release_mute`) or `remote_dj.force_disconnect` (`kick`) | 2.17A; explicit Role grant for ordinary users/staff, superuser break-glass; CSRF-enforced; targets the exact observed session — see "Remote DJ administrator emergency controls" |
| `POST /api/engine/mic-ptt/` (`api_engine_mic_ptt`) | `studio.mic_ptt` | operator-only in practice (no Role grants it but Station Administrator) |
| `POST /api/fx/fire/` (`api_fx_fire`) | `fx.fire` | |
| `_can_edit_voicetracks()` (5 call sites: upload/audio/save/delete + `voicetracks_page`) | `voicetrack.record` | not schedule-restricted; unchanged effective behavior |
| `POST /api/schedule/`, `DELETE /api/schedule/<pk>/` | `schedule.edit` | schedule reads remain capability-free |
| all mutation methods on `/api/rotations/...` | `rotations_playlists.edit` | rotation reads remain capability-free |
| all playlist-definition mutation methods on `/api/playlists/...` | `rotations_playlists.edit` | excludes `play-now`, which remains `playout.queue_manage` |
| `api_log_build/update/delete/reorder/item_swap` | `schedule.edit` | log reads and preview/dry-run remain capability-free |
| `POST /monitoring/api/listeners/reset-peak/`, `reset-tlh/` | `monitoring.reset_listener_counters` | Remote Host reachability does not grant reset authority |
| `POST /api/aircheck/manual/command/` | `aircheck.control`; Stop of a recording the account did not start (or of scheduled coverage) also `aircheck.stop_any` | `GET /api/aircheck/manual/status/` also requires `aircheck.control`. The recorder decides ownership itself from the signed actor and scope (docs/MANUAL_AIRCHECK.md, "Recording ownership"). The retired Legacy Aircheck `start/` and `stop/` endpoints (removed in 2.1-A) previously carried this gate. |
| `POST /api/recording/cancel/` | upcoming: `aircheck.control` + `schedule.edit`, or `aircheck.stop_any`; begun: `aircheck.stop_any` | decided under the occurrence row lock before any occurrence row is created or changed (docs/SCHEDULED_RECORDING.md) |
| `POST /api/library/upload/` (`api_library_upload`) | `library.upload` | Contributor's category-auto-pin rule applies AFTER this gate, unchanged (see "Roadmap 2.5E" below) |
| `PATCH`/`DELETE /api/tracks/<pk>/` (`api_track_detail`), general branch | `library.manage_tracks` | Contributor/remote_dj's own-upload-delete carve-out is a separate, narrower path — see below |
| `DELETE /api/tracks/<pk>/`, Contributor own-upload carve-out | `library.upload` | AND the pre-existing ownership rule (own upload, not yet `ready2air`) — capability alone never authorizes deleting a track that isn't the caller's own unreviewed upload |
| `GET /api/tracks/media-review/`, `GET`/`POST /api/tracks/<pk>/review/`, `POST /api/tracks/<pk>/playback-check/` | `library.manage_tracks` | a Contributor may `GET` the bare review state of an own upload; an upload with a review decision can no longer be deleted by its Contributor |
| `POST /api/tracks/autofill-related-artists/` (`api_track_autofill_related_artists`) | `library.manage_tracks` | replaces the prior negative "not Contributor/remote_dj" check |

`GroupAccess` reachability gaps closed alongside the capability mapping
(without either, the intended feature simply doesn't work end to end —
see "Discovered during the re-sweep" below): `remote_dj`'s seeded row now
also includes `/api/engine/queue/set-next/` (`library.migrations.
0085_remote_dj_queue_set_next_access`).

## Remote DJ trust boundary (roadmap 2.5C)

Three enforcement points, all calling the same `authorize()`:

1. **Token issuance** (`api_remote_dj_token`) — `authorize(request.user,
   "remote_dj.connect")`, default policy. Denial returns the real
   `AuthzResult.reason` in the JSON body's `error` field — deliberately
   generic/operator-facing text (e.g. "No talent assignment is currently
   in its effective window..."), never a signing key, another user's
   schedule, or other internal state. The dashboard's `rdjConnect()` now
   surfaces this text directly instead of a generic "Token failed" (see
   "UI capability awareness" below).
2. **Signaling admission** (`library.services.remote_dj_signaling.
   RemoteDJSignalingServer._handler`) — a valid token signature proves
   the token was minted at some point in the last `TOKEN_MAX_AGE_SECONDS`
   (60s); it does **not** prove the authorization that was true at mint
   time still holds. `_handler` re-fetches the User row and re-runs
   `authorize(user, "remote_dj.connect", bypass_cache=True)` before
   admitting, closing every one of: Role/capability removed after
   issuance, account disabled, assignment disabled, scheduled window
   expired between issuance and admission, or enforcement enabled in that
   same window. Denial closes the socket with a new code,
   `CLOSE_CODE_NOT_AUTHORIZED` (4003), distinct from the existing
   `CLOSE_CODE_INVALID_TOKEN` (4001, bad signature) and
   `CLOSE_CODE_SESSION_BUSY` (4002).
   - This check is a genuine cross-thread, cross-process-cache-freshness
     operation: `_handler` is a plain `async def` coroutine (the signaling
     server runs its own dedicated thread + asyncio loop, per this
     module's own docstring), and Django refuses synchronous ORM access
     from a running event loop regardless of which OS thread is running
     it — the check runs via `asgiref.sync.sync_to_async` on a throwaway
     worker thread, which explicitly closes its own DB connection before
     returning (`django.db.connections.close_all()`) since nothing else
     would ever clean it up.
3. **Active-session re-authorization** — see below.

## Active-session reauthorization (roadmap 2.5C)

`PlaybackEngine._remote_dj_authorization_tick` (`library/services/
engine.py`), registered via `GLib.timeout_add_seconds(
REMOTE_DJ_AUTHZ_TICK_SECONDS, ...)` alongside the signaling server itself
(only when `RemoteDJConfig.enabled`) — a no-op tick when no session is
active. While a session **is** active, every tick re-fetches the session's
`user_id` (threaded through from the signaling server's already-verified
token identity at `_remote_dj_session_start`, stored on `RemoteDJSession.
user_id`) and re-runs the identical `authorize(user, "remote_dj.connect",
bypass_cache=True)` — no second schedule calculator exists anywhere in
the engine.

**Cadence / maximum delay**: `REMOTE_DJ_AUTHZ_TICK_SECONDS = 5`. This is
the documented maximum delay between authorization actually becoming
invalid (scheduled effective end reached, `TalentAssignment` disabled/
deleted, Role/capability removed, account disabled, or enforcement
enabled mid-session) and the session being torn down. Because the
scheduled effective end is exclusive (2.5B's half-open interval), the
FIRST tick at or after that instant sees `authorize()` deny and retires
the session — no additional grace is layered on top of the tick cadence
itself.

**Microphone permission (2.17A correction).** While `remote_dj.connect`
stays authorized, each tick also evaluates `remote_dj.mic_gate`
independently.

If it is denied (revoked, the schedule ended) or cannot be evaluated, the
engine forces that exact session's microphone off
(`_remote_dj_force_gate_off`):
- physical gate 0 and `gate_desired=False`;
- ducking recomputed;
- Manual released only if the microphone owned it;
- an `authz` SystemEvent "Remote DJ microphone forced off".

The session stays connected for monitoring, and no recovery grace applies.

The microphone never reopens by itself:
- a recovery restores only a desired gate;
- a gate command issued at or before the forced mute is refused
  (`superseded_by_mute`);
- the owner must press ON again once authorized.

An evaluation error also forces the mic off (without tearing the session
down), and never stops the tick.

An owner OFF from a user who lost `mic_gate` is still refused at both
boundaries; the engine-owned mute is the closure. When the engine refuses
such a session-bound command as `not_authorized`, it applies the same mute
immediately.

**Timing.** The tick uses `GLib.timeout_add_seconds`, which may align
wakeups to whole seconds. Enforcement is therefore periodic: a database
change takes effect at the next tick, nominally ≤5 s, plus up to about 1 s
of alignment and any main-loop latency (measured in the 2.17A evidence).
It is not instantaneous.

**Termination** reuses the existing, unmodified `_remote_dj_session_stop()`
path verbatim: gate closes, manual-mode-from-mic folds back to Auto, slot/
signaling teardown all happen exactly as an ordinary disconnect. This is
deliberately **not** treated as a transport failure — no reconnect-grace
window (`RemoteDJConfig.reconnect_grace_seconds`, which exists for a
recoverable WebRTC transport loss, a different concept) is granted; an
authorization revocation is not recoverable by waiting.

## Audit trail (roadmap 2.5C)

Reuses `monitoring.models.SystemEvent`/`emit_event()` (`category="authz"`)
— no parallel logging subsystem. Coalesced via `emit_event`'s own existing
60-second dedupe window (keyed on user+capability+code, or
user+attempt+outcome code),
so a script hammering a denied endpoint produces one row with a rising
`repeat_count`, never a flood. Never logs credentials, signed tokens, or
unnecessary personal data — only identity (username), capability, and
outcome code.

Emitted at:

- Every `authz.evaluator.forbidden_response(result, user=..., capability_slug=...)`
  call — i.e. every denied privileged mutation/control attempt at a real
  view, including Remote DJ token denial (same code path as any other
  endpoint).
- Remote DJ signaling admission denial (`RemoteDJSignalingServer.
  _check_remote_dj_authorization`).
- Remote DJ session terminated because authorization was revoked
  (`PlaybackEngine._remote_dj_authorization_tick`).
- Scheduled enforcement enabled/disabled (`ScheduleAccessConfigAdmin.
  save_model`) — records who flipped it and to which state.

Deliberately **not** emitted for every successful periodic re-check (only
the terminating one) or any GET — avoiding log floods was an explicit
requirement, not an oversight.

## UI capability awareness (roadmap 2.5C)

Server-side enforcement is authoritative regardless of anything below —
this section is presentation only, and deliberately minimal per the
workorder's own instruction not to build an elaborate workspace/
navigation redesign in this phase:

- `dashboard.html`'s `rdjConnect()` now surfaces the real
  `AuthzResult.reason` text from a denied token response (e.g. "No
  talent assignment is currently in its effective window; 'remote_dj.
  connect' requires one.") instead of a generic "Token failed" —
  distinguishes "not permitted at all" from "outside your scheduled
  window" for the DJ without them needing to ask an operator. Falls back
  to the generic message if the response body isn't parseable JSON.
  Every other 2.5C-migrated endpoint already returns the same
  `{"error": "..."}` shape via `forbidden_response`; only the token flow
  had custom error-swallowing JS worth fixing here.
- Every control this phase migrated was already hidden/shown correctly
  by existing `mode`/`IS_REMOTE_DJ` template logic (`remote_dj_page`'s
  own docstring documents exactly which controls remote_dj mode hides) —
  no template changes were needed for those; the server-side capability
  now simply agrees with what the UI already only showed to the right
  audience.
- Not done: a live "outside your window, reconnect at 5:50 PM" indicator
  on the console before the DJ even clicks Connect. This would need the
  effective-window boundaries surfaced to the client ahead of time, which
  is a real feature but not requested by this phase's scope; left as a
  documented follow-up rather than built speculatively.

## Discovered during the 2.5C re-sweep

Re-running the roadmap 2.5 audit's search terms (literal `remote_dj`/
`Contributor` checks, `user_is_library_read_only`/`user_is_contributor`,
mutation endpoints protected only by `GroupAccess`, engine command
endpoints without a capability check) after implementation, per the
workorder's own instruction, found:

- **`api_playlist_play_now`** — same reachability-only shape as 2.5A's
  original two defects. `remote_dj`'s seeded `GroupAccess` regex
  (`^/api/playlists/\d+/play-now/$`) reached this "force the engine to
  play this playlist immediately" endpoint with zero other check.
  `remote_dj_page`'s own docstring names "Play Now" as an intended Remote
  Host feature (same evidentiary standard as the `playout.queue_manage`
  split above) — **closed**, requires `playout.queue_manage`.
- **`api_log_reorder`'s drag-to-reorder** — dashboard.html's remote_dj-
  mode UI also wires up drag-to-reorder against `/api/log/<pk>/reorder/`,
  which is NOT under `/api/engine/` and has no `GroupAccess` grant for
  `remote_dj` at all today — meaning this documented feature has never
  actually worked for a Remote Host in production, independent of
  roadmap 2.5. **Not fixed in 2.5C**: `api_log_reorder` takes an
  arbitrary `PlaylistLog` primary key (any hour, any day, not just "the
  currently active queue"), so closing this correctly needs a
  resource-scope check ("is this the currently active log") that doesn't
  exist yet — beyond a plain capability-slug swap, and outside 2.5C's
  named target list. Tracked as authorization/functionality debt below.
- No other literal `remote_dj`/`Contributor` group-name check remains
  anywhere in non-test, non-migration code. `user_is_contributor`/
  `user_is_library_read_only` remain, intentionally — see "Intentionally
  retained checks" below.

### Intentionally retained checks

- **`library.middleware.user_is_contributor`/`user_is_library_read_only`**
  and their call sites (`api_track_detail`'s own-upload-delete carve-out,
  `api_library_upload`'s category-auto-pin-to-own-username,
  `access_flags()`'s template flags) — these encode **resource-scoped**
  product rules (own upload, own category, not-yet-approved content),
  not a bare capability gate. The roadmap's own instruction is explicit
  that such rules should be preserved, not folded into a broad capability
  that would then imply unintended access to every object. Not migrated;
  not in 2.5C's named target list; 2.5A deliberately left the surrounding
  category/track READ paths these depend on untouched for the same
  reason.
- **Update Center / Web Requests config / Reports staff-only checks** —
  unchanged, proven still exclusive of any talent Role by
  `library.tests.test_authz_administrative_boundary_2_5c`.
- **`schedule.edit`/`rotations_playlists.edit`** — established in 2.5A
  and now enforced by 2.5D at the schedule, PlaylistLog, rotation, and
  playlist-definition mutation boundaries listed above.

### Remaining authorization debt

- `api_log_reorder` now has the primary `schedule.edit` boundary, but it
  still accepts an arbitrary `PlaylistLog` primary key. A future phase
  should decide whether it also needs a current-log/resource-scope rule;
  2.5D deliberately does not redesign PlaylistLog ownership.
- `api_cd_detect`/`api_cd_eject`/`api_cd_rip_start`/`api_cd_rip_status`/
  `api_cd_rip_cancel` remain outside capability authorization. They are
  physical-hardware-adjacent and no seeded non-staff Group can reach them.
  **If CD control is ever exposed to a non-staff workspace/group, add an
  independent server-side capability boundary before widening
  `GroupAccess`.**
- `api_log_reorder`'s arbitrary-`PlaylistLog`-primary-key/resource-scope
  question (noted above) remains open — a future phase should decide
  whether it needs a current-log/resource-scope rule of its own.

No other GroupAccess-only mutation surface is known. **This is the last
item on the roadmap 2.5 punch list; with 2.5E landed, roadmap 2.5's
authorization scope is frozen.** Any future feature work must preserve
the central invariant this whole roadmap item exists to establish:
**adding `GroupAccess` reachability must never, by itself, authorize a
state-changing operation.** A new endpoint needs its own `authorize()`
call (or an independent staff/superuser check) before it is wired into
any URL a non-staff Group can reach — GroupAccess is reachability, never
authority.

## Roadmap 2.5E — final library authorization closeout

The 2.5D final mutation audit (previous section) found three pre-existing
library write surfaces outside its finite punch list that did not yet fit
the A/B/C/D taxonomy. All three are now closed:

- **`api_library_upload`** now requires `library.upload` before doing
  anything else. Contributor and Station Administrator already held it
  (`authz.0002`/`0007`); Remote Host does not have it and was never
  intended to upload. The pre-existing Contributor category-auto-pin rule
  (posted `category_id` is ignored/overridden to the Contributor's own
  username-matched Category) is a **resource** restriction layered on
  top of this capability, unchanged — it still runs after the gate, not
  instead of it.
- **`api_track_detail`**'s general (non-Contributor/non-remote_dj) branch
  now requires `library.manage_tracks` before any `PATCH`/`DELETE`. Reads
  are untouched. The Contributor own-upload-delete carve-out is handled
  as a **separate** path: it requires `library.upload` (the capability
  that already governs everything a Contributor may do to material they
  personally uploaded) **AND** the pre-existing ownership rule (own
  upload, not yet `ready2air`) — capability possession alone still never
  authorizes deleting a track that isn't the caller's own unreviewed
  upload, and the ownership rule alone still never authorizes it without
  the capability either. `library.manage_tracks` was deliberately **not**
  granted to Contributor for this: the seeded vocabulary has no
  narrower "manage only my own uploads" slug, and using the broad
  track-management capability here would have overgranted Contributor
  authority over every track in the library for an unrelated reason. This
  is the "A" resolution the workorder asked for — the existing, narrower
  `library.upload` capability already covers this scenario — not a new
  capability and not a design defect.
- **`api_track_autofill_related_artists`** now calls
  `authorize(request.user, "library.manage_tracks")` instead of the
  negative `user_is_library_read_only(...)` check. Behaviorally identical
  for Contributor and remote_dj (neither holds `library.manage_tracks`,
  so both remain blocked exactly as before); the difference is that
  authority is now a positive grant, not "not a member of these two
  specific groups." No object/ownership rule applies — this is a bulk
  operation over a filtered queryset, not scoped to one owned track.

Tests: `library.tests.test_authz_library_closeout_2_5e` (21 tests) —
unauthenticated/reachable-but-uncapable/capable/staff/superuser for each
of the three endpoints, plus explicit proofs that the Contributor
category-pin and own-upload-delete resource rules survive unchanged and
that capability possession never bypasses them.

Repeating the final mutation audit after these three fixes found no
further unexplained `GroupAccess`-only mutation surface — see the
"Remaining authorization debt" section above for the complete, now-final
list of accepted debt (CD controls, `api_log_reorder`'s resource scope).

## Security defects closed in 2.5A

Both were reachable purely because a group's `GroupAccess` prefix,
granted for an unrelated reason, happened to also reach a mutating
endpoint with no other check at all:

1. **`monitoring/views.py::api_restart_check`** — restarts a real
   systemd unit through the root-owned protected update broker.
   Previously reachable by any `remote_dj` account (their seeded
   `GroupAccess` row includes `/monitoring/`, granted for dashboard
   viewing). Now requires `monitoring.restart_service`.
2. **`library/views.py::api_category_detail`** (PATCH/DELETE) and
   **`api_category_list`** (POST) — category mutation/deletion.
   Previously reachable by any `Contributor` account (their seeded
   `GroupAccess` row includes `/api/categories/`, granted only so the
   upload page's category dropdown could read the list). Reads (GET on
   both endpoints) are untouched. Now requires `library.manage_categories`.
3. **A cluster of track-mutation endpoints**, found while closing (2) —
   same shape, same `/api/tracks/` prefix already granted to *both*
   `Contributor` and `remote_dj`: `api_track_bulk` (including its bulk
   "delete" action), `api_track_reanalyze`, `api_track_write_metadata`,
   `api_track_repick_cue_points`, and the three blocked-slot toggle
   endpoints. Now requires `library.manage_tracks`.

## Seeded Roles (migrations `authz.0002`, corrected by `authz.0006` and `authz.0007`; extended by `authz.0008` through `authz.0011`)

| Role | Bound Group | Capabilities |
|---|---|---|
| Contributor | `Contributor` | `library.view`, `library.upload` |
| Remote Host | `remote_dj` | `library.view`, `voicetrack.record`, `remote_dj.connect`, `playout.queue_manage`, `playout.start_next`, `playout.manual_mode`, `remote_dj.mic_gate`, `fx.fire` |
| Station Administrator | *(none — not auto-bound to anything)* | every capability in the vocabulary |

`Remote Host` holds `playout.queue_manage`, not `playout.control` — see
the "Capability vocabulary" section's correction note.

`authz.0007` repairs 2.5C's omission of `playout.queue_manage` from
Station Administrator and grants that Role both new 2.5D capabilities,
`monitoring.reset_listener_counters` and `aircheck.control`. Remote Host
receives neither new administrative capability. The resulting Station
Administrator seed contains the complete capability vocabulary.

`authz.0008` (iPortal Phase D1) adds `active_message.produce` and
`active_message.control` to Station Administrator only; Remote Host and
Contributor receive neither.

`authz.0010` (roadmap 2.17A) adds `remote_dj.emergency_mute` and
`remote_dj.force_disconnect`, not schedule-restricted, to the seeded Station
Administrator Role. Remote Host and Contributor receive neither, no
`GroupRole` or user membership is created, and no GroupAccess path is added.
A station may instead grant either capability independently to a custom Role.

`authz.0011` (2.1-B Release D corrections) adds `aircheck.stop_any`, not
schedule-restricted, to the seeded Station Administrator Role only, in the
same shape as 0010. It is in `STAFF_ROLE_REQUIRED_CAPABILITIES`, so ordinary
staff need a Group-bound Role; superusers keep break-glass authority. No
GroupRole, membership or GroupAccess path is created, and `schedule.edit`,
Remote Host and microphone authority do not imply it. Remote DJ Aircheck
access is a station configuration step (docs/MANUAL_AIRCHECK.md, "Remote DJ
Aircheck access").

`authz.0009` (roadmap 2.23) adds the schedule-restricted
`playout.start_next` to Station Administrator and Remote Host; Contributor
receives nothing. It deliberately does not imply `playout.control`: a Remote
Host can Start Next but still cannot Eject, Pause/Resume or seek a deck.
`library.0092` adds the single exact path `/api/engine/start-next/` to the
`remote_dj` GroupAccess row. (An earlier, unimplemented Remote DJ
gate-binding design draft also proposed an `authz.0009`; any future
migration from that work must be numbered after, and depend on, this one.)

The seed migration only binds `GroupRole` rows for `Contributor` and
`remote_dj` because those are the only groups with real, existing
effective behavior to preserve. `Station Administrator` exists as a Role
an operator can bind to a Group of their own choosing (e.g. a future
"Station Managers" Group) — it is deliberately not auto-bound to anything.
In particular, neither the Role name nor `is_staff=True` creates a
`GroupRole` or Group membership. A superuser must perform the deliberate
bootstrap below before an ordinary staff account receives either Remote DJ
emergency capability.

## Admin

`Role` and `Capability` have their own admin pages
(`authz.admin.RoleAdmin`, `CapabilityAdmin`); `RoleCapability` is managed
only as an inline on the `Role` change page. `GroupRoleInline` is
attached to the existing customized `auth.Group` admin
(`library.admin.GroupAdminWithAccess`), right alongside the pre-existing
`GroupAccessInline` — an operator editing a Group sees both "where can
this group go" (`GroupAccess`) and "what can this group do" (`GroupRole`
→ `Role` → capabilities) on the same page, as two clearly separate
inlines/models, never merged into one row.

**Remote DJ emergency bootstrap (2.17A).** Sign in as a superuser, then:

1. Under **Config → Capabilities**, inspect `remote_dj.emergency_mute` and
   `remote_dj.force_disconnect`.
2. Under **Config → Roles**, edit Station Administrator or create a narrower
   custom Role. Add only the required capability or capabilities in the Role
   Capability inline; either grant can be removed independently.
3. Under **Authentication and Authorization → Groups**, create or edit the
   designated operator Group and select that Role in the Group Role inline.
   Configure Group Access separately if a nonstaff operator must reach the
   Console; staff already has page reachability, but not emergency authority.
4. On each designated user's Admin page, add or remove that Group in the
   **Groups** field. Reload the Console to refresh rendered controls.

Only a superuser or an administrator holding Django's corresponding model
permissions for Roles/Role Capabilities, Groups/Group Roles, and Users may
perform these steps. Merely having `is_staff=True` admits a user to Django
Admin but does not supply those model permissions, so an unprivileged staff
user cannot self-grant. Because model-change signals cannot invalidate the
other Gunicorn workers' process-local caches, `authorize()` always re-reads
Role assignments for these two emergency capabilities. The separate engine
process also requests a fresh lookup at execution. Grants and revocations
therefore require neither a web-worker nor engine restart, and a queued command
whose grant was subsequently revoked is refused.

**Roadmap 2.5B**: `authz.admin.TalentAssignmentInline` is attached to the
existing customized User admin (`library.admin.InviteCapableUserAdmin`)
— an operator looking at a talent account sees/edits that person's show
windows directly on the same page as their Group memberships, without
the inline ever implying an assignment grants anything by itself.
`TalentAssignmentAdmin` also exists standalone (`Role`/`Capability`-style
list+search) for station-wide schedule management without opening each
user individually. `ScheduleAccessConfigAdmin` follows the same singleton
pattern as `library.admin.StationTimeConfigAdmin`: add is blocked once
the one row exists, delete is blocked entirely, and the changelist
redirects straight to that row's own change page.

**Roadmap 2.5C**: `ScheduleAccessConfigAdmin` gained the
`scheduled_enforcement_enabled` field plus `ScheduleAccessConfigForm`'s
activation-safety validation (see "Safe activation" above) and a
`save_model` audit hook that records an `authz` `SystemEvent` whenever
the field actually changes value.

**Roadmap 2.5D**: activation validation now requires at least one active
assignment row for every affected active non-staff/non-superuser account;
inactive-only rows block activation, while an active future specific-date
or recurring assignment is sufficient.

## Remote Mic session binding (roadmap 2.17A)

Holding `remote_dj.mic_gate` is necessary but not sufficient to open or close
a Remote DJ microphone. Every user request to `POST /api/engine/remote-dj-gate/`
must be bound to the caller's own active Remote DJ session
(`library/services/remote_dj_gate_identity.py`). The body is exactly:

| Field | Meaning |
|---|---|
| `active` | JSON boolean: the requested gate state |
| `attempt_id` | the connection attempt being controlled |
| `control_key` | the attempt's control credential: an HMAC of (user, attempt) under `SECRET_KEY`, returned only by the `api_remote_dj_token` response that minted the attempt |
| `sequence` | the browser's per-attempt press counter, reused on an HTTP retry |
| `engine_instance` | the engine run (`state_revision.instance`) the browser saw |

**Enforcement.** The check runs at two boundaries:
- **Django**, before queueing:
  - the strict schema;
  - the control key for (caller, attempt);
  - fresh engine state, no older than 10 s;
  - the same engine run;
  - the attempt and its user being the engine's active Remote DJ owner.
- **The engine**, immediately before `gate_desired`, the physical gate,
  ducking or Manual ownership changes:
  - the same engine run;
  - a command no older than 5 s;
  - the live session's own attempt and user;
  - a proof (an HMAC of the whole command under the control key; the key
    itself is never queued);
  - a newer `sequence`;
  - `remote_dj.mic_gate` re-evaluated with the real schedule policy.

Opening and closing are refused alike: a stale OFF would mute the next DJ. A
refusal changes nothing.

**What is not a credential.** The attempt id and the status `browser_key` are
not secrets. The control key is never logged, published in status or events,
queued, or stored by the browser.

**Staff.** There is no staff bypass: a Station Administrator gates only a
session they own.

**Internal fail-safe muting is unchanged.** Recovery, session stop,
authorization revocation and shutdown do not use this path.

## Remote DJ administrator emergency controls (roadmap 2.17A)

`POST /api/engine/remote-dj-admin/` (`library/services/remote_dj_admin_identity.py`).
Body: `action`, `target_session`, `engine_instance`, `client_request_id`, and
optionally `reason`.

| Action | Capability | Effect |
|---|---|---|
| `emergency_mute` | `remote_dj.emergency_mute` | Physical gate 0, `gate_desired=False`, ducking recomputed, mic-owned Manual released (operator Manual and Studio Mic preserved), and a session-scoped **latch**. While latched, the owner's ON is refused (`emergency_muted`); the latch survives a same-session network recovery and ends with the session. |
| `release_mute` | `remote_dj.emergency_mute` | Lifts the latch only. The mic stays OFF; owner commands issued while latched cannot apply; the owner must press ON again. |
| `kick` | `remote_dj.force_disconnect` | Silences the mic first, notifies the DJ's browser, then ends the session through the normal teardown: signaling retired, slot released, late callbacks attempt-guarded. A Kick is not a ban — revoke access to prevent reconnection. |

**Targeting.** `target_session` is the status owner block's `browser_key`
(`sha256(attempt_id)[:32]`), i.e. the session the administrator saw:
- Django refuses `stale_target` unless fresh engine state shows exactly that
  session live on the same engine run.
- It then queues the exact attempt and user, signed with the server
  `SECRET_KEY` over every field, including the literal command type and
  action.
- The engine re-verifies before acting:
  - the signature;
  - single execution per `request_id`;
  - the engine run;
  - freshness (5 s);
  - the exact attempt and user;
  - the administrator's capability.

A delayed action for one attempt never affects another, even the same user's.
No action can open a microphone.

**Audit.** Every accepted, executed, refused and stale-target outcome is an
`authz` SystemEvent. The newest outcome is shown only to administrators
(`remote_dj_admin_result`).

**Staff.** Superusers retain unconditional break-glass authority. Ordinary
staff must hold each emergency capability through a Group-bound Role; Mute and
Release share `remote_dj.emergency_mute`, while Kick independently requires
`remote_dj.force_disconnect`. Nonstaff users may also receive either Role
grant, subject to existing `GroupAccess` page reachability. Ordinary
`remote_dj.mic_gate` remains owner-bound for everyone.

The old unbound `remote_dj_disconnect` engine command (it had no producer) is
removed.

