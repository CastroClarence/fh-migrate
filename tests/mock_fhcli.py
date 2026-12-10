#!/usr/bin/env python3
"""A stand-in for fhcli used by the tests. Each API token is one fake
organization, stored as JSON in $MOCK_DIR/<token>.json. Pages hold at most 2
items so pagination is exercised."""
import json, os, sys, uuid

PAGE_CAP = 2
token = os.environ["FIREHYDRANT_API_TOKEN"]
path = os.path.join(os.environ["MOCK_DIR"], f"{token}.json")
db = json.load(open(path))
calls_log = os.path.join(os.environ["MOCK_DIR"], f"{token}.calls")


def out(obj):
    print(json.dumps(obj))


def fail(msg, code=1):
    print(json.dumps({"error": msg}), file=sys.stderr)
    sys.exit(code)


def save():
    json.dump(db, open(path, "w"), indent=1)


argv = sys.argv[1:]
open(calls_log, "a").write(" ".join(a for a in argv if a != "-") + "\n")
if argv[:1] == ["whoami"]:
    out(db["org"]); sys.exit()
if argv[:1] != ["api"]:
    fail("mock supports only api and whoami")

area, op, rest = argv[1], argv[2].replace("-", "_"), argv[3:]
pos, flags, i = [], {}, 0
while i < len(rest):
    if rest[i] == "--yes":
        i += 1
    elif rest[i].startswith("--"):
        flags[rest[i][2:].replace("-", "_")] = rest[i + 1]; i += 2
    else:
        pos.append(rest[i]); i += 1
body = json.loads(sys.stdin.read()) if flags.get("data") == "-" else None


def page(items):
    p = int(flags.get("page", 1)); n = min(int(flags.get("per_page", 20)), PAGE_CAP)
    chunk = items[(p - 1) * n: p * n]
    nxt = p + 1 if p * n < len(items) else None
    out({"data": chunk, "pagination": {"page": p, "next": nxt, "count": len(items)}})


def new(obj):
    obj = dict(obj); obj["id"] = str(uuid.uuid4()); return obj


simple_lists = {"list_users": "users", "list_severities": "severities", "list_priorities": "priorities",
                "list_incident_roles": "incident_roles", "list_incident_types": "incident_types",
                "list_environments": "environments", "list_functionalities": "functionalities",
                "list_services": "services", "list_signals_webhook_targets": "webhook_targets",
                "list_runbook_actions": "runbook_actions", "list_teams": "teams", "list_runbooks": "runbooks"}
if op == "list_lifecycle_phases":
    out({"data": db.setdefault("lifecycle_phases", [])}); sys.exit()
if op in simple_lists:
    page(db.setdefault(simple_lists[op], [])); sys.exit()

team = pos[0] if pos else None
if op == "list_team_on_call_schedules":
    page(db["schedules"].get(team, [])); sys.exit()
if op == "get_team_on_call_schedule":
    s = next((s for s in db["schedules"].get(team, []) if s["id"] == pos[1]), None)
    if not s:
        fail("404 schedule")
    if flags.get("shift_time_window_end"):   # like the live API: only overrides that overlap the window
        import copy
        lo, hi = flags.get("shift_time_window_start", ""), flags["shift_time_window_end"]
        def iso_key(x):   # compare as instants; fixtures and the tool format offsets differently
            from datetime import datetime
            return datetime.fromisoformat(x.replace("Z", "+00:00"))
        s = copy.deepcopy(s)
        for rot in s.get("rotations") or []:
            rot["overrides"] = [o for o in rot.get("overrides") or []
                                if iso_key(o["start_time"]) < iso_key(hi) and (not lo or iso_key(o["end_time"]) > iso_key(lo))]
    out(s); sys.exit()
if op == "list_team_escalation_policies":
    page(db["policies"].get(team, [])); sys.exit()
if op == "list_team_signal_rules":
    page(db["rules"].get(team, [])); sys.exit()
if op == "get_runbook":
    r = next((r for r in db["runbooks"] if r["id"] == pos[0]), None)
    out(r) if r else fail("404 runbook"); sys.exit()

# ---- writes
def drop(items, key, value):
    for n, x in enumerate(items):
        if x.get(key) == value:
            del items[n]; save(); out({}); sys.exit()
    fail(f"404 {op} {value} not found")

if op in ("delete_severity", "delete_priority"):
    drop(db["severities" if op == "delete_severity" else "priorities"], "slug", pos[0])
org_deletes = {"delete_incident_role": "incident_roles", "delete_environment": "environments",
               "delete_functionality": "functionalities", "delete_service": "services",
               "delete_team": "teams", "delete_signals_webhook_target": "webhook_targets", "delete_runbook": "runbooks"}
if op in org_deletes:
    drop(db[org_deletes[op]], "id", pos[0])
team_deletes = {"delete_team_on_call_schedule": "schedules", "delete_team_escalation_policy": "policies",
                "delete_team_signal_rule": "rules"}
if op in team_deletes:
    drop(db[team_deletes[op]].get(pos[0], []), "id", pos[1])
if op == "delete_lifecycle_milestone":
    for ph in db.get("lifecycle_phases", []):
        if any(m["id"] == pos[0] for m in ph["milestones"]):
            ph["milestones"] = [m for m in ph["milestones"] if m["id"] != pos[0]]
            for n, m in enumerate(ph["milestones"]):   # like the live API: positions close up
                m["position"] = n
            save(); out({}); sys.exit()
    fail("404 milestone not found")

if body is None:
    fail(f"mock: unsupported op {op}")
if op in ("create_severity", "create_priority"):
    coll = "severities" if op == "create_severity" else "priorities"
    db[coll].append(body); save(); out(body); sys.exit()   # keyed by slug, no id
creates = {"create_incident_role": "incident_roles", "create_environment": "environments",
           "create_functionality": "functionalities", "create_service": "services",
           "create_signals_webhook_target": "webhook_targets"}
if op in creates:
    o = new(body); db[creates[op]].append(o); save(); out(o); sys.exit()
if op == "create_lifecycle_milestone":
    ph = next((p for p in db.get("lifecycle_phases", []) if p["id"] == body["phase_id"]), None)
    if not ph:
        fail("404 phase")
    if any(m.get("slug") == body.get("slug") for p in db["lifecycle_phases"] for m in p["milestones"]):
        fail("422 slug has already been taken")
    o = new(body); o.pop("phase_id")
    pos = body.get("position", len(ph["milestones"]))
    ph["milestones"].insert(pos, o)
    for i, m in enumerate(ph["milestones"]):
        m["position"] = i
    save(); out(o); sys.exit()
if op == "create_team":
    if body.get("invite_emails"):   # as the live API answered in testing
        fail('404 {"detail":"record not found"}')
    o = new({k: v for k, v in body.items() if k != "memberships"})
    o["memberships"] = [{"user": {"id": m["user_id"]},
                         "default_incident_role": {"id": m["incident_role_id"]} if m.get("incident_role_id") else None}
                        for m in body.get("memberships", [])]
    db["teams"].append(o); save(); out(o); sys.exit()
if op == "create_team_on_call_schedule":
    o = new({"name": body["name"], "description": body.get("description")})
    o["rotations"] = []
    for r in body["rotations"]:
        if any(m.get("user_id") is None and not m.get("create_unassigned_shifts") for m in r["members"]):
            fail("422 member without user_id")
        rot = new({k: v for k, v in r.items() if k != "members"})
        rot["members"] = [{"id": m.get("user_id")} for m in r["members"]]
        rot["overrides"] = []
        o["rotations"].append(rot)
    db["schedules"].setdefault(team, []).append(o); save(); out(o); sys.exit()
if op == "create_on_call_schedule_rotation_override":
    s = next(s for s in db["schedules"][team] if s["id"] == pos[1])
    r = next(r for r in s["rotations"] if r["id"] == pos[2])
    o = new(body); r["overrides"].append(o); save(); out(o); sys.exit()
if op == "create_team_escalation_policy":
    o = new(body); db["policies"].setdefault(team, []).append(o); save(); out(o); sys.exit()
if op == "update_team_escalation_policy":
    p = next(p for p in db["policies"][team] if p["id"] == pos[1])
    p.update(body); save(); out(p); sys.exit()
if op == "create_team_signal_rule":
    o = new({k: v for k, v in body.items() if k not in ("target_type", "target_id", "incident_type_id")})
    o["target"] = {"type": body["target_type"], "id": body["target_id"]}
    o["incident_type"] = {"id": body["incident_type_id"]} if body.get("incident_type_id") else None
    db["rules"].setdefault(team, []).append(o); save(); out(o); sys.exit()
if op == "create_runbook":
    actions = {a["id"]: a for a in db["runbook_actions"]}
    o = new({k: v for k, v in body.items() if k != "steps"})
    o["steps"] = []
    for st in body.get("steps", []):
        if st["action_id"] not in actions:
            fail("422 unknown action")
        o["steps"].append(dict(st, step_id=str(uuid.uuid4()), action=actions[st["action_id"]]))
    db["runbooks"].append(o); save(); out(o); sys.exit()
fail(f"mock: unsupported op {op}")
