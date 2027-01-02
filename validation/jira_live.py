"""Does the Jira connector agree with a live Jira Cloud site?

    python jira_live.py --out results/jira/live_seed1.json

It needs a test site whose plan has permission schemes (the Free plan has none), an administrator's
API token, and a second user with access to Jira. WARDOWL_JIRA_URL (https://example.atlassian.net),
WARDOWL_JIRA_EMAIL and WARDOWL_JIRA_TOKEN hold the site and the credentials. It creates three
company-managed projects with a permission scheme each, one issue security scheme, three groups, two
project roles, two custom fields and some issues, all with random rules. It asks Jira which issues each
user may browse (`permissions/check`) and compares that with the levels the connector reads. Then it
changes the rules, the roles and the issues, and compares again. It deletes only what it created, and
leaves every other project, scheme and group alone.

Jira applies changes late. For about eight minutes after a user joined a group, `permissions/check` gave
the old answer and the new one in turn. So the groups are filled once, and each comparison waits until
Jira has given the same answer for a while, whatever the connector says. One seed takes about 20 minutes.

Jira has no call that says whether another user may read a comment, so for comments the levels are
compared with what the comment was given.
"""

from __future__ import annotations

import argparse
import collections
import json
import os
import random
import time
from collections.abc import Callable
from typing import Any

import httpx

from wardowl import Hit, Subject
from wardowl.sync import Access, AccessLevels
from wardowl.sync.jira import JiraACL

API = "/rest/api/3"
FIELD = "com.atlassian.jira.plugin.system.customfieldtypes:"
# What the administrator needs to go on changing the project, whatever it allows others.
MINE = """ADMINISTER_PROJECTS BROWSE_PROJECTS CREATE_ISSUES EDIT_ISSUES DELETE_ISSUES SET_ISSUE_SECURITY
ASSIGN_ISSUES ASSIGNABLE_USER MODIFY_REPORTER ADD_COMMENTS"""
# Jira calls some holders by another name in a security level than in a permission scheme.
OTHER_NAMES = {
    "projectRole": "projectrole",
    "projectLead": "lead",
    "userCustomField": "userCF",
    "groupCustomField": "groupCF",
}


class Site:
    searched: Callable[[list[dict], dict[str, str]], dict[tuple[str, str], bool]] | None = None
    """Set by `sync_live.py`: who finds which issue, judged by searches instead of by the connector's answer."""

    def __init__(self, url: str, client: httpx.Client) -> None:
        self.url, self.client = url.rstrip("/"), client
        self.made: list[tuple[str, str]] = []  # what to delete, newest last
        self.refused: collections.Counter[str] = collections.Counter()
        self.settled: list[int] = []  # seconds until Jira's answers stopped changing, each time

    def send(self, method: str, path: str, **kwargs: Any) -> httpx.Response:
        for wait in (1, 2, 4, 8, 16, 32):
            r = self.client.request(method, self.url + API + path, **kwargs)
            if r.status_code not in (429, 502, 503):
                break
            time.sleep(float(r.headers.get("retry-after", wait)))
        return r

    def call(self, method: str, path: str, ok: tuple[int, ...] = (200, 201, 204), **kwargs: Any) -> Any:
        r = self.send(method, path, **kwargs)
        if r.status_code not in ok:
            raise RuntimeError(f"{method} {path}: HTTP {r.status_code}: {r.text[:600]}")
        return r.json() if r.content and r.status_code != 303 else None

    def make(self, kind: str, path: str, body: dict[str, Any], key: str = "id") -> str:
        made = str(self.call("POST", path, json=body)[key])
        self.made.append((kind, made))
        return made

    def member(self, group: str, user: str, inside: bool) -> None:
        if inside:  # 400: is a member already
            self.call("POST", "/group/user", ok=(201, 400), params={"groupId": group}, json={"accountId": user})
        else:
            self.call("DELETE", "/group/user", ok=(200, 400, 404), params={"groupId": group, "accountId": user})

    def put_on_screens(self, project: str, fields: list[str]) -> None:
        scheme = self.call("GET", "/issuetypescreenscheme/project", params={"projectId": project})["values"][0]
        scheme_id = scheme["issueTypeScreenScheme"]["id"]
        mapping = self.call("GET", "/issuetypescreenscheme/mapping", params={"issueTypeScreenSchemeId": scheme_id})
        screens: set[str] = set()
        for entry in mapping["values"]:
            for found in self.call("GET", "/screenscheme", params={"id": entry["screenSchemeId"]})["values"]:
                screens |= {str(screen) for screen in found["screens"].values()}
        for screen in sorted(screens):
            tab = self.call("GET", f"/screens/{screen}/tabs")[0]["id"]
            for field in fields:  # 400: it is there already
                path = f"/screens/{screen}/tabs/{tab}/fields"
                self.call("POST", path, ok=(200, 201, 400), json={"fieldId": field})

    def groups_of(self, user: str) -> set[str]:
        return {g["groupId"] for g in self.call("GET", "/user/groups", params={"accountId": user})}

    def may_browse(self, user: str, issues: list[str]) -> set[str]:
        asked = [{"permissions": ["BROWSE_PROJECTS"], "issues": [int(i) for i in issues], "projects": []}]
        body = {"accountId": user, "globalPermissions": [], "projectPermissions": asked}
        answer = self.call("POST", "/permissions/check", json=body)["projectPermissions"]
        return {str(i) for entry in answer if entry["permission"] == "BROWSE_PROJECTS" for i in entry["issues"]}

    def steady(self, users: list[str], issues: list[str], seconds: float) -> dict[str, set[str]]:
        """What Jira says each user may browse, once it has said the same for this long.

        After a change Jira mixes old and new answers for a while: minutes, after a change of a group.
        """
        started = since = time.monotonic()
        answer = {user: self.may_browse(user, issues) for user in users}
        while time.monotonic() - since < seconds:
            time.sleep(3)
            now = {user: self.may_browse(user, issues) for user in users}
            if now != answer:
                answer, since = now, time.monotonic()
            if time.monotonic() - started > 1800:
                raise RuntimeError("Jira's own answers did not settle in 30 minutes")
        self.settled.append(round(since - started))
        return answer

    def second_user(self, me: str) -> str:
        people, start = [], 0
        while page := self.call("GET", "/users/search", params={"startAt": start, "maxResults": 200}):
            people += [u["accountId"] for u in page if u.get("accountType") == "atlassian" and u.get("active")]
            start += len(page)
        others = set(people) - {me}
        if len(others) != 1:
            raise SystemExit(f"Found {len(others)} other people on the site, not 1. Pass --other <account id>.")
        return others.pop()

    def set_members(self, scheme: str, level: str, members: list[dict[str, str]]) -> None:
        path = f"/issuesecurityschemes/{scheme}"
        params = {"issueSecurityLevelId": level, "maxResults": 100}
        old = self.call("GET", f"{path}/members", params=params)["values"]
        for member in members:
            r = self.send("PUT", f"{path}/level/{level}/member", json={"members": [member]})
            if r.status_code == 400 and member["type"] in OTHER_NAMES:
                other = member | {"type": OTHER_NAMES[member["type"]]}
                r = self.send("PUT", f"{path}/level/{level}/member", json={"members": [other]})
            if r.status_code != 204:  # also when it is a member already
                self.refused[f"level member {member['type']}: HTTP {r.status_code}: {r.text[:160]}"] += 1
                old = [m for m in old if m["holder"].get("type") != member["type"]]
        for member in old:
            self.call("DELETE", f"{path}/level/{level}/member/{member['id']}", ok=(204, 404))

    def clean(self, since: int = 0) -> None:
        """Delete what it made, newest first, down to the first `since`."""
        paths = {
            "project": ("/project/{}", {"enableUndo": "false"}),
            "permission scheme": ("/permissionscheme/{}", {}),
            "security scheme": ("/issuesecurityschemes/{}", {}),
            "notification scheme": ("/notificationscheme/{}", {}),
            "field": ("/field/{}", {}),
            "role": ("/role/{}", {}),
        }
        left = []
        for kind, name in reversed(self.made[since:]):
            path, params = paths.get(kind, ("/group", {"groupId": name}))
            for wait in (0, 2, 5, 10, 20):  # some of these are let go in the background
                time.sleep(wait)
                r = self.send("DELETE", path.format(name), params=params)
                if r.status_code in (200, 204, 303, 404):
                    break
            else:
                left.append(f"{kind} {name}: HTTP {r.status_code}: {r.text[:200]}")
        del self.made[since:]
        print("not deleted:", left or "nothing", flush=True)


def run(site: Site, options: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--other", help="the second user's account id, if the site has more than two people")
    p.add_argument("--issues", type=int, default=40)
    p.add_argument("--levels", type=int, default=6, help="security levels")
    p.add_argument("--rounds", type=int, default=10)
    p.add_argument("--seeds", type=int, nargs="+", default=[1])
    p.add_argument("--wait", type=float, default=600, help="seconds to wait after the groups are filled")
    p.add_argument("--steady", type=float, default=45, help="seconds Jira's answers must stay the same")
    p.add_argument("--keep", action="store_true", help="leave what it created on the site")
    p.add_argument("--show", action="store_true", help="print some of Jira's answers as they came")
    p.add_argument("--out", help="write the counts and every difference here, as JSON")
    a = p.parse_args(options)
    stamp = time.strftime("%m%d%H%M%S")
    me = site.call("GET", "/myself")["accountId"]
    a.other = a.other or site.second_user(me)
    added_to: list[str] = []  # groups that give access to Jira, if the second user had none
    reports: list[dict[str, Any]] = []
    try:
        applications = site.call("GET", "/applicationrole")
        software = next((r for r in applications if r["key"] == "jira-software"), applications[0])
        if not {g["groupId"] for g in software["groupDetails"]} & site.groups_of(a.other):
            group = software["defaultGroupsDetails"][0]["groupId"]
            site.member(group, a.other, True)
            added_to.append(group)
            print("gave the second user access to Jira for this run")
        # Who is in which group is set once: a sync does not read it, and Jira takes minutes to apply it.
        groups = {}
        for n in "abc":
            name = f"wardowl-test-{stamp}-{n}"
            groups[site.make("group", "/group", {"name": name}, "groupId")] = name
        for n, group in enumerate(groups):
            site.member(group, me, True)  # so that the administrator sees comments shown to it
            if n < 2:
                site.member(group, a.other, True)
        print(f"waiting {a.wait:.0f} seconds for Jira to apply the groups", flush=True)
        time.sleep(a.wait)
        for seed in a.seeds:
            reports.append(compare(site, a, seed, me, groups, software["key"]))
            if not a.keep:
                site.clean(since=len(groups))
    finally:
        try:
            for group in added_to:
                site.member(group, a.other, False)
        finally:
            if not a.keep:
                site.clean()
    if a.out:
        with open(a.out, "w", encoding="utf-8") as f:
            json.dump(reports, f, indent=1, default=str)
    return any(report["differences"] for report in reports)


def compare(
    site: Site, a: argparse.Namespace, seed: int, me: str, group_names: dict[str, str], application: str
) -> dict[str, Any]:
    """Make projects and issues with random rules, change them every round, and compare after each change."""
    rng, stamp, groups = random.Random(seed), f"{time.strftime('%m%d%H%M%S')}", list(group_names)
    site.refused.clear()
    site.settled.clear()
    users = {"administrator": me, "other": a.other}
    jira, acl = JiraACL(site.client, site.url), AccessLevels(2)
    seen: collections.Counter[str] = collections.Counter()
    rules: collections.Counter[str] = collections.Counter()
    wrong: list[dict[str, Any]] = []
    without_levels = comments_checked = 0

    def show(what: str, answer: Any) -> None:
        if a.show:
            print("SHOW", what, json.dumps(answer)[:1500], flush=True)

    role_names = [f"wardowl test {stamp} {n}" for n in "12"]
    roles = [site.make("role", "/role", {"name": n, "description": "A test"}) for n in role_names]
    picks = []
    for name, kind, searcher in (
        ("people", "multiuserpicker", "userpickergroupsearcher"),
        ("groups", "multigrouppicker", "grouppickersearcher"),
    ):
        body = {"name": f"wardowl test {stamp} {name}", "type": FIELD + kind, "searcherKey": FIELD + searcher}
        r = site.send("POST", "/field", json=body)
        if r.status_code == 400:  # Jira chooses the searcher
            del body["searcherKey"]
        else:
            site.made.append(("field", r.json()["id"]))
            picks.append(r.json()["id"])
            continue
        picks.append(site.make("field", "/field", body))
    people_field, group_field = picks
    level_bodies = [
        {"name": f"Level {n}", "description": "A test", "members": [{"type": "user", "parameter": me}]}
        for n in range(1, a.levels + 1)
    ]
    scheme_body = {"name": f"wardowl test {stamp}", "description": "A test", "levels": level_bodies}
    security = site.make("security scheme", "/issuesecurityschemes", scheme_body)
    levels = [str(level["id"]) for level in site.call("GET", f"/issuesecurityschemes/{security}")["levels"]]
    # Without any events, so that the test sends nobody an email.
    body = {"name": f"wardowl test {stamp}", "description": "A test", "notificationSchemeEvents": []}
    silence = site.make("notification scheme", "/notificationscheme", body)
    always = [{"permission": name, "holder": {"type": "user", "parameter": me}} for name in MINE.split()]
    always.append({"permission": "ASSIGNABLE_USER", "holder": {"type": "user", "parameter": a.other}})
    projects: list[dict[str, str]] = []
    for n in "123":
        body = {"name": f"wardowl test {stamp} {n}", "description": "A test", "permissions": always}
        scheme = site.make("permission scheme", "/permissionscheme", body)
        body = {
            "key": f"W{stamp[-7:]}{'ABC'[int(n) - 1]}",
            "name": f"wardowl test {stamp} {n}",
            "projectTypeKey": "software",
            "leadAccountId": me,
            "permissionScheme": int(scheme),
            "issueSecurityScheme": int(security),
            "notificationScheme": int(silence),
        }
        project = site.make("project", "/project", body)
        details = site.call("GET", f"/project/{project}")
        show("project", {k: details.get(k) for k in ("style", "simplified", "projectTypeKey", "issueTypes")})
        kinds = {bool(t["subtask"]): str(t["id"]) for t in reversed(details["issueTypes"])}
        projects.append({"id": project, "scheme": scheme, "type": kinds[False], "subtask": kinds.get(True, "")})

    for project in projects:
        site.put_on_screens(project["id"], picks)
    body = {"associationContexts": [{"type": "PROJECT_ID", "identifier": int(p["id"])} for p in projects]}
    body["fields"] = [{"type": "FIELD_ID", "identifier": field} for field in picks]
    site.call("PUT", "/field/association", json=body)

    holders: list[dict[str, str]] = [
        {"type": "user", "parameter": a.other},
        *({"type": "group", "value": g} for g in groups),
        *({"type": "projectRole", "parameter": r} for r in roles),
        {"type": "applicationRole"},
        {"type": "applicationRole", "parameter": application},
        {"type": "assignee"},
        {"type": "reporter"},
        {"type": "projectLead"},
        {"type": "userCustomField", "parameter": people_field},
        {"type": "groupCustomField", "parameter": group_field},
        {"type": "anyone"},
    ]

    # Most rules name one holder only. With several, one that is read wrongly can hide behind another.
    # A deck gives every kind its turn, and roles a second one, since they hold both people and groups.
    deck: list[dict[str, str]] = []

    def some() -> list[dict[str, str]]:
        chosen: list[dict[str, str]] = []
        for _ in range(rng.choice([0, 1, 1, 1, 1, 1, 1, 2])):
            if not deck:
                deck.extend([*holders, *(h for h in holders if h["type"] == "projectRole")])
                rng.shuffle(deck)
            if (holder := deck.pop()) not in chosen:
                chosen.append(holder)
        return chosen

    def shuffle_project(project: dict[str, str]) -> None:
        # Half the time the project is open to all, so that the security levels decide.
        browse = [{"type": "applicationRole"}] if rng.random() < 0.5 else some()
        grants = [*always, *({"permission": "BROWSE_PROJECTS", "holder": h} for h in browse)]
        body = {"name": f"wardowl test {stamp} {project['id']}", "permissions": grants}
        r = site.send("PUT", f"/permissionscheme/{project['scheme']}", json=body)
        if r.status_code != 200:
            site.refused[f"permission scheme: HTTP {r.status_code}: {r.text[:160]}"] += 1
        site.call("PUT", f"/project/{project['id']}", json={"leadAccountId": rng.choice([me, a.other])})
        for role in roles:
            through = rng.choice(["group", "group", "person", "nobody"])
            actors = {
                "atlassian-user-role-actor": [me, a.other] if through == "person" else [me],
                "atlassian-group-role-actor-id": [rng.choice(groups)] if through == "group" else [],
            }
            site.call("PUT", f"/project/{project['id']}/role/{role}", json={"categorisedActors": actors})

    def shuffle_level(level: str) -> None:
        # Here a group is given by its name, and Jira answers with its id.
        chosen = [{**h, "parameter": group_names.get(h.get("value", ""), h.get("parameter", ""))} for h in some()]
        members = [{k: v for k, v in h.items() if k != "value" and v} for h in chosen]
        site.set_members(security, level, [{"type": "user", "parameter": me}, *members])

    def facts(subtask: bool = False) -> dict[str, Any]:
        values: dict[str, Any] = {
            "assignee": rng.choice([None, {"accountId": me}, {"accountId": a.other}]),
            "reporter": {"accountId": rng.choice([me, a.other])},
            people_field: [{"accountId": u} for u in rng.sample([me, a.other], rng.randint(0, 2))],
            group_field: [{"groupId": g} for g in rng.sample(groups, rng.randint(0, 2))],
        }
        if not subtask:  # a subtask takes its parent's level
            values["security"] = rng.choice([None, *({"id": level} for level in levels)])
        return values

    def write(method: str, path: str, fields: dict[str, Any]) -> Any:
        """Write the issue, leaving out a field that Jira refuses."""
        for _ in range(6):
            r = site.send(method, path, json={"fields": fields})
            if r.status_code in (200, 201, 204):
                return r.json() if r.content else None
            bad = [f for f in r.json().get("errors", {}) if f in fields] if r.status_code == 400 else []
            if not bad:
                raise RuntimeError(f"{method} {path}: HTTP {r.status_code}: {r.text[:600]}")
            for field in bad:
                site.refused[f"issue field {field}: {r.json()['errors'][field][:120]}"] += 1
                del fields[field]
        raise RuntimeError(f"{method} {path}: Jira refused every try")

    issues: list[dict[str, Any]] = []
    shown: dict[str, dict[str, tuple[str, str] | None]] = {}
    for n in range(a.issues):
        project = rng.choice(projects)
        parents = [i for i in issues if i["project"] is project and not i["subtask"]]
        subtask = bool(project["subtask"] and parents and rng.random() < 0.25)
        fields = facts(subtask) | {"project": {"id": project["id"]}, "summary": f"Issue {n}"}
        fields["issuetype"] = {"id": project["subtask" if subtask else "type"]}
        if subtask:
            fields["parent"] = {"id": rng.choice(parents)["id"]}
        made = write("POST", "/issue", fields)
        issues.append({"id": str(made["id"]), "project": project, "subtask": subtask})

    for issue in issues[:6]:
        shown[issue["id"]] = {}
    # Roles come first, so that the administrator holds them when the comments are written.
    for project in projects:
        shuffle_project(project)
    for issue_id, of_issue in shown.items():
        for shown_to in (None, ("group", groups[0]), ("role", roles[0])):
            text = {"type": "text", "text": "A comment"}
            body = {"body": {"type": "doc", "version": 1, "content": [{"type": "paragraph", "content": [text]}]}}
            if shown_to is not None:
                by = {"value": role_names[0]} if shown_to[0] == "role" else {"identifier": shown_to[1]}
                body["visibility"] = {"type": shown_to[0], **by}
            r = site.send("POST", f"/issue/{issue_id}/comment", json=body)
            if r.status_code == 400 and "GROUP_VISIBILITY" in r.text:  # switched off for the site
                site.refused[f"comment shown to a group: HTTP 400: {r.text[:160]}"] += 1
                continue
            if r.status_code != 201:
                raise RuntimeError(f"comment on {issue_id}: HTTP {r.status_code}: {r.text[:600]}")
            of_issue[str(r.json()["id"])] = shown_to
    names = [i["id"] for i in issues]

    for round_ in range(a.rounds):
        for project in projects:
            shuffle_project(project)
        for level in levels:
            shuffle_level(level)
        for issue in rng.sample(issues, len(issues) // 4) if round_ else []:
            write("PUT", f"/issue/{issue['id']}", facts(issue["subtask"]))
        allowed = site.steady([*users.values()], names, a.steady)
        if round_ < 2:
            path = f"/project/{projects[0]['id']}"
            show("permission scheme", site.call("GET", f"{path}/permissionscheme", params={"expand": "permissions"}))
            show("members", site.call("GET", "/issuesecurityschemes/level/member", params={"schemeId": security}))
            show("issue", site.call("GET", f"/issue/{names[0]}", params={"fields": ",".join(facts(False))})["fields"])
        told = site.searched(issues, users) if site.searched else {}
        found = jira.access_many(names)
        for name, user in users.items():
            subject = Subject(user, {*site.groups_of(user), "class:logged-in"})
            for issue in issues:
                of_issue = found[issue["id"]]
                hit = Hit(issue["id"], "", 1.0, acl.with_access({}, of_issue))
                ours = told.get((issue["id"], name), acl.authorizer().check(subject, [hit])[0])
                theirs = issue["id"] in allowed[user]
                seen[f"{name} {'reads' if theirs else 'does not read'}"] += 1
                project_only = Hit(issue["id"], "", 1.0, acl.with_access({}, of_issue[:1]))
                without_levels += acl.authorizer().check(subject, [project_only])[0] != theirs
                if ours != theirs:
                    what = "OVER-GRANT" if ours else "kept out"
                    wrong.append({"round": round_, "user": name, "what": what, **issue, "levels": str(of_issue)})
        reading = {
            p["id"]: site.call("GET", f"/project/{p['id']}/permissionscheme?expand=permissions") for p in projects
        }
        for answer in reading.values():
            for grant in answer["permissions"]:
                rules[f"project {grant['holder']['type']}"] += grant["permission"] == "BROWSE_PROJECTS"
        for member in site.call("GET", f"/issuesecurityschemes/{security}/members?maxResults=100")["values"]:
            rules[f"level {member['holder']['type']}"] += 1
        for issue_id, of_issue in shown.items():
            project_id = next(i["project"]["id"] for i in issues if i["id"] == issue_id)
            actors = site.call("GET", f"/project/{project_id}/role/{roles[0]}")["actors"]
            holds = Access(
                [x["actorUser"]["accountId"] for x in actors if "actorUser" in x],
                [x["actorGroup"]["groupId"] for x in actors if "actorGroup" in x],
            )
            given = {"group": Access(groups=[groups[0]]), "role": holds}
            comments = jira.comments(issue_id)
            for comment, shown_to in of_issue.items():
                want = (*found[issue_id], *([given[shown_to[0]]] if shown_to else []))
                comments_checked += 1
                if comments.get(comment) != want:
                    what = f"comment: {comments.get(comment)} instead of {want}"
                    wrong.append({"round": round_, "what": what, "issue": issue_id, "shown to": shown_to})
        print("round", round_, dict(seen), "differences", len(wrong), flush=True)
    report = {"seed": seed, "rounds": a.rounds, "issues": a.issues, "compared": dict(seen)}
    report |= {"comments compared": comments_checked, "rules": {k: v for k, v in sorted(rules.items()) if v}}
    report |= {"answers wrong if security levels were ignored": without_levels}
    report |= {"seconds until Jira's answers were steady": list(site.settled)}
    report |= {"changes Jira refused": dict(site.refused), "differences": wrong}
    print(json.dumps(report, indent=1, default=str), flush=True)
    return report


if __name__ == "__main__":
    url, email, token = (os.environ[f"WARDOWL_JIRA_{n}"] for n in ("URL", "EMAIL", "TOKEN"))
    raise SystemExit(run(Site(url, httpx.Client(auth=(email, token), timeout=60))))
