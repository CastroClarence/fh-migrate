"""End-to-end test: export from a fake source org, dry run, apply, re-run.
Run with:  python3 -m unittest discover -s tests -v   (from the fh-migrate folder)"""
import datetime as dt
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
TOOL = HERE.parent / "fh_migrate.py"
MOCK = HERE / "mock_fhcli.py"
NOW = dt.datetime.now(dt.timezone.utc).replace(microsecond=0)
iso = lambda d: (NOW + dt.timedelta(days=d)).isoformat()

# fixed IDs so assertions can follow them
S = {k: f"00000000-0000-4000-8000-{n:012d}" for n, k in enumerate(
    "ua ub uc ud sre pay sched rot pol1 pol2 rule svc func env wh act_slack act_jira rb itype role ms_triage".split(), 1)}
T = {k: f"11111111-0000-4000-8000-{n:012d}" for n, k in enumerate("ua ub uc itype act_slack".split(), 1)}


def user(i, email): return {"id": i, "name": email.split("@")[0], "email": email}


SOURCE = {
    "org": {"organization": "Acme Old", "organization_id": "org-src"},
    "users": [user(S["ua"], "a@x.io"), user(S["ub"], "B@x.io"), user(S["uc"], "c@x.io"), user(S["ud"], "dana@x.io")],
    "severities": [{"slug": "SEV1", "description": "worst", "position": 0}, {"slug": "SEV2", "position": 1}],
    "priorities": [{"slug": "P1", "default": True}],
    "incident_roles": [{"id": S["role"], "name": "Commander", "summary": "runs it"}],
    "incident_types": [{"id": S["itype"], "name": "Outage"}],
    "lifecycle_phases": [
        {"id": "src-ph-started", "name": "Started", "type": "started", "position": 0, "milestones": [
            {"id": S["ms_triage"], "name": "Triage", "slug": "triage", "description": "", "position": 0,
             "auto_assign_timestamp_on_create": "always_set_on_create"},
            {"id": "src-ms-started", "name": "Started", "slug": "started", "position": 1,
             "auto_assign_timestamp_on_create": "always_set_on_create"}]},
        {"id": "src-ph-review", "name": "Review", "type": "review_custom", "position": 1, "milestones": [
            {"id": "src-ms-review", "name": "Reviewed", "slug": "reviewed", "position": 0}]}],
    "environments": [{"id": S["env"], "name": "prod"}],
    "functionalities": [{"id": S["func"], "name": "Pay", "owner": {"id": S["pay"]}, "teams": []}],
    "services": [{"id": S["svc"], "name": "checkout", "owner": {"id": S["pay"]}, "teams": [{"id": S["pay"]}],
                  "functionalities": [{"id": S["func"]}], "environments": [{"id": S["env"]}], "links": []}],
    "webhook_targets": [{"id": S["wh"], "name": "pager-bridge", "url": "https://hooks.example/x"}],
    "runbook_actions": [{"id": S["act_slack"], "slug": "create_channel", "integration": {"slug": "slack"}},
                        {"id": S["act_jira"], "slug": "create_ticket", "integration": {"slug": "jira"}}],
    "teams": [
        {"id": S["sre"], "name": "SRE", "description": "infra",
         "memberships": [{"user": {"id": S["ua"]}, "default_incident_role": {"id": S["role"]}},
                         {"user": {"id": S["ub"]}}, {"user": {"id": S["ud"]}}],
         "slack_channel": {"slack_channel_id": "C123", "name": "sre"}},
        {"id": S["pay"], "name": "Payments", "memberships": [{"user": {"id": S["uc"]}}]},
    ],
    "schedules": {S["sre"]: [{
        "id": S["sched"], "name": "Primary", "description": "",
        "rotations": [{
            "id": S["rot"], "name": "Weekly", "time_zone": "America/New_York",
            "strategy": {"type": "weekly", "handoff_time": "09:00:00", "handoff_day": "monday"},
            # None = an unassigned slot, as the live API returns it
            "restrictions": [], "members": [{"id": S["ua"]}, {"id": S["ub"]}, {"id": S["uc"]}, None],
            "shifts": [
                {"user": {"id": S["ua"]}, "start_time": iso(-8), "end_time": iso(-1)},
                {"user": {"id": S["ub"]}, "start_time": iso(-1), "end_time": iso(6)},
                {"user": {"id": S["uc"]}, "start_time": iso(6), "end_time": iso(13)}],
            "overrides": [
                {"user": {"id": S["uc"]}, "start_time": iso(2), "end_time": iso(3)},
                {"user": {"id": S["uc"]}, "start_time": iso(-5), "end_time": iso(-4)},
                {"user": {"id": S["ub"]}, "start_time": iso(100), "end_time": iso(101)}],   # beyond 35 days
        }]}]},
    "policies": {S["sre"]: [
        {"id": S["pol1"], "name": "SRE default", "default": True, "repetitions": 1,
         "steps": [{"timeout": "PT5M", "targets": [{"type": "OnCallSchedule", "id": S["sched"]}]},
                   {"timeout": "PT10M", "targets": [{"type": "User", "id": S["ua"]},
                                                    {"type": "SlackChannel", "id": "slack-xyz"}]}],
         # shape as the live API returns it
         "handoff_step": {"id": "99999999-0000-4000-8000-000000000001",
                          "target": {"id": S["pay"], "type": "Team", "name": "Payments", "team_id": S["pay"]}}},
    ], S["pay"]: [
        {"id": S["pol2"], "name": "Pay default", "steps": [{"timeout": "PT5M", "targets": [{"type": "EntireTeam", "id": S["pay"]}]}]}]},
    "rules": {S["sre"]: [
        {"id": S["rule"], "name": "checkout down",
         "expression": f'signal.labels.service_id == "{S["svc"]}" && signal.level == "ERROR"',
         "target": {"type": "EscalationPolicy", "id": S["pol1"]}, "incident_type": {"id": S["itype"]},
         "notification_priority_override": "HIGH"}]},
    "runbooks": [{
        "id": S["rb"], "name": "Major incident", "type": "incident", "owner": {"id": S["sre"]},
        "attachment_rule": {"logic": json.dumps({"in": [S["svc"], {"var": "incident_current_services"}]})},
        "steps": [
            {"name": "Open channel", "action": {"id": S["act_slack"], "slug": "create_channel", "integration": {"slug": "slack"}},
             "config": {"channel_name_format": "inc-{{number}}", "team": S["pay"]}, "automatic": True},
            {"name": "File ticket", "action": {"id": S["act_jira"], "slug": "create_ticket", "integration": {"slug": "jira"}},
             "config": {"project": "OPS"}}]}],
}

TARGET = {
    "org": {"organization": "Acme New", "organization_id": "org-tgt"},
    "users": [user(T["ua"], "a@x.io"), user(T["ub"], "b@x.io"), user(T["uc"], "c@x.io")],
    "severities": [{"slug": "SEV1"}], "priorities": [], "incident_roles": [],
    "incident_types": [{"id": T["itype"], "name": "outage"}],
    "lifecycle_phases": [
        {"id": "tgt-ph-started", "name": "Started", "type": "started", "position": 0, "milestones": [
            {"id": "tgt-ms-started", "name": "Started", "slug": "started", "position": 0,
             "auto_assign_timestamp_on_create": "never_set_on_create"}]}],
    "environments": [], "functionalities": [], "services": [], "webhook_targets": [],
    "runbook_actions": [{"id": T["act_slack"], "slug": "create_channel", "integration": {"slug": "slack"}}],
    "teams": [], "schedules": {}, "policies": {}, "rules": {}, "runbooks": [],
}


class MigrationTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        (self.tmp / "src.json").write_text(json.dumps(SOURCE))
        (self.tmp / "tgt.json").write_text(json.dumps(TARGET))
        self.bundle = self.tmp / "bundle"
        self.env = dict(os.environ, FHCLI=str(MOCK), MOCK_DIR=str(self.tmp),
                        FH_SOURCE_TOKEN="src", FH_TARGET_TOKEN="tgt")

    def run_tool(self, *args, ok=True, **env):
        p = subprocess.run([sys.executable, str(TOOL), *args], capture_output=True, text=True,
                           env=dict(self.env, **env))
        if ok and p.returncode:
            self.fail(f"tool failed:\n{p.stdout}\n{p.stderr}")
        return p

    def target(self):
        return json.loads((self.tmp / "tgt.json").read_text())

    def writes(self):
        calls = self.tmp / "tgt.calls"
        return [l for l in calls.read_text().splitlines() if "--data" in l] if calls.exists() else []

    def test_end_to_end(self):
        self.run_tool("export", "--bundle", str(self.bundle))
        self.assertEqual(len(json.loads((self.bundle / "users.json").read_text())), 4, "pagination lost users")

        # dry run writes nothing
        before = self.target()
        dry = self.run_tool("import", "--bundle", str(self.bundle))
        self.assertEqual(self.target(), before)
        self.assertEqual(self.writes(), [])
        self.assertIn("DRY RUN", dry.stdout)
        self.assertTrue((self.bundle / "plan").is_dir())

        out = self.run_tool("import", "--bundle", str(self.bundle), "--apply").stdout
        t = self.target()
        ids = json.loads((self.bundle / "state.json").read_text())

        # users by email (case-insensitive); dana is missing
        self.assertIn("dana@x.io", out)
        sre = next(x for x in t["teams"] if x["name"] == "SRE")
        pay = next(x for x in t["teams"] if x["name"] == "Payments")
        self.assertEqual([m["user"]["id"] for m in sre["memberships"]], [T["ua"], T["ub"]])
        self.assertEqual(sre["memberships"][0]["default_incident_role"]["id"], ids[S["role"]])
        self.assertNotIn("slack_channel_id", sre)

        # catalog
        self.assertEqual(sorted(s["slug"] for s in t["severities"]), ["SEV1", "SEV2"])
        svc = t["services"][0]
        self.assertEqual(svc["owner"]["id"], pay["id"])
        self.assertEqual(svc["functionalities"][0]["id"], ids[S["func"]])

        # schedule keeps hand-off order: b is on call now, so b goes first
        sched = t["schedules"][sre["id"]][0]
        rot = sched["rotations"][0]
        self.assertEqual([m["id"] for m in rot["members"]], [T["ub"], T["uc"], None, T["ua"]])
        self.assertEqual(rot["start_time"], iso(-1))
        self.assertEqual(rot["strategy"]["handoff_day"], "monday")
        self.assertEqual(len(rot["overrides"]), 2, "future overrides within the default 365 days are copied; past ones aren't")

        # escalation policy targets and hand-off
        pol = next(p for p in t["policies"][sre["id"]] if p["name"] == "SRE default")
        self.assertEqual(pol["steps"][0]["targets"], [{"type": "OnCallSchedule", "id": sched["id"]}])
        self.assertEqual(pol["steps"][1]["targets"][0], {"type": "User", "id": T["ua"]})
        self.assertEqual(pol["handoff_step"], {"target_type": "Team", "target_id": pay["id"]})
        self.assertEqual(t["policies"][pay["id"]][0]["steps"][0]["targets"][0]["id"], pay["id"])

        # signal rule: target, CEL expression IDs, incident type matched by name
        rule = t["rules"][sre["id"]][0]
        self.assertEqual(rule["target"], {"type": "EscalationPolicy", "id": pol["id"]})
        self.assertIn(svc["id"], rule["expression"])
        self.assertNotIn(S["svc"], rule["expression"])
        self.assertEqual(rule["incident_type"]["id"], T["itype"])

        # runbook: owner, action mapping, config and attachment rule remapped, jira step dropped
        rb = t["runbooks"][0]
        self.assertEqual(rb["owner"]["id"], sre["id"])
        self.assertEqual([s["name"] for s in rb["steps"]], ["Open channel"])
        self.assertEqual(rb["steps"][0]["action_id"], T["act_slack"])
        self.assertEqual(rb["steps"][0]["config"]["team"], pay["id"])
        self.assertIn(svc["id"], rb["attachment_rule"]["logic"])
        self.assertIn("File ticket (jira/create_ticket)", out)

        report = (self.bundle / "report.md").read_text()
        self.assertIn("signing key", report)

        # re-running creates nothing new
        n_writes = len(self.writes())
        again = self.run_tool("import", "--bundle", str(self.bundle), "--apply").stdout
        self.assertEqual(len(self.writes()), n_writes, again)
        self.assertNotIn("created ", again)

    def test_externally_managed_skipped_by_default(self):
        import copy
        snow = [{"connection_type": "service_now", "remote_id": "sys-1", "name": "x"}]
        src, tgt = copy.deepcopy(SOURCE), copy.deepcopy(TARGET)
        ledger, billing = "00000000-0000-4000-8000-00000000aa01", "00000000-0000-4000-8000-00000000aa02"
        billing_tgt = "11111111-0000-4000-8000-00000000bb02"
        src["services"] += [
            {"id": ledger, "name": "Ledger", "external_resources": snow, "owner": {"id": S["pay"]}},
            {"id": billing, "name": "Billing", "external_resources": snow}]
        # the target's ServiceNow import already created "billing" (name matched ignoring case)
        tgt["services"] = [{"id": billing_tgt, "name": "billing", "external_resources": snow}]
        # a signal rule in the source references the managed Billing service
        src["rules"][S["sre"]][0]["expression"] = f'signal.labels.service_id == "{billing}"'
        (self.tmp / "src.json").write_text(json.dumps(src))
        (self.tmp / "tgt.json").write_text(json.dumps(tgt))

        self.run_tool("export", "--bundle", str(self.bundle))
        out = self.run_tool("import", "--bundle", str(self.bundle), "--apply").stdout   # default: skip
        t = self.target()
        names = sorted(s["name"] for s in t["services"])
        self.assertEqual(names, ["billing", "checkout"], "Ledger skipped, Billing not duplicated, checkout created")
        ids = json.loads((self.bundle / "state.json").read_text())
        self.assertEqual(ids[billing], billing_tgt)
        self.assertNotIn(ledger, ids)
        self.assertIn("skipped  service: Ledger (managed by service_now)", out)
        rule = t["rules"][next(x["id"] for x in t["teams"] if x["name"] == "SRE")][0]
        self.assertIn(billing_tgt, rule["expression"], "references resolve to the existing same-named entry")
        report = (self.bundle / "report.md").read_text()
        self.assertIn("were skipped and are not in the target", report)
        self.assertIn("reused as-is", report)

        # opting in creates Ledger as a plain copy, and still doesn't duplicate Billing
        (self.tmp / "tgt.json").write_text(json.dumps(tgt))
        (self.bundle / "state.json").unlink()
        out = self.run_tool("import", "--bundle", str(self.bundle), "--apply", "--include-externally-managed").stdout
        self.assertEqual(sorted(s["name"] for s in self.target()["services"]), ["Ledger", "billing", "checkout"])
        self.assertIn("--include-externally-managed", out)

    def test_only_teams_keeps_incident_roles(self):
        import copy
        src, tgt = copy.deepcopy(SOURCE), copy.deepcopy(TARGET)
        scribe = "00000000-0000-4000-8000-00000000cc01"
        src["incident_roles"].append({"id": scribe, "name": "Scribe", "summary": "notes"})
        src["teams"][0]["memberships"][1]["default_incident_role"] = {"id": scribe, "name": "Scribe"}
        role_tgt = "11111111-0000-4000-8000-00000000dd01"
        tgt["incident_roles"] = [{"id": role_tgt, "name": "commander"}]   # matched ignoring case
        (self.tmp / "src.json").write_text(json.dumps(src))
        (self.tmp / "tgt.json").write_text(json.dumps(tgt))

        self.run_tool("export", "--bundle", str(self.bundle))
        out = self.run_tool("import", "--bundle", str(self.bundle), "--apply", "--only", "teams").stdout
        t = self.target()
        sre = next(x for x in t["teams"] if x["name"] == "SRE")
        roles = {m["user"]["id"]: (m.get("default_incident_role") or {}).get("id") for m in sre["memberships"]}
        self.assertEqual(roles[T["ua"]], role_tgt, "Commander kept via name match without the incident_settings section")
        self.assertIsNone(roles[T["ub"]], "Scribe isn't in the target, so it's left off")
        self.assertIn("default incident role 'Scribe' is not in the target", out)
        self.assertEqual(t["incident_roles"], tgt["incident_roles"], "--only teams creates no roles")
        self.assertEqual(t["services"], [], "--only teams touches no catalog entries")

    def test_incident_settings_section_is_separate(self):
        self.run_tool("export", "--bundle", str(self.bundle))
        self.run_tool("import", "--bundle", str(self.bundle), "--apply", "--only", "catalog,teams")
        t = self.target()
        self.assertEqual([s["slug"] for s in t["severities"]], ["SEV1"], "severities untouched without incident_settings")
        self.assertEqual(t["priorities"], [], "priorities untouched without incident_settings")
        self.assertEqual(t["incident_roles"], [], "incident roles untouched without incident_settings")
        self.assertEqual([e["name"] for e in t["environments"]], ["prod"], "environments stay in catalog")
        self.assertEqual(sorted(s["name"] for s in t["services"]), ["checkout"])
        self.assertEqual(sorted(f["name"] for f in t["functionalities"]), ["Pay"])

        self.run_tool("import", "--bundle", str(self.bundle), "--apply", "--only", "incident_settings")
        t = self.target()
        self.assertEqual(sorted(s["slug"] for s in t["severities"]), ["SEV1", "SEV2"])
        self.assertEqual([p["slug"] for p in t["priorities"]], ["P1"])
        self.assertEqual([r["name"] for r in t["incident_roles"]], ["Commander"])
        self.assertEqual(len(t["services"]), 1, "incident_settings creates no catalog entries")

    def test_milestones(self):
        self.run_tool("export", "--bundle", str(self.bundle))
        out = self.run_tool("import", "--bundle", str(self.bundle), "--apply", "--only", "incident_settings").stdout
        started = next(p for p in self.target()["lifecycle_phases"] if p["type"] == "started")
        self.assertEqual([(m["slug"], m["position"]) for m in started["milestones"]], [("triage", 0), ("started", 1)],
                         "custom milestone created in the matching phase, at its source position")
        triage = started["milestones"][0]
        self.assertEqual(triage["description"], "Triage", "required description falls back to the name")
        self.assertEqual(triage["auto_assign_timestamp_on_create"], "always_set_on_create")
        self.assertEqual(started["milestones"][1]["id"], "tgt-ms-started", "existing milestone reused, not recreated")
        self.assertIn("created  milestone: Started / Triage", out)
        self.assertIn("timestamp setting, which differs from the source for: Started", out)
        self.assertIn("phase 'Review' (review_custom) is not in the target", out)
        ids = json.loads((self.bundle / "state.json").read_text())
        self.assertEqual(ids[S["ms_triage"]], triage["id"])

        again = self.run_tool("import", "--bundle", str(self.bundle), "--apply", "--only", "incident_settings").stdout
        self.assertNotIn("created  milestone", again)
        self.assertEqual(len(next(p for p in self.target()["lifecycle_phases"] if p["type"] == "started")["milestones"]), 2)

    def test_override_days_limits_export(self):
        self.run_tool("export", "--bundle", str(self.bundle), "--override-days", "35")
        self.assertEqual(json.loads((self.bundle / "manifest.json").read_text())["shift_window_days"], 35)
        self.run_tool("import", "--bundle", str(self.bundle), "--apply")
        t = self.target()
        sre = next(x for x in t["teams"] if x["name"] == "SRE")
        rot = t["schedules"][sre["id"]][0]["rotations"][0]
        self.assertEqual(len(rot["overrides"]), 1, "the override 100 days out is outside a 35-day export")

    def test_undo_removes_only_what_imports_created(self):
        before = self.target()
        self.run_tool("export", "--bundle", str(self.bundle))
        self.run_tool("import", "--bundle", str(self.bundle), "--apply")
        created = json.loads((self.bundle / "created.json").read_text())
        self.assertEqual(created["target"]["organization_id"], "org-tgt")
        self.assertTrue(created["objects"])
        self.assertNotIn("SEV1", [o["label"] for o in created["objects"]], "reused objects aren't recorded")

        dry = self.run_tool("undo", "--bundle", str(self.bundle)).stdout
        self.assertIn("DRY RUN (nothing deleted)", dry)
        self.assertIn("delete   team: SRE (teams are archived, not deleted)", dry)
        self.assertNotEqual(self.target()["teams"], before["teams"], "a dry run deletes nothing")

        out = self.run_tool("undo", "--bundle", str(self.bundle), "--apply").stdout
        self.assertIn(f"UNDONE: {len(created['objects'])} deleted, 0 already gone, 0 failed.", out)
        after = self.target()
        for coll in ("teams", "services", "functionalities", "environments", "severities", "priorities",
                     "incident_roles", "webhook_targets", "runbooks", "lifecycle_phases"):
            self.assertEqual(after[coll], before[coll], f"{coll} back to how they were")
        for coll in ("schedules", "policies", "rules"):
            self.assertEqual([x for v in after[coll].values() for x in v], [], f"no {coll} left")
        self.assertEqual(json.loads((self.bundle / "created.json").read_text())["objects"], [])
        left = set(json.loads((self.bundle / "state.json").read_text()).values())
        self.assertFalse(left & {o["id"] for o in created["objects"]}, "deleted IDs are forgotten")

        again = self.run_tool("import", "--bundle", str(self.bundle), "--apply").stdout
        self.assertIn("created  team: SRE", again, "a fresh import works straight after undo")

    def test_undo_refuses_other_org(self):
        self.run_tool("export", "--bundle", str(self.bundle))
        self.run_tool("import", "--bundle", str(self.bundle), "--apply")
        p = self.run_tool("undo", "--bundle", str(self.bundle), "--apply", ok=False, FH_TARGET_TOKEN="src")
        self.assertNotEqual(p.returncode, 0)
        self.assertIn("refusing", p.stderr)
        self.assertTrue(self.target()["teams"], "nothing deleted")

    def test_json_output(self):
        p = self.run_tool("export", "--bundle", str(self.bundle), "--json")
        exp = json.loads(p.stdout)
        self.assertEqual((exp["ok"], exp["command"], exp["counts"]["teams"]), (True, "export", 2))
        p = self.run_tool("import", "--bundle", str(self.bundle), "--json")
        res = json.loads(p.stdout)
        self.assertEqual((res["ok"], res["mode"], res["source"]["organization"], res["target"]["organization"]),
                         (True, "dry_run", "Acme Old", "Acme New"))
        self.assertGreater(res["counts"]["create"], 0)
        self.assertIn({"action": "create", "kind": "team", "label": "SRE"}, res["actions"])
        self.assertTrue(any("not in the target org" in w for w in res["warnings"]))
        self.assertIn("Users (matched by email)", p.stderr, "progress goes to stderr")
        p = self.run_tool("import", "--bundle", str(self.bundle), "--json", ok=False, FH_TARGET_TOKEN="src")
        self.assertEqual(p.returncode, 1)
        err = json.loads(p.stdout)
        self.assertFalse(err["ok"])
        self.assertIn("same organization", err["error"])
        p = self.run_tool("undo", "--bundle", str(self.bundle), "--json", ok=False)
        self.assertFalse(json.loads(p.stdout)["ok"], "no created.json yet")

    def test_list_missing_users(self):
        self.run_tool("export", "--bundle", str(self.bundle))
        p = self.run_tool("import", "--bundle", str(self.bundle), "--apply", "--invite-missing", "--json")
        self.assertIn("no longer sends invitations", p.stderr, "old flag name still works, with a note")
        res = json.loads(p.stdout)
        self.assertTrue(res["ok"], "a run never fails because of invites")
        self.assertEqual([m["email"] for m in res["missing_users"]], ["dana@x.io"])
        self.assertTrue(res["missing_users"][0]["used_in"], "says where the missing user is needed")
        self.assertEqual((self.bundle / "users-to-invite.txt").read_text(), "dana@x.io\n")
        report = (self.bundle / "report.md").read_text()
        self.assertIn("## Users to invite", report)
        self.assertIn("- dana@x.io: ", report)
        # invite_emails is never sent: the mock rejects it with 404 like the live API, and the run succeeded

    def test_refuses_same_org(self):
        self.run_tool("export", "--bundle", str(self.bundle))
        p = self.run_tool("import", "--bundle", str(self.bundle), ok=False, FH_TARGET_TOKEN="src")
        self.assertNotEqual(p.returncode, 0)
        self.assertIn("same organization", p.stderr)

    def test_missing_token(self):
        p = self.run_tool("export", "--bundle", str(self.bundle), ok=False, FH_SOURCE_TOKEN="")
        self.assertIn("FH_SOURCE_TOKEN", p.stderr)


if __name__ == "__main__":
    unittest.main()
