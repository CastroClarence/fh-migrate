# fh-migrate

Copies FireHydrant configuration from one organization to another: teams, on-call schedules,
escalation policies, signal rules, runbooks and the service catalog. It drives
[`fhcli`](https://github.com/freshworks-oss/fhcli) and uses only the Python standard library.

It's a **one-way, create-only copy**. It never updates or deletes anything in the target. Read
[Safety and approval](#safety-and-approval) and [Limitations](#limitations) before running it
against a customer org.

- [Requirements](#requirements)
- [Usage](#usage)
- [What it copies](#what-it-copies)
- [How it works](#how-it-works)
- [Safety and approval](#safety-and-approval)
- [Limitations](#limitations)
- [API behavior that differs from the spec](#api-behavior-that-differs-from-the-spec)
- [Testing](#testing)
- [Using it from an AI agent](#using-it-from-an-ai-agent)
- [Roadmap](#roadmap)
- [Repository hygiene](#repository-hygiene)

## Requirements

| | |
|---|---|
| Python | 3.9+ intended, with no third-party packages. Tests pass on **3.12 and 3.13**; older versions are untested. |
| fhcli | **v0.1.0** tested. Install a release binary from [freshworks-oss/fhcli releases](https://github.com/freshworks-oss/fhcli/releases) and check it against `checksums.txt`. The tool looks for `fhcli` on `PATH`, then `~/.local/bin/fhcli`; set `FHCLI=/path/to/fhcli` to override. |
| Tokens | One API token per org (bot tokens recommended). **The minimum role needed hasn't been established yet.** The live tests used tokens that could read and write all the resources listed below. |

## Usage

Credentials come from the environment, never from command-line arguments. Keep them in a file
that only you can read rather than in your shell history:

```bash
cat ~/.config/fh-migrate/tokens.env
# export FH_SOURCE_TOKEN=fhb-...
# export FH_TARGET_TOKEN=fhb-...
# export FH_SOURCE_HOST=https://api.eu.firehydrant.io   # only for non-US regions
# export FH_TARGET_HOST=...
```

```bash
set -a; . ~/.config/fh-migrate/tokens.env; set +a
```

**1. Export** the source org into a bundle directory. This only reads.

```bash
python3 fh_migrate.py export --bundle ./acme-bundle
```

**2. Dry run** against the target. This reads the target and writes nothing to it.

```bash
python3 fh_migrate.py import --bundle ./acme-bundle
```

It produces `report-dry-run.md`, plus `plan/NNNN_<kind>.json` containing the exact request body
for each create. Read the report's "Needs attention" section.

**3. Apply.**

```bash
python3 fh_migrate.py import --bundle ./acme-bundle --apply
```

It produces `report.md`, `state.json` and `created.json`. If it fails partway, fix the cause and run
the same command again: everything already created is recognized and skipped.

**4. Undo, if needed.**

```bash
python3 fh_migrate.py undo --bundle ./acme-bundle            # dry run: lists what would be deleted
python3 fh_migrate.py undo --bundle ./acme-bundle --apply    # deletes it
```

Deletes only the objects that imports into this bundle **created**, newest first, as recorded in
`created.json`. Objects the import found already in the target (`exists`) are never touched. It
refuses if `FH_TARGET_TOKEN` belongs to a different org than the one the objects were created in.
Teams are archived, not deleted (that's how the API works). Overrides go with their schedule, and
policy hand-offs with their policy. Afterwards the deleted IDs are removed from `state.json` and
`created.json`, so a new import creates everything again. Imports made before `created.json`
existed can't be undone this way.

### Flags (all commands)

| Flag | Effect |
|---|---|
| `--json` | Print one JSON object on stdout and send progress to stderr. Import: `ok`, `mode`, `source`, `target`, `counts`, `by_kind`, `actions`, `warnings`, `report`. Undo: `planned`, `deleted`, `already_gone`, `failed`. Export: `counts` per file. On failure: `{"ok": false, "error": …}` and exit code 1. |

### Flags (`export`)

| Flag | Effect |
|---|---|
| `--override-days N` | Copy schedule overrides starting up to N days after export. Default 365. The API accepts any window length; overrides beyond it are not exported. |

### Flags (`import`)

| Flag | Effect |
|---|---|
| `--apply` | Write to the target. Without it, the run is a dry run. |
| `--only a,b` | Run only these sections: `incident_settings`, `catalog`, `teams`, `webhook_targets`, `schedules`, `escalation_policies`, `signal_rules`, `runbooks`. User, incident-role and incident-type matching always run, so `--only teams` keeps members' default incident roles when the target has a role with the same name. Sections that others depend on (for example teams, before schedules) must already be in `state.json` or the target. |
| `--list-missing-users` | Write `users-to-invite.txt` (one email per line) and a "Users to invite" report section listing every source user missing in the target and where they're used (teams, rotations, policy steps, runbook settings). **Nothing is sent.** Invite them in the target org, and once they're members, run the same import again to add them everywhere. `--invite-missing` is the old name and does the same thing; it no longer sends invitations (see [API behavior that differs from the spec](#api-behavior-that-differs-from-the-spec)). `--json` always includes `missing_users`. |
| `--keep-slack` | Link a team's Slack channel using the source's Slack channel ID. Use it only when both orgs are connected to the **same** Slack workspace. |
| `--no-overrides` | Don't copy upcoming schedule overrides. |
| `--include-externally-managed` | Also create services and functionalities that an integration manages, such as ServiceNow or GitHub (they have `external_resources` in the source). They're created as plain copies without the integration link. **By default they're skipped**, and an entry with the same name already in the target is reused. See [Integration-managed catalogs](#integration-managed-catalogs-servicenow-and-others). |
| `--allow-same-org` | Turn off the check that refuses to run when source and target are the same org. Meant for testing only. |

### Bundle layout

| File | Contents |
|---|---|
| `manifest.json` | Export time, source org name and ID, shift window |
| `users.json`, `teams.json`, `schedules.json`, `escalation_policies.json`, `signal_rules.json`, `runbooks.json`, … | Raw API responses from the source org. Per-team resources are keyed by source team ID. |
| `runbook_actions.json` | The source org's available runbook actions, used to match runbook steps |
| `state.json` | Source ID → target ID map. Written during `--apply`. |
| `created.json` | The target org and every object an `--apply` created (kind, ID, parent team, label), in order. `undo` uses it. |
| `report.md` / `report-dry-run.md` | Every action, plus a "Needs attention" list |
| `plan/` | Request bodies from the last dry run |

**The bundle is sensitive.** See [Safety and approval](#safety-and-approval).

## What it copies

| Section | Objects and fields | Existing object detected by |
|---|---|---|
| (always) | **Users** are matched by email, ignoring case. They're never created. `deleted-…@firehydrant.io` accounts are skipped. | email |
| (always) | **Incident roles** are matched by name, ignoring case, so team members keep their default role. They're only created by the `incident_settings` section. A member whose role isn't in the target is added without it, and a warning is reported. | name |
| (always) | **Incident types** are matched by name, so signal rules keep their incident type. They're never created. | name |
| `incident_settings` | Severities (slug, description, position, color), priorities (slug, description, default), incident roles (name, summary, description), lifecycle milestones (name, description, slug, phase, position, timestamp-on-create setting). Leave it out of `--only` to keep the target's own settings untouched. | slug / name, whole org; milestones by slug |
| `catalog` | Environments (name, description) | name, whole org |
| `teams` | Name, description, members, each member's default incident role | name, whole org |
| `catalog` | Functionalities and services: owner team, responding teams, the links between services, functionalities and environments, labels, tier, links. Created after teams. | name, whole org |
| `webhook_targets` | Signals webhook targets (name, URL, description) | name, whole org |
| `schedules` | Schedules and every rotation: strategy, restrictions, time zone, color, Slack-notification settings, member order. Also upcoming overrides: those starting within 365 days of export by default (`export --override-days N`). | name, within the team |
| `escalation_policies` | Steps (user, schedule, team and webhook targets; timeout; round-robin distribution; priorities), repetitions, default flag, per-priority repetitions, hand-off to a team or to another policy | name, within the team |
| `signal_rules` | Expression, target, incident type, notification priority override, incident condition, deduplication expiry | name, within the team |
| `runbooks` | Name, type, summary, description, owner team, attachment rule, steps with full step settings, automatic/repeat/delay options and step conditions | name, whole org |

**Incident types** are matched by name only and never created. A signal rule whose incident type
isn't in the target is created without that link, and the run reports it.

## How it works

### Execution

- Each API call is one `fhcli api <area> <operation>` subprocess. Request bodies go to its
  stdin (`--data -`), and its JSON output is parsed.
- The token goes into the subprocess through `FIREHYDRANT_API_TOKEN` in its environment, so it
  never shows in `ps`. `FH_API_KEY`, `FH_API_HOST` and `FH_CONFIG_FILE` from your shell are
  removed, so an existing setup can't redirect a call to the wrong org. Any token passed this way
  overrides a stored `fhcli login`.
- List calls are paged 100 at a time until the API's `pagination.next` runs out.
- Calls run **one at a time**. That's fine for hundreds of objects and slow for thousands.

### Import order

Each step needs IDs created by the steps before it:

1. **Users, incident roles and incident types:** build the email → target user map, and match roles and types by name
2. **Incident settings:** severities, priorities, incident roles, then milestones (phases matched by type)
3. **Catalog, part 1:** environments
4. **Teams**, including memberships and incident roles
5. **Catalog, part 2:** functionalities and services, which reference teams
6. **Signals webhook targets**
7. **Schedules**, then map rotations by name, then copy overrides
8. **Escalation policies**, created **without** hand-offs
9. **Hand-offs**, set in a second pass, because a hand-off can point at a policy that isn't created yet
10. **Signal rules**, which target policies, schedules, users and webhooks
11. **Runbooks**, matching each step's action by `(integration slug, action slug)`, then read back to check the steps were stored

### ID remapping

- **Structured references** (owner, member, target, `action_id`, …) are looked up in the ID map.
  An unmapped reference is **dropped** and reported, never sent with the source ID.
- **IDs inside free text** are replaced with a UUID regex: signal rule CEL expressions, runbook
  attachment rules (JSON logic) and runbook step settings. A UUID with no match is **left as it
  is** and reported as "unmapped ID". These are usually integration-side IDs such as Jira
  projects or Teams channels.

### Schedule alignment

Each rotation's `start_time` is the start of the shift that's on call when you **export**, and
that person goes first in the member list. After the move, the same person is on call and
hand-offs keep the same order and times. A member missing in the target becomes an unassigned
slot (`create_unassigned_shifts`), so later shifts don't move. If no current shift is found, the
rotation starts at import time and a warning is reported. Overrides that have already started
are copied from import time onward.

### Integration-managed catalogs (ServiceNow and others)

Some services and functionalities in the source are linked to an integration, such as
ServiceNow or GitHub. The source export shows this as `external_resources` (connection type,
the record's `remote_id`). The tool never copies that link.

**By default** the tool doesn't create these entries:

- if the target already has an entry with the same name (ignoring case), it's **reused** as-is,
  and runbooks, rules and other services point at it. FireHydrant-side settings from the source
  (owner team, responding teams, tier, labels, links to functionalities and environments)
  **aren't applied**, because the tool never updates existing objects.
- otherwise it's **skipped**: it isn't created, references to it are dropped or left unmapped,
  and it's listed in the report. If an entry with that name appears in the target later, running
  the import again reuses it, and nothing else is recreated.

**With `--include-externally-managed`** the tool also creates them, as plain services without the
integration link, with their source settings.

**Not tested:** how FireHydrant integrations behave around migrated entries. That includes
whether a catalog import in the target keeps reused entries up to date, adopts or duplicates
entries created by this tool, or behaves differently depending on whether it runs before or
after the migration. Check this with the integration in a sandbox before relying on either mode
for a customer.

## Safety and approval

**What protects you**

- Import is a **dry run unless `--apply`** is given. Export never writes.
- The tool **refuses** to run when source and target are the same org (by organization ID).
- Import **never updates or deletes** an existing object. The only update call it makes is to set
  the hand-off on a policy it created in the same run.
- `undo` deletes only objects listed in `created.json`, is a dry run unless `--apply`, and refuses
  to run against a different org than the one they were created in.
- It never sends source IDs for structured references. Unmapped ones are dropped and reported.

**What doesn't**

- `--apply` is **all-or-nothing approval**. It doesn't stop to confirm anything, including
  [adding objects into an existing team](#name-matching).
- **Undo is not a full rollback.** It deletes what was created, but teams stay archived, and
  anything a person changed in the target after the import is deleted along with it.
- **Secrets are copied.** Runbook step settings can contain secrets, such as the `hmac_secret`
  of a "Send a webhook" step. They're written to the bundle on disk **and** created in the target.

**Handling the bundle:** it contains user emails, org structure, org IDs and possibly secrets.
Keep it in a private directory (`chmod 700`), never commit or attach it, and delete it when the
migration is done. Rotate tokens after use.

## Limitations

### Name matching

Whether an object "already exists" is decided only by its **name** (slug for severities and
priorities), ignoring case, within the scope shown in [What it copies](#what-it-copies).
`state.json` isn't used for this check. This has four consequences:

1. **An unrelated object with the same name is reused, not replaced.** The source version isn't
   copied, and new objects are linked to the target's version. Example from the live test: the
   target already had a runbook named "Default", so the source's 4-step "Default" runbook wasn't
   copied.
2. **Objects are added into existing teams with no confirmation.** If the target already has a
   team named "SRE", its settings and members stay as they are, but the source's SRE schedules,
   policies and rules are created inside it, even if it's a different group of people.
3. **Names that differ only by case collide.** On a re-run, "Primary" and "primary" both map to
   one target object, so references can point at the wrong one.
4. **Renaming creates duplicates.** Rename an object in either org and re-run: a second copy is
   created, and the old one is orphaned.

To bring a source change into an object that already exists, delete the target copy and run again.

### Not possible through the API (manual work)

- **Users** can't be created or invited through the API (see the `invite_emails` row in
  [API behavior that differs from the spec](#api-behavior-that-differs-from-the-spec)). Missing users
  are left out of teams, become unassigned slots in rotations, and are dropped from policy steps. A
  step with no targets left is dropped. Workflow: run the dry run with `--list-missing-users`,
  invite those users in the target org, and once they're members run the import (again). It's
  create-only and idempotent, so a re-run fills in their team, rotation and policy spots.
- **Integrations** (Slack, Microsoft Teams, Jira, PagerDuty, ServiceNow, Zoom, Freshservice, …)
  must be reconnected in the target. Runbook steps whose integration action isn't available
  there are dropped and listed.
- **Slack and Microsoft Teams channel targets** in policies are dropped, because the API rejects
  channel IDs from another org. Team Slack channels are only linked with `--keep-slack`.
- **Policies without steps** can't be created. Policies with no steps in the source, or none left
  after dropping, are skipped and reported.
- **Integration-specific IDs in step settings** are copied unchanged and reported as "unmapped
  ID". Re-pick them in the UI.
- **Secrets the API doesn't return:** webhook signing keys, Signals ingest URLs and event-source
  keys. These are new in the target.
- **History:** past shifts, incidents, retrospectives, alerts and audit logs.

### Not implemented (possible through the API)

- Creating incident types (they're only matched by name)
- Status pages, workflows, custom fields, the severity matrix, checklist and retrospective
  templates, call routes, notification policies, alert grouping, email targets, heartbeats, team
  support hours, ticketing settings, SCIM groups and webhooks (other than Signals webhook targets)
- Overrides starting further ahead than `--override-days` (default 365)
- Lifecycle phases (built in, matched by type; a custom phase missing from the target skips its milestones)
- A milestone's "required before milestone X" rule: the API doesn't return it when listing
- Settings of milestones that already exist (matched by slug, never updated; a differing timestamp setting is reported)

### Behavior to be aware of

- **One-way, one-shot.** There's no sync. Export again to pick up source changes, and remember
  that existing objects won't be updated.
- **Schedules are aligned to export time.** A long gap between export and import can shift
  hand-offs. Export again just before importing.
- **Rotations with no members** in the source are created empty.
- **Runbook action matching** depends on both orgs offering the same integration and action slugs.
- **Integration-managed services** (ServiceNow, GitHub, …) are skipped by default, or reused if
  one with the same name is already in the target. Their FireHydrant-side settings (owner,
  teams, tier) aren't carried over. `--include-externally-managed` copies them instead, without
  the integration link. How integrations treat either result hasn't been tested (see
  [Integration-managed catalogs](#integration-managed-catalogs-servicenow-and-others)).

## API behavior that differs from the spec

These were found in live runs against fhcli v0.1.0's bundled OpenAPI spec. Keep them in mind
when changing the code.

| Behavior | Spec says | API actually does | How the code handles it |
|---|---|---|---|
| Runbook step settings | `config` isn't in the create/update body | Accepts and stores `config` | Sends it, then reads the runbook back to confirm |
| `invite_emails` on team create | Invites people to the org and adds them to the team; an email with a pending invitation gets the team added to it | `POST /v1/teams` with `invite_emails` returned **404** "record not found" for a user not in the org, and **400** "already been invited" / "already associated with a member" for one who had just been invited. Tested with a bot token, in an org linked to a Freshworks account org where invited users join immediately, so the pending-invitation case couldn't be tested. | Never sends `invite_emails`; `--list-missing-users` lists who to invite by hand. |
| Schedule read window | Shifts and overrides for the requested window | Overrides: any window length (tested to 2 years). Generated shifts stop at about 180 days, with no error. | Only overrides use the long window; shifts are used just to find who is on call now. |
| Policy hand-off on read | — | Nested: `{"id": …, "target": {"type", "id", …}}` | Reads `target`. It writes the flat `target_type`/`target_id` form. |
| Unassigned rotation slot | — | The member reads back as `null` | Treated as an unassigned slot |
| Channel targets | Accepted target types | Channel IDs from another org are rejected ("was not found") | Dropped and reported |
| Policy steps | Optional | "steps must be present" | Policies with no steps are skipped |
| Severities and priorities | — | Keyed by `slug`, with no `id` | Uses `slug` as the ID |

## Testing

```bash
python3 -m unittest discover -s tests -v
```

The tests run in about 9 seconds and need no tokens.

`tests/mock_fhcli.py` stands in for `fhcli`. Each token is a fake org stored as JSON, pages are
capped at 2 items to exercise pagination, and responses use the live shapes from the table above.
`tests/test_migrate.py` runs export → dry run → apply → re-run and checks:

- the dry run writes nothing
- users match by email, ignoring case
- ID remapping is correct everywhere, including CEL expressions, JSON logic and step settings
- rotation order is kept, including a `null` member
- only future overrides are copied
- policy targets and hand-offs point at the right objects
- runbook steps for a missing integration are dropped
- a re-run creates nothing
- by default, a managed service missing from the target is skipped, and one the integration
  already imported (matched ignoring case) is reused without being duplicated, with a signal
  rule's expression pointing at it; with `--include-externally-managed`, the missing one is
  created as a plain copy
- milestones are created in the matching phase at their source position, existing ones are reused, and a re-run creates nothing
- `undo` deletes only what imports created, back to the target's starting state; dry run first; refuses another org
- `--json` prints one parseable summary for export, import and undo, including on failure
- `incident_settings` is separate from `catalog`: either can run without touching the other's objects
- `--list-missing-users` (and the old `--invite-missing`) lists missing users with where they're used and never sends `invite_emails`, which the mock rejects with 404 like the live API
- `--override-days` limits which overrides are exported (the mock filters overrides by window, like the API)
- `--only teams` keeps a member's default incident role by name match, warns about a role missing
  from the target, and creates no roles or catalog entries
- it refuses when source and target are the same org, or a token is missing

**Live runs (December 10, 2026):** a real org was copied to a separate sandbox org, then read back
and compared:

- 4 teams, 49 catalog entries, 3 schedules with overrides, 3 policies, 1 signal rule, 9 runbooks
- **Teams:** memberships match.
- **Rotations:** members, strategy and time zone match; the same person is on call; shift times
  and order are identical, including a rotation with one member missing in the target, whose
  turns became unassigned slots.
- **Overrides:** all upcoming overrides were copied.
- **Policies:**
  - schedule targets work, including a schedule owned by another team
  - hand-offs to a team and to another team's policy are set
  - a step whose only user is missing is dropped and the other steps kept
- **Runbooks:** all steps were stored, with settings identical value for value.
- **Re-runs:** created nothing new.

The eight behaviors in the previous section were found during these runs. Not yet tested live:
orgs with thousands of objects, non-US regions, `--keep-slack`, and the
skipping of integration-managed catalog entries (only a dry run on the live source data). The live
runs above used the earlier default, which created those entries as plain copies.

Milestones were verified live with `--only incident_settings --apply`: the custom milestone was created
in the matching phase with the same name, slug, position and timestamp setting (an empty description
becomes the name, since the API requires one); a re-run reported it as existing.

`undo` and `--json` were verified live on that milestone (created, then undone; the phase was back
to its original order). The delete calls `undo` uses for teams, schedules, policies, signal rules,
runbooks, services and functionalities are the ones used to clean the sandbox by hand after each
live run. Deleting severities, priorities, incident roles, environments and webhook targets is
tested only against the mock.

## Using it from an AI agent

The tool works under an agent such as Claude Code: it's non-interactive, dry runs are safe to
repeat, it exits non-zero on failure, re-running resumes, and `--json` gives one machine-readable
summary per command (progress goes to stderr). Rules for agent use:

- **Tokens never go into the conversation.** Load them from a file only you can read, or from a
  secrets manager.
- **A person approves `--apply`.** The agent runs the dry run, summarizes "Needs attention" and
  the plan, and waits for a go-ahead. Apply has no confirmation of its own.
- **A person approves `undo --apply`** after seeing the `undo` dry run. Deleting anything else
  in the target needs a separate, explicit approval for each object.
- Parse `--json` output rather than the human-readable text.

## Roadmap

These are known gaps, roughly in priority order:

1. **Guard for merging into existing teams.** The dry run would list existing teams that would
   receive new objects, and apply would refuse without `--merge-into-existing`.
2. **Match by stored ID first**, using `state.json` before falling back to names, so renames don't
   duplicate. Also flag name matches whose content differs.
3. **`--update-existing`** to patch existing objects instead of skipping them.
4. **More resources:** incident types, custom fields, the severity matrix, templates,
   notification policies, call routes.
5. **A Claude Code skill** that packages the export → dry run → review → apply → verify workflow.
6. **Speed:** parallel reads during export.

## Repository hygiene

- The `.gitignore` excludes bundles, `state.json`, `created.json`, reports, `plan/`, `*.env` and `__pycache__/`.
  **Never commit a bundle**, even from a sandbox: it holds real emails and can hold secrets.
- Don't add a copy of fhcli to the repo. Use the upstream releases.
