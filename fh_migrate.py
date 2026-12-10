#!/usr/bin/env python3
"""Copy FireHydrant configuration from one organization to another using fhcli.

    fh_migrate.py export --bundle DIR             read the source org into DIR
    fh_migrate.py import --bundle DIR             dry run: show what would change in the target
    fh_migrate.py import --bundle DIR --apply     write to the target org
    fh_migrate.py undo --bundle DIR [--apply]     delete what imports into this bundle created
    Add --json to any command for one machine-readable summary on stdout.

Credentials come from the environment, never the command line:
    FH_SOURCE_TOKEN / FH_TARGET_TOKEN   API tokens (bot tokens recommended)
    FH_SOURCE_HOST  / FH_TARGET_HOST    optional API hosts for non-US regions
    FHCLI                               optional path to the fhcli binary

Only the Python standard library is used.
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

UUID_RE = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}", re.I)
OVERRIDE_DAYS = 365  # default for --override-days: how far ahead to read overrides when exporting schedules.
# The API returns overrides for any window length; generated shifts stop at about 180 days.
SECTIONS = ["incident_settings", "catalog", "teams", "webhook_targets", "schedules", "escalation_policies", "signal_rules", "runbooks"]


class FhError(RuntimeError):
    pass


# --------------------------------------------------------------------------- fhcli wrapper

class Fh:
    """Runs fhcli against one organization. The token goes through the
    environment of the child process so it never shows in `ps`."""

    def __init__(self, label: str, token: str, host: str | None, binary: str):
        self.label, self.binary = label, binary
        env = {k: v for k, v in os.environ.items()
               if k not in ("FH_API_KEY", "FIREHYDRANT_API_TOKEN", "FH_API_HOST", "FH_CONFIG_FILE")}
        env["FIREHYDRANT_API_TOKEN"] = token
        if host:
            env["FH_API_HOST"] = host
        self.env = env

    def run(self, *argv: str, data: dict | None = None):
        cmd = [self.binary, *argv]
        if data is not None:
            cmd += ["--data", "-"]
        p = subprocess.run(cmd, input=json.dumps(data) if data is not None else None,
                           capture_output=True, text=True, env=self.env)
        if p.returncode != 0:
            raise FhError(f"[{self.label}] {' '.join(argv[:4])}: {p.stderr.strip() or p.stdout.strip()}")
        out = p.stdout.strip()
        return json.loads(out) if out else None

    def api(self, area: str, op: str, *args: str, data: dict | None = None, **query):
        argv = ["api", area, op.replace("_", "-"), *args]
        for k, v in query.items():
            argv += [f"--{k.replace('_', '-')}", str(v)]
        return self.run(*argv, data=data)

    def list_all(self, area: str, op: str, *args: str, per_page: int = 100, **query) -> list:
        items, page = [], 1
        while True:
            res = self.api(area, op, *args, page=page, per_page=per_page, **query)
            if isinstance(res, list):          # a few endpoints return a bare array
                return res
            batch = (res or {}).get("data") or []
            items += batch
            nxt = ((res or {}).get("pagination") or {}).get("next")
            if not batch or not nxt or nxt == page:
                return items
            page = nxt

    def whoami(self) -> dict:
        return self.run("whoami") or {}


# --------------------------------------------------------------------------- export

def export(src: Fh, bundle: Path, days: int = OVERRIDE_DAYS) -> dict:
    bundle.mkdir(parents=True, exist_ok=True)
    now = dt.datetime.now(dt.timezone.utc).replace(microsecond=0)
    window = dict(shift_time_window_start=now.isoformat(),
                  shift_time_window_end=(now + dt.timedelta(days=days)).isoformat())

    counts: dict[str, int] = {}

    def save(name, obj):
        (bundle / f"{name}.json").write_text(json.dumps(obj, indent=2, sort_keys=True))
        n = len(obj) if isinstance(obj, (list, dict)) else 1
        counts[name] = n
        print(f"  {name}: {n}")

    print(f"Exporting from {src.label} …")
    who = src.whoami()
    save("manifest", {"exported_at": now.isoformat(), "source": who, "shift_window_days": days})
    save("users", src.list_all("users", "list_users"))
    save("severities", src.list_all("incident-settings", "list_severities"))
    save("priorities", src.list_all("incident-settings", "list_priorities"))
    save("incident_roles", src.list_all("incident-settings", "list_incident_roles"))
    save("incident_types", src.list_all("incident-settings", "list_incident_types"))
    save("lifecycle_phases", src.api("incident-settings", "list_lifecycle_phases").get("data") or [])
    save("environments", src.list_all("catalog-entries", "list_environments"))
    save("functionalities", src.list_all("catalog-entries", "list_functionalities"))
    save("services", src.list_all("catalog-entries", "list_services"))
    save("webhook_targets", src.list_all("signals", "list_signals_webhook_targets"))
    save("runbook_actions", src.list_all("runbooks", "list_runbook_actions"))

    teams = src.list_all("teams", "list_teams")
    save("teams", teams)
    schedules, policies, rules = {}, {}, {}
    for t in teams:
        tid = t["id"]
        sch = []
        for s in src.list_all("signals", "list_team_on_call_schedules", tid):
            sch.append(src.api("signals", "get_team_on_call_schedule", tid, s["id"], **window))
        schedules[tid] = sch
        policies[tid] = src.list_all("signals", "list_team_escalation_policies", tid)
        rules[tid] = src.list_all("signals", "list_team_signal_rules", tid)
    save("schedules", schedules)
    save("escalation_policies", policies)
    save("signal_rules", rules)

    save("runbooks", [src.api("runbooks", "get_runbook", r["id"])
                      for r in src.list_all("runbooks", "list_runbooks")])
    print(f"Bundle written to {bundle}")
    return {"ok": True, "command": "export", "source": who, "bundle": str(bundle), "override_days": days,
            "counts": counts}


# --------------------------------------------------------------------------- import

class Importer:
    def __init__(self, tgt: Fh, bundle: Path, apply: bool, only: set[str],
                 invite_missing: bool, keep_slack: bool, copy_overrides: bool, skip_external: bool = True,
                 tgt_org: dict | None = None):
        self.tgt, self.bundle, self.apply = tgt, bundle, apply
        self.tgt_org = tgt_org or {}
        self.skip_external = skip_external
        self.only, self.invite_missing = only, invite_missing
        self.keep_slack, self.copy_overrides = keep_slack, copy_overrides
        self.state_path = bundle / "state.json"
        self.ids: dict[str, str] = json.loads(self.state_path.read_text()) if self.state_path.exists() else {}
        # every object an --apply created, in order, so `undo` can delete exactly those
        self.created_path = bundle / "created.json"
        self.created: list[dict] = (json.loads(self.created_path.read_text()).get("objects", [])
                                    if self.created_path.exists() else [])
        self.log: list[tuple[str, str, str]] = []   # (action, kind, detail)
        self.warnings: list[str] = []
        self.missing_users: dict[str, str] = {}
        self.missing_refs: dict[str, list[str]] = {}   # source user ID -> where they were needed
        self.dry_seq = 0

    # ---- helpers
    def load(self, name):
        return json.loads((self.bundle / f"{name}.json").read_text())

    def save_state(self):
        if self.apply:
            self.state_path.write_text(json.dumps(self.ids, indent=2, sort_keys=True))
            self.created_path.write_text(json.dumps(
                {"target": {k: self.tgt_org.get(k) for k in ("organization", "organization_id")},
                 "objects": self.created}, indent=2))

    def warn(self, msg):
        self.warnings.append(msg)
        print(f"  ! {msg}")

    def record(self, action, kind, detail):
        self.log.append((action, kind, detail))
        print(f"  {action:<8} {kind}: {detail}")

    @staticmethod
    def is_dry(i):
        return isinstance(i, str) and i.startswith("dry:")

    def m(self, src_id):
        """Target ID for a source ID, or None."""
        return self.ids.get(src_id) if src_id else None

    def remap_text(self, value, where):
        """Swap every known source UUID inside strings (CEL expressions, JSON logic,
        step config) for its target UUID; warn about ones we cannot map."""
        if isinstance(value, str):
            def sub(mo):
                tid = self.ids.get(mo.group(0).lower()) or self.ids.get(mo.group(0))
                if tid:
                    return tid
                uid = mo.group(0).lower()
                if uid in self.missing_users:
                    self.missing_refs.setdefault(uid, []).append(where)
                    self.warn(f"{where}: refers to user {self.missing_users[uid]}, who is not in the target; ID left as-is")
                else:
                    self.warn(f"{where}: unmapped ID {mo.group(0)} left as-is")
                return mo.group(0)
            return UUID_RE.sub(sub, value)
        if isinstance(value, list):
            return [self.remap_text(v, where) for v in value]
        if isinstance(value, dict):
            return {k: self.remap_text(v, where) for k, v in value.items()}
        return value

    def create(self, kind, label, src_id, existing_id, call, *args, data, op=None):
        """Create one object unless it exists. Returns the target ID (a placeholder on a dry run)."""
        if existing_id:
            self.ids[src_id] = existing_id
            self.record("exists", kind, label)
            return existing_id
        if not self.apply:
            self.dry_seq += 1
            tid = f"dry:{self.dry_seq}"
            self.ids[src_id] = tid
            self.record("create", kind, label)
            plan = self.bundle / "plan"
            plan.mkdir(exist_ok=True)
            (plan / f"{self.dry_seq:04d}_{kind.replace(' ', '_')}.json").write_text(json.dumps(data, indent=2))
            return tid
        res = self.tgt.api(*call, *args, data=data)
        tid = (res or {}).get("id") or (res or {}).get("slug")   # severities/priorities are keyed by slug
        if not tid:
            raise FhError(f"create {kind} {label}: no id in response")
        self.ids[src_id] = tid
        self.created.append({"kind": kind, "id": tid, "parent": list(args), "label": label, "source_id": src_id,
                             "at": dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds")})
        self.save_state()
        self.record("created", kind, label)
        return tid

    def tlist(self, area, op, *args):
        if any(self.is_dry(a) for a in args):
            return []          # parent only exists in the dry-run plan
        return self.tgt.list_all(area, op, *args)

    def want(self, section):
        return not self.only or section in self.only

    # ---- users
    def map_users(self):
        print("Users (matched by email)")
        tgt_by_email = {(u.get("email") or "").lower(): u["id"] for u in self.tgt.list_all("users", "list_users")}
        n = deleted = 0
        for u in self.load("users"):
            email = (u.get("email") or "").lower()
            if email.startswith("deleted-") and email.endswith("@firehydrant.io"):
                deleted += 1           # a deactivated account in the source; nothing to map
                continue
            if email in tgt_by_email:
                self.ids[u["id"]] = tgt_by_email[email]
                n += 1
            else:
                self.missing_users[u["id"]] = email
        print(f"  matched {n}, missing in target {len(self.missing_users)}, deactivated in source {deleted}")
        for email in sorted(self.missing_users.values()):
            self.warn(f"user {email} is not in the target org; references to them are dropped")

    def user(self, src_id, where):
        if not src_id:
            return None
        tid = self.m(src_id)
        if not tid and src_id in self.missing_users:
            self.missing_refs.setdefault(src_id, []).append(where)
        elif not tid:
            self.warn(f"{where}: unknown user {src_id}")
        return tid

    def map_incident_roles(self):
        """Match incident roles by name on every run, like users, so a run without the
        catalog section (e.g. --only teams) still keeps members' default roles."""
        tgt_roles = {(r.get("name") or "").lower(): r["id"] for r in self.tlist("incident-settings", "list_incident_roles")}
        self.role_names = {}
        for r in self.load("incident_roles"):
            self.role_names[r["id"]] = r.get("name") or r["id"]
            tid = tgt_roles.get((r.get("name") or "").lower())
            if tid and not self.m(r["id"]):
                self.ids[r["id"]] = tid

    def map_incident_types(self):
        """Incident types are matched by name only, never created (their templates reference many
        other objects). Runs on every import so signal rules keep their incident type."""
        tgt_types = {t["name"].lower(): t["id"] for t in self.tlist("incident-settings", "list_incident_types")}
        for t in self.load("incident_types"):
            if t["name"].lower() in tgt_types:
                self.ids[t["id"]] = tgt_types[t["name"].lower()]
            elif self.want("signal_rules"):
                self.warn(f"incident type '{t['name']}' is not in the target; create it by hand to keep rule links")

    # ---- incident settings
    def incident_settings(self):
        print("Incident settings")
        self.copy_simple([
            ("severity", "severities", "list_severities", "create_severity", "slug",
             ["slug", "description", "position", "color"]),
            ("priority", "priorities", "list_priorities", "create_priority", "slug",
             ["slug", "description", "default"]),
            ("incident role", "incident_roles", "list_incident_roles", "create_incident_role", "name",
             ["name", "summary", "description"]),
        ])
        self.milestones()

    def milestones(self):
        """Lifecycle milestones. Phases are built in and can't be created, so they're matched by
        type; milestones are matched by slug and created in the matching phase."""
        if not (self.bundle / "lifecycle_phases.json").exists():
            self.warn("milestones: this bundle has no lifecycle_phases.json; export again to include them")
            return
        tgt_phases = {p.get("type"): p for p in self.tgt.api("incident-settings", "list_lifecycle_phases").get("data") or []}
        existing = {m.get("slug"): m for p in tgt_phases.values() for m in p.get("milestones") or []}
        differs = []
        for p in sorted(self.load("lifecycle_phases"), key=lambda x: x.get("position") or 0):
            tp = tgt_phases.get(p.get("type"))
            if not tp:
                self.warn(f"milestones: phase '{p.get('name')}' ({p.get('type')}) is not in the target; its milestones were skipped")
                continue
            for m in sorted(p.get("milestones") or [], key=lambda x: x.get("position") or 0):
                have = existing.get(m.get("slug"))
                if have and have.get("auto_assign_timestamp_on_create") != m.get("auto_assign_timestamp_on_create"):
                    differs.append(m.get("name"))
                body = {"name": m["name"], "description": m.get("description") or m["name"], "slug": m.get("slug"),
                        "phase_id": tp["id"], "position": m.get("position"),
                        "auto_assign_timestamp_on_create": m.get("auto_assign_timestamp_on_create")}
                body = {k: v for k, v in body.items() if v not in (None, "")}
                self.create("milestone", f"{p.get('name')} / {m['name']}", m["id"],
                            have.get("id") if have else None,
                            ("incident-settings", "create_lifecycle_milestone"), data=body)
        if differs:
            self.warn(f"milestones that already exist keep the target's timestamp setting, which differs from the "
                      f"source for: {', '.join(differs)}")

    # ---- catalog
    def catalog(self):
        print("Catalog")
        self.copy_simple([
            ("environment", "environments", "list_environments", "create_environment", "name",
             ["name", "description"]),
        ])

    def copy_simple(self, simple):
        for kind, file, lop, cop, key, fields in simple:
            area = "catalog-entries" if file == "environments" else "incident-settings"
            existing = {str(x.get(key)).lower(): x.get("id") or x.get(key) for x in self.tlist(area, lop)}
            for x in self.load(file):
                src_id = x.get("id") or f"{file}:{x.get(key)}"
                body = {f: x[f] for f in fields if x.get(f) not in (None, "")}
                self.create(kind, x.get(key), src_id, existing.get(str(x.get(key)).lower()),
                            (area, cop), data=body)

    def catalog_owned(self):
        """Functionalities and services reference teams, so they go after teams."""
        def refs(lst):
            return [{"id": self.m(x["id"])} for x in (lst or []) if self.m(x.get("id"))]

        external, skipped, adopted = [], [], []
        for kind, file, lop, cop in (("functionality", "functionalities", "list_functionalities", "create_functionality"),
                                     ("service", "services", "list_services", "create_service")):
            existing = {x["name"].lower(): x["id"] for x in self.tlist("catalog-entries", lop)}
            for x in self.load(file):
                if self.skip_external and x.get("external_resources"):
                    # don't create integration-linked entries (e.g. ServiceNow); if the target already
                    # has one with this name, point references at it
                    tid = existing.get(x["name"].lower())
                    types = sorted({r.get("connection_type") or "?" for r in x["external_resources"]})
                    if tid:
                        self.ids[x["id"]] = tid
                        adopted.append(x["name"])
                        self.record("exists", kind, f"{x['name']} (managed by {', '.join(types)})")
                    else:
                        skipped.append(x["name"])
                        self.record("skipped", kind, f"{x['name']} (managed by {', '.join(types)})")
                    continue
                body = {k: x[k] for k in ("name", "description", "labels", "service_tier",
                                          "alert_on_add", "auto_add_responding_team") if x.get(k) not in (None, "")}
                body["links"] = [{k: l[k] for k in ("name", "href_url", "icon_url") if l.get(k)} for l in x.get("links") or []]
                if (x.get("owner") or {}).get("id") and self.m(x["owner"]["id"]):
                    body["owner"] = {"id": self.m(x["owner"]["id"])}
                body["teams"] = refs(x.get("teams"))
                if kind == "service":
                    body["functionalities"] = refs(x.get("functionalities"))
                    body["environments"] = refs(x.get("environments"))
                if x.get("external_resources"):
                    external.append(x["name"])
                self.create(kind, x["name"], x["id"], existing.get(x["name"].lower()),
                            ("catalog-entries", cop), data=body)
        if external:
            self.warn(f"{len(external)} catalog entries had external resource links (e.g. PagerDuty, ServiceNow) "
                      f"that are not copied; they were created as plain copies because of "
                      f"--include-externally-managed: {', '.join(external)}")
        if adopted:
            self.warn(f"{len(adopted)} integration-managed catalog entries already exist in the target and were "
                      f"reused as-is; owner, teams and tier from the source are not applied: {', '.join(adopted)}")
        if skipped:
            self.warn(f"{len(skipped)} integration-managed catalog entries were skipped and are not in the target; "
                      f"references to them are dropped or left unmapped. Use --include-externally-managed to "
                      f"create them as plain copies: {', '.join(skipped)}")

    # ---- teams
    def teams(self):
        print("Teams")
        existing = {t["name"].lower(): t["id"] for t in self.tlist("teams", "list_teams")}
        for t in self.load("teams"):
            members = []
            for ms in t.get("memberships") or []:
                uid = (ms.get("user") or {}).get("id")
                if not uid:
                    continue
                tid = self.user(uid, f"team {t['name']}")
                if tid:
                    entry = {"user_id": tid}
                    role = (ms.get("default_incident_role") or {}).get("id")
                    if role and self.m(role):
                        entry["incident_role_id"] = self.m(role)
                    elif role:
                        rname = (ms.get("default_incident_role") or {}).get("name") or self.role_names.get(role, role)
                        self.warn(f"team {t['name']}: default incident role '{rname}' is not in the target; "
                                  f"member added without it (run the incident_settings section, or create the role)")
                    members.append(entry)
            # invite_emails is never sent: in live tests POST /v1/teams with it returned 404 for a user
            # not in the org and 400 for one already invited. Missing users are listed instead.
            body = {"name": t["name"], "description": t.get("description") or "", "memberships": members}
            slack = (t.get("slack_channel") or {})
            if slack:
                if self.keep_slack and slack.get("slack_channel_id"):
                    body["slack_channel_id"] = slack["slack_channel_id"]
                else:
                    self.warn(f"team {t['name']}: Slack channel #{slack.get('name', '?').lstrip('#')} not linked (use --keep-slack if the same Slack workspace is connected)")
            if t.get("ms_teams_channel"):
                self.warn(f"team {t['name']}: Microsoft Teams channel not linked")
            self.create("team", t["name"], t["id"], existing.get(t["name"].lower()), ("teams", "create_team"), data=body)

    # ---- signals webhook targets
    def webhook_targets(self):
        print("Signals webhook targets")
        existing = {w["name"].lower(): w["id"] for w in self.tlist("signals", "list_signals_webhook_targets")}
        for w in self.load("webhook_targets"):
            body = {k: w[k] for k in ("name", "description", "url") if w.get(k)}
            tid = self.create("webhook target", w["name"], w["id"], existing.get(w["name"].lower()),
                              ("signals", "create_signals_webhook_target"), data=body)
            if not existing.get(w["name"].lower()):
                self.warn(f"webhook target '{w['name']}': signing key is not readable via the API; set it again")
            _ = tid

    # ---- schedules
    def rotation_body(self, rot, sched_name):
        where = f"schedule {sched_name} / rotation {rot.get('name')}"
        # an unassigned slot reads back as a null member; keep it as None so it stays a slot
        src_members = [(m or {}).get("id") for m in rot.get("members") or []]
        # Keep the hand-off order: start the rotation at the shift that covers now,
        # with that shift's person first, so the same person is on call after the move.
        now = dt.datetime.now(dt.timezone.utc)
        shifts = sorted((s for s in rot.get("shifts") or [] if not s.get("is_override") and s.get("start_time")),
                        key=lambda s: s["start_time"])
        start_time, first_user = None, None
        for s in shifts:
            end = s.get("end_time")
            if end and dt.datetime.fromisoformat(end.replace("Z", "+00:00")) > now:
                start_time, first_user = s["start_time"], (s.get("user") or {}).get("id")
                break
        if first_user in src_members:
            i = src_members.index(first_user)
            src_members = src_members[i:] + src_members[:i]
        if not start_time:
            start_time = now.replace(microsecond=0).isoformat()
            self.warn(f"{where}: no current shift found; rotation starts now and order may shift")
        members = []
        for uid in src_members:
            tid = self.user(uid, where)
            if tid:
                members.append({"user_id": tid})
            elif uid is None:
                members.append({"user_id": None})      # already unassigned in the source
            else:
                members.append({"user_id": None, "create_unassigned_shifts": True})
                self.warn(f"{where}: a member is missing in the target; an unassigned shift keeps the order")
        body = {k: rot[k] for k in ("name", "description", "time_zone", "color",
                                    "enable_slack_channel_notifications", "prevent_shift_deletion",
                                    "coverage_gap_notification_interval") if rot.get(k) not in (None, "")}
        body["members"] = [({"user_id": m["user_id"]} if m["user_id"] else {"create_unassigned_shifts": True})
                           for m in members]
        if rot.get("strategy"):
            body["strategy"] = {k: v for k, v in rot["strategy"].items() if v not in (None, "")}
        if rot.get("restrictions"):
            body["restrictions"] = rot["restrictions"]
        if rot.get("slack_user_group_id"):
            self.warn(f"{where}: Slack user group not linked")
        body["start_time"] = start_time
        return body

    def schedules(self):
        print("On-call schedules and rotations")
        for team_src, scheds in self.load("schedules").items():
            team = self.m(team_src)
            if not team:
                self.warn(f"schedules for team {team_src} skipped: team not migrated")
                continue
            existing = {s["name"].lower(): s for s in self.tlist("signals", "list_team_on_call_schedules", team)}
            for s in scheds:
                rots = s.get("rotations") or []
                body = {"name": s["name"], "description": s.get("description") or "",
                        "rotations": [self.rotation_body(r, s["name"]) for r in rots]}
                ex = existing.get(s["name"].lower())
                sid = self.create("schedule", f"{s['name']} ({len(rots)} rotations)", s["id"],
                                  ex and ex["id"], ("signals", "create_team_on_call_schedule"), team, data=body)
                # map rotations by name
                tgt_rots = {}
                if not self.is_dry(sid):
                    full = ex or self.tgt.api("signals", "get_team_on_call_schedule", team, sid)
                    tgt_rots = {r["name"].lower(): r["id"] for r in (full or {}).get("rotations") or []}
                for r in rots:
                    rid = tgt_rots.get((r.get("name") or "").lower()) or (f"dry:{sid}:{r['id']}" if self.is_dry(sid) else None)
                    if rid:
                        self.ids[r["id"]] = rid
                    else:
                        self.warn(f"schedule {s['name']}: rotation '{r.get('name')}' not found after create")
                if self.copy_overrides and not ex:
                    self.overrides(team, sid, s, rots)
        self.save_state()

    def overrides(self, team, sid, sched, rots):
        now = dt.datetime.now(dt.timezone.utc)
        for r in rots:
            rid = self.m(r["id"])
            for o in r.get("overrides") or []:
                end = o.get("end_time")
                if not end or dt.datetime.fromisoformat(end.replace("Z", "+00:00")) <= now:
                    continue
                uid = self.user((o.get("user") or {}).get("id"), f"override in {sched['name']}")
                if not uid and not o.get("is_gap"):
                    continue
                start = o["start_time"]
                if dt.datetime.fromisoformat(start.replace("Z", "+00:00")) < now:
                    start = now.replace(microsecond=0).isoformat()   # already running: copy the remaining part
                body = {"start_time": start, "end_time": end}
                body.update({"is_gap": True} if o.get("is_gap") else {"user_id": uid})
                label = f"{sched['name']}/{r.get('name')} {o['start_time']}"
                if not self.apply:
                    self.record("create", "override", label)
                    continue
                if self.is_dry(rid) or not rid:
                    continue
                self.tgt.api("signals", "create_on_call_schedule_rotation_override", team, sid, rid, data=body)
                self.record("created", "override", label)

    # ---- escalation policies
    def target(self, tgt_type, src_id, where):
        if tgt_type in ("SlackChannel", "MicrosoftTeamsChannel"):
            # channel records are per org; the API rejects source IDs ("was not found")
            self.warn(f"{where}: {tgt_type} target dropped; re-add the channel after connecting the integration")
            return None
        tid = self.m(src_id)
        if not tid and src_id:
            # composite IDs (e.g. schedule/rotation) map when every UUID inside them maps
            parts = UUID_RE.findall(src_id)
            if parts and all(self.m(p) for p in parts):
                tid = UUID_RE.sub(lambda mo: self.m(mo.group(0)), src_id)
        if not tid and tgt_type == "User" and src_id in self.missing_users:
            self.missing_refs.setdefault(src_id, []).append(where)
            self.warn(f"{where}: user {self.missing_users[src_id]} is not in the target; target dropped")
        elif not tid:
            self.warn(f"{where}: {tgt_type} target {src_id} has no match in the target; dropped")
        return tid

    def escalation_policies(self):
        print("Escalation policies")
        handoffs = []
        for team_src, pols in self.load("escalation_policies").items():
            team = self.m(team_src)
            if not team:
                continue
            existing = {p["name"].lower(): p["id"] for p in self.tlist("signals", "list_team_escalation_policies", team)}
            for p in pols:
                where = f"policy {p['name']}"
                steps = []
                for st in p.get("steps") or []:
                    targets = []
                    for t in st.get("targets") or []:
                        tid = self.target(t.get("type"), t.get("id"), where)
                        if tid:
                            targets.append({"type": t["type"], "id": tid})
                    if not targets:
                        self.warn(f"{where}: step {len(steps) + 1} has no target left in the target org; step dropped")
                        continue
                    step = {"targets": targets, "timeout": st.get("timeout")}
                    for k in ("distribution_type", "priorities"):
                        if st.get(k):
                            step[k] = st[k]
                    steps.append(step)
                body = {k: p[k] for k in ("name", "description", "repetitions", "default", "step_strategy")
                        if p.get(k) not in (None, "")}
                if not steps and not existing.get(p["name"].lower()):
                    # the API requires at least one step ("steps must be present")
                    why = "no steps could be migrated" if p.get("steps") else "it has no steps in the source"
                    self.warn(f"{where} (team {team_src}): skipped because {why}; recreate it by hand if needed")
                    continue
                body["steps"] = steps
                prio = {}
                for npp in p.get("notification_priority_policies") or []:
                    level = (npp.get("notification_priority") or "").lower()
                    if level in ("high", "medium", "low") and npp.get("repetitions") is not None:
                        prio[level] = {"repetitions": npp["repetitions"]}
                if prio:
                    body["prioritized_settings"] = prio
                pid = self.create("escalation policy", p["name"], p["id"], existing.get(p["name"].lower()),
                                  ("signals", "create_team_escalation_policy"), team, data=body)
                if p.get("handoff_step") and not existing.get(p["name"].lower()):
                    handoffs.append((team, pid, p))
        # hand-offs point at other policies or teams, so set them once all policies exist
        for team, pid, p in handoffs:
            h = p["handoff_step"]
            # the API reads back {"id": <hand-off id>, "target": {"type", "id", …}};
            # the flat target_type/target_id form is what it takes on write
            tgt = h.get("target") or {}
            ttype = tgt.get("type") or h.get("target_type")
            tid = self.m(tgt.get("id") or h.get("target_id"))
            if not tid:
                self.warn(f"policy {p['name']}: hand-off target not migrated; hand-off dropped")
                continue
            if self.apply and not self.is_dry(pid):
                self.tgt.api("signals", "update_team_escalation_policy", team, pid,
                             data={"handoff_step": {"target_type": ttype, "target_id": tid}})
            self.record("updated" if self.apply else "update", "policy hand-off", p["name"])

    # ---- signal rules
    def signal_rules(self):
        print("Signal rules")
        for team_src, rules in self.load("signal_rules").items():
            team = self.m(team_src)
            if not team:
                continue
            existing = {r["name"].lower(): r["id"] for r in self.tlist("signals", "list_team_signal_rules", team)}
            for r in rules:
                where = f"rule {r['name']}"
                t = r.get("target") or {}
                tid = self.target(t.get("type"), t.get("id"), where)
                if not tid:
                    continue
                body = {"name": r["name"], "expression": self.remap_text(r.get("expression") or "", where),
                        "target_type": t["type"], "target_id": tid}
                for k in ("notification_priority_override", "create_incident_condition_when", "deduplication_expiry"):
                    if r.get(k) not in (None, ""):
                        body[k] = r[k]
                it = (r.get("incident_type") or {}).get("id")
                if it:
                    if self.m(it):
                        body["incident_type_id"] = self.m(it)
                    else:
                        self.warn(f"{where}: incident type not in target; rule will not open that type")
                self.create("signal rule", r["name"], r["id"], existing.get(r["name"].lower()),
                            ("signals", "create_team_signal_rule"), team, data=body)

    # ---- runbooks
    def runbooks(self):
        print("Runbooks")
        def key(a):
            return ((a.get("integration") or {}).get("slug") or "", a.get("slug") or a.get("name") or "")
        tgt_actions = {key(a): a["id"] for a in self.tgt.list_all("runbooks", "list_runbook_actions")}
        for a in self.load("runbook_actions"):
            if key(a) in tgt_actions:
                self.ids[a["id"]] = tgt_actions[key(a)]
        existing = {r["name"].lower(): r["id"] for r in self.tlist("runbooks", "list_runbooks")}
        for rb in self.load("runbooks"):
            where = f"runbook {rb['name']}"
            if existing.get(rb["name"].lower()):     # reuse it; don't analyse a body we won't send
                self.create("runbook", rb["name"], rb["id"], existing[rb["name"].lower()], None, data=None)
                continue
            steps, dropped = [], []
            for st in rb.get("steps") or []:
                aid = (st.get("action") or {}).get("id") or st.get("action_id")
                taid = self.m(aid)
                if not taid:
                    a = st.get("action") or {}
                    dropped.append(f"{st.get('name')} ({(a.get('integration') or {}).get('slug', '?')}/{a.get('slug', '?')})")
                    continue
                step = {"name": st.get("name"), "action_id": taid}
                for k in ("config", "automatic", "repeats", "repeats_duration", "delay_duration", "reruns"):
                    if st.get(k) not in (None, ""):
                        step[k] = self.remap_text(st[k], where) if k == "config" else st[k]
                if st.get("rule"):
                    step["rule"] = self.remap_text(st["rule"], where)
                steps.append(step)
            if dropped:
                self.warn(f"{where}: steps whose integration is not connected in the target were dropped: {', '.join(dropped)}")
            body = {k: rb[k] for k in ("name", "type", "summary", "description",
                                       "auto_attach_to_restricted_incidents", "tutorial") if rb.get(k) not in (None, "")}
            owner = (rb.get("owner") or {}).get("id")
            if owner and self.m(owner):
                body["owner"] = {"id": self.m(owner)}
            if rb.get("attachment_rule"):
                body["attachment_rule"] = self.remap_text(
                    {k: v for k, v in rb["attachment_rule"].items() if k in ("logic", "user_data")}, where)
            body["steps"] = steps
            had = existing.get(rb["name"].lower())
            rid = self.create("runbook", f"{rb['name']} ({len(steps)} steps)", rb["id"], had,
                              ("runbooks", "create_runbook"), data=body)
            if self.apply and not had and steps:
                self.verify_runbook(rid, steps, where)

    def verify_runbook(self, rid, steps, where):
        got = self.tgt.api("runbooks", "get_runbook", rid) or {}
        gsteps = got.get("steps") or []
        if len(gsteps) != len(steps):
            self.warn(f"{where}: sent {len(steps)} steps, target has {len(gsteps)}")
            return
        lost = [s["name"] for s, g in zip(steps, gsteps) if s.get("config") and not g.get("config")]
        if lost:
            self.warn(f"{where}: step settings were not stored for {', '.join(lost)}; fill them in the UI")

    # ---- driver
    def run(self):
        self.map_users()
        self.map_incident_roles()
        self.map_incident_types()
        steps = [("incident_settings", self.incident_settings), ("catalog", self.catalog), ("teams", self.teams),
                 ("catalog", self.catalog_owned),
                 ("webhook_targets", self.webhook_targets), ("schedules", self.schedules),
                 ("escalation_policies", self.escalation_policies), ("signal_rules", self.signal_rules),
                 ("runbooks", self.runbooks)]
        try:
            for section, fn in steps:
                if self.want(section):
                    fn()
        finally:
            self.save_state()
            self.report()

    def report(self):
        mode = "APPLIED" if self.apply else "DRY RUN (nothing written)"
        lines = [f"# FireHydrant migration report: {mode}", "",
                 f"Generated {dt.datetime.now().isoformat(timespec='seconds')}", "", "## Actions", ""]
        counts: dict[str, int] = {}
        for a, k, _ in self.log:
            counts[f"{a} {k}"] = counts.get(f"{a} {k}", 0) + 1
        lines += [f"- {k}: {v}" for k, v in sorted(counts.items())] or ["- none"]
        lines += ["", "## Needs attention", ""] + ([f"- {w}" for w in dict.fromkeys(self.warnings)] or ["- nothing"])
        missing = [{"email": e, "used_in": list(dict.fromkeys(self.missing_refs.get(uid, [])))}
                   for uid, e in sorted(self.missing_users.items(), key=lambda x: x[1])]
        if self.invite_missing and missing:
            lines += ["", "## Users to invite", "",
                      "These users are referenced by the source but aren't in the target. Invite them in the "
                      "target org, and once they're members, run the same import again: it adds them to "
                      "their teams, rotations and policies and creates nothing else twice.", ""]
            lines += [f"- {m['email']}: " + (", ".join(m["used_in"]) or "not referenced by migrated objects")
                      for m in missing]
            invite_file = self.bundle / "users-to-invite.txt"
            invite_file.write_text("".join(m["email"] + "\n" for m in missing))
        lines += ["", "## Detail", ""] + [f"- {a} {k}: {d}" for a, k, d in self.log]
        path = self.bundle / ("report.md" if self.apply else "report-dry-run.md")
        path.write_text("\n".join(lines) + "\n")
        print(f"\n{mode}: {len(self.log)} actions, {len(set(self.warnings))} warnings. Report: {path}")
        if self.invite_missing and missing:
            print(f"{len(missing)} user(s) to invite in the target: {self.bundle / 'users-to-invite.txt'}. "
                  f"Invite them, then run the same import again.")
        self.summary = {
            "ok": True, "command": "import", "mode": "applied" if self.apply else "dry_run",
            "target": {k: self.tgt_org.get(k) for k in ("organization", "organization_id")},
            "counts": {a: sum(1 for x in self.log if x[0] == a) for a in dict.fromkeys(x[0] for x in self.log)},
            "by_kind": counts,
            "actions": [{"action": a, "kind": k, "label": d} for a, k, d in self.log],
            "warnings": list(dict.fromkeys(self.warnings)),
            "missing_users": missing,
            "report": str(path), "state": str(self.state_path) if self.apply else None,
        }


# --------------------------------------------------------------------------- undo

# kind -> (fhcli area, delete op). Objects under a team take the team ID first.
DELETE_OPS = {
    "severity": ("incident-settings", "delete_severity"), "priority": ("incident-settings", "delete_priority"),
    "incident role": ("incident-settings", "delete_incident_role"),
    "milestone": ("incident-settings", "delete_lifecycle_milestone"),
    "environment": ("catalog-entries", "delete_environment"),
    "functionality": ("catalog-entries", "delete_functionality"), "service": ("catalog-entries", "delete_service"),
    "team": ("teams", "delete_team"), "webhook target": ("signals", "delete_signals_webhook_target"),
    "schedule": ("signals", "delete_team_on_call_schedule"),
    "escalation policy": ("signals", "delete_team_escalation_policy"),
    "signal rule": ("signals", "delete_team_signal_rule"), "runbook": ("runbooks", "delete_runbook"),
}


def undo(tgt: Fh, bundle: Path, apply: bool) -> dict:
    """Delete the objects that imports into this bundle created (created.json), newest first.
    Objects the import found already in the target ("exists") are never touched."""
    path = bundle / "created.json"
    if not path.exists():
        raise SystemExit(f"{path} not found: nothing recorded to undo. (Imports made before created.json "
                         f"existed can't be undone with this command.)")
    rec = json.loads(path.read_text())
    objects, org = rec.get("objects", []), rec.get("target", {})
    who = tgt.whoami()
    print(f"Target: {who.get('organization')} ({who.get('organization_id')})")
    if org.get("organization_id") and org["organization_id"] != who.get("organization_id"):
        raise SystemExit(f"These objects were created in {org.get('organization')} ({org['organization_id']}), "
                         f"but FH_TARGET_TOKEN is for {who.get('organization')}; refusing.")
    print(f"{'Deleting' if apply else 'Would delete'} {len(objects)} object(s), newest first")
    done, gone, failed = [], [], []
    for o in reversed(objects):
        area, op = DELETE_OPS[o["kind"]]
        note = " (teams are archived, not deleted)" if o["kind"] == "team" else ""
        if not apply:
            print(f"  delete   {o['kind']}: {o['label']}{note}")
            continue
        for attempt in (1, 2):
            try:
                tgt.run("api", area, op.replace("_", "-"), *o.get("parent", []), o["id"], "--yes")
                done.append(o); print(f"  deleted  {o['kind']}: {o['label']}{note}"); break
            except FhError as e:
                if "404" in str(e) or "not found" in str(e).lower():
                    gone.append(o); print(f"  gone     {o['kind']}: {o['label']} (already deleted)"); break
                if attempt == 2:
                    failed.append({**o, "error": str(e)[-300:]}); print(f"  FAILED   {o['kind']}: {o['label']}: {str(e)[-200:]}")
    if apply:
        removed = {o["id"] for o in done + gone}
        left = [o for o in objects if o["id"] not in removed]
        path.write_text(json.dumps({"target": org, "objects": left}, indent=2))
        state = bundle / "state.json"
        if state.exists():   # forget the deleted IDs so the next import creates them again
            ids = {k: v for k, v in json.loads(state.read_text()).items() if v not in removed}
            state.write_text(json.dumps(ids, indent=2, sort_keys=True))
        print(f"\nUNDONE: {len(done)} deleted, {len(gone)} already gone, {len(failed)} failed.")
    else:
        print(f"\nDRY RUN (nothing deleted). Re-run with --apply to delete these {len(objects)} object(s).")
    return {"ok": not failed, "command": "undo", "mode": "applied" if apply else "dry_run",
            "target": {k: who.get(k) for k in ("organization", "organization_id")},
            "planned": [{"kind": o["kind"], "label": o["label"]} for o in reversed(objects)] if not apply else [],
            "deleted": [{"kind": o["kind"], "label": o["label"]} for o in done],
            "already_gone": [{"kind": o["kind"], "label": o["label"]} for o in gone],
            "failed": [{"kind": o["kind"], "label": o["label"], "error": o["error"]} for o in failed]}


# --------------------------------------------------------------------------- cli

def connect(prefix: str, binary: str) -> Fh:
    token = os.environ.get(f"FH_{prefix}_TOKEN")
    if not token:
        sys.exit(f"Set FH_{prefix}_TOKEN to an API token for the {prefix.lower()} organization.")
    return Fh(prefix.lower(), token, os.environ.get(f"FH_{prefix}_HOST"), binary)


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    e = sub.add_parser("export", help="read the source organization into a bundle directory")
    e.add_argument("--bundle", required=True, type=Path)
    e.add_argument("--override-days", type=int, default=OVERRIDE_DAYS, metavar="N",
                   help=f"copy schedule overrides starting up to N days ahead (default {OVERRIDE_DAYS})")
    i = sub.add_parser("import", help="copy a bundle into the target organization (dry run unless --apply)")
    i.add_argument("--bundle", required=True, type=Path)
    i.add_argument("--apply", action="store_true", help="actually write to the target org")
    i.add_argument("--only", default="", help=f"comma-separated sections: {','.join(SECTIONS)}")
    i.add_argument("--list-missing-users", "--invite-missing", dest="invite_missing", action="store_true",
                   help="write users-to-invite.txt and a 'Users to invite' report section listing source users "
                        "missing in the target and where they're used. Nothing is sent: invite them in the "
                        "target, then re-run. (--invite-missing is the old name.)")
    i.add_argument("--keep-slack", action="store_true", help="link the same Slack channel IDs (same Slack workspace only)")
    i.add_argument("--no-overrides", action="store_true", help="do not copy upcoming schedule overrides")
    i.add_argument("--include-externally-managed", action="store_true",
                   help="also create services/functionalities that an integration (e.g. ServiceNow) manages, "
                        "as plain copies without the integration link. By default they are skipped, or "
                        "reused if an entry with the same name already exists in the target")
    i.add_argument("--allow-same-org", action="store_true", help="allow source and target to be one org (testing)")
    u = sub.add_parser("undo", help="delete what imports into this bundle created (dry run unless --apply)")
    u.add_argument("--bundle", required=True, type=Path)
    u.add_argument("--apply", action="store_true", help="actually delete from the target org")
    for p in (e, i, u):
        p.add_argument("--json", action="store_true",
                       help="print one JSON summary on stdout; progress goes to stderr")
    a = ap.parse_args(argv)
    if a.cmd == "import" and "--invite-missing" in (argv if argv is not None else sys.argv[1:]):
        print("Note: --invite-missing no longer sends invitations (the API rejected them in testing); "
              "it now lists the users to invite. It's the same as --list-missing-users.", file=sys.stderr)
    if a.json:
        return _run_json(a)
    result = _run(a)
    if result.get("ok") is False:
        sys.exit(1)


def _run_json(a) -> None:
    """Run with progress on stderr and exactly one JSON object on stdout, also on failure."""
    real_stdout, sys.stdout = sys.stdout, sys.stderr
    try:
        result = _run(a)
    except SystemExit as ex:
        if ex.code in (None, 0):
            raise
        result = {"ok": False, "command": a.cmd, "error": str(ex.code)}
    finally:
        sys.stdout = real_stdout
    print(json.dumps(result, indent=2))
    if not result.get("ok"):
        sys.exit(1)


def _run(a) -> dict:
    binary = os.environ.get("FHCLI") or shutil.which("fhcli") or str(Path.home() / ".local/bin/fhcli")
    if not Path(binary).exists():
        sys.exit("fhcli not found; install it or set FHCLI to its path.")

    try:
        if a.cmd == "export":
            return export(connect("SOURCE", binary), a.bundle, a.override_days)
        if a.cmd == "undo":
            return undo(connect("TARGET", binary), a.bundle, a.apply)
        only = {s.strip() for s in a.only.split(",") if s.strip()}
        if only - set(SECTIONS):
            sys.exit(f"unknown --only section(s): {', '.join(only - set(SECTIONS))}")
        tgt = connect("TARGET", binary)
        src_org = json.loads((a.bundle / "manifest.json").read_text()).get("source", {})
        tgt_org = tgt.whoami()
        print(f"Source: {src_org.get('organization')} ({src_org.get('organization_id')})")
        print(f"Target: {tgt_org.get('organization')} ({tgt_org.get('organization_id')})")
        if src_org.get("organization_id") and src_org.get("organization_id") == tgt_org.get("organization_id") \
                and not a.allow_same_org:
            sys.exit("Source and target are the same organization; refusing (use --allow-same-org to override).")
        imp = Importer(tgt, a.bundle, a.apply, only, a.invite_missing, a.keep_slack, not a.no_overrides,
                       skip_external=not a.include_externally_managed, tgt_org=tgt_org)
        imp.run()
        return {**imp.summary, "source": {k: src_org.get(k) for k in ("organization", "organization_id")}}
    except FhError as err:
        sys.exit(f"fhcli error: {err}")


if __name__ == "__main__":
    main()
