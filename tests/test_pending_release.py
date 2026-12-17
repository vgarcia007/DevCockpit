import json
import sqlite3
import subprocess
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

from app.github import GitHubCliClient, GitHubError
from app.models import Issue, Pull, Release, Repository, make_session
from app.sync import pending_release_state, release_commit_range
from app.web import create_app, is_pending_release_issue, pending_release_counts, pending_release_sets


def pull_payload(number, *, merged_at="2026-12-01T00:00:00Z", base="main", sha="m"):
    """Default to a per-PR merge commit; pass sha=None to omit the merge commit."""
    return {"number": number, "merged_at": merged_at, "base": {"ref": base},
            "merge_commit_sha": None if sha is None else (f"m{number}" if sha == "m" else sha)}


def release_payload(tag, published_at, draft=False, prerelease=False):
    return {"tag_name": tag, "published_at": published_at, "draft": draft, "prerelease": prerelease}


class CompareClient:
    def __init__(self, response):
        self.response = response
        self.calls = []

    def get(self, path, **params):
        self.calls.append((path, params))
        if isinstance(self.response, GitHubError):
            raise self.response
        return self.response


class ReleaseState:
    def __init__(self):
        now = datetime(2026, 12, 16, tzinfo=timezone.utc)
        stamp = (now - timedelta(days=5)).isoformat().replace("+00:00", "Z")
        self.releases = [{"id": 30, "name": "v1", "tag_name": "v1",
                          "html_url": "https://github.com/acme/one/releases/tag/v1",
                          "created_at": stamp, "published_at": stamp, "body": None,
                          "draft": False, "prerelease": False, "author": {"login": "alice"}}]
        self.tags = [{"name": "v1", "commit": {"sha": "t1"}}]
        self.compare = {"status": "ahead", "total_commits": 2,
                        "commits": [{"sha": "m20"}, {"sha": "c2"}]}
        self.relations = {"PRN20": [10], "PRN21": [], "PRN22": []}

    def publish_v2(self):
        stamp = (datetime(2026, 12, 16, tzinfo=timezone.utc) - timedelta(days=1)).isoformat().replace("+00:00", "Z")
        self.releases.insert(0, {"id": 31, "name": "v2", "tag_name": "v2",
                                 "html_url": "https://github.com/acme/one/releases/tag/v2",
                                 "created_at": stamp, "published_at": stamp, "body": None,
                                 "draft": False, "prerelease": False, "author": {"login": "alice"}})
        self.tags.insert(0, {"name": "v2", "commit": {"sha": "t2"}})
        self.compare = {"status": "identical", "total_commits": 0, "commits": []}


ISSUES = [{"id": 10, "number": 10, "title": "Shipped fix", "body": None,
           "html_url": "https://github.com/acme/one/issues/10", "state": "closed", "state_reason": "completed",
           "user": {"login": "bob"}, "assignees": [], "labels": [], "milestone": None,
           "created_at": "2026-11-01T00:00:00Z", "updated_at": "2026-12-01T00:00:00Z", "closed_at": "2026-12-01T00:00:00Z"},
          {"id": 11, "number": 11, "title": "Not planned", "body": None,
           "html_url": "https://github.com/acme/one/issues/11", "state": "closed", "state_reason": "not_planned",
           "user": {"login": "bob"}, "assignees": [], "labels": [], "milestone": None,
           "created_at": "2026-11-01T00:00:00Z", "updated_at": "2026-12-01T00:00:00Z", "closed_at": "2026-12-01T00:00:00Z"},
          {"id": 12, "number": 12, "title": "Still open", "body": None,
           "html_url": "https://github.com/acme/one/issues/12", "state": "open", "state_reason": None,
           "user": {"login": "bob"}, "assignees": [], "labels": [], "milestone": None,
           "created_at": "2026-11-01T00:00:00Z", "updated_at": "2026-12-01T00:00:00Z", "closed_at": None}]

PULLS = [{"id": 20, "node_id": "PRN20", "number": 20, "title": "PR 20", "body": None,
          "html_url": "https://github.com/acme/one/pull/20", "state": "closed",
          "user": {"login": "bob"}, "draft": False, "created_at": "2026-11-01T00:00:00Z",
          "updated_at": "2026-12-10T00:00:00Z", "closed_at": "2026-12-10T00:00:00Z",
          "merged_at": "2026-12-10T00:00:00Z", "base": {"ref": "main"},
          "head": {"ref": "head-20", "sha": "h20"}, "merge_commit_sha": "m20"},
         {"id": 21, "node_id": "PRN21", "number": 21, "title": "PR 21", "body": None,
          "html_url": "https://github.com/acme/one/pull/21", "state": "closed",
          "user": {"login": "bob"}, "draft": False, "created_at": "2026-11-01T00:00:00Z",
          "updated_at": "2026-12-10T00:00:00Z", "closed_at": "2026-12-10T00:00:00Z",
          "merged_at": "2026-12-10T00:00:00Z", "base": {"ref": "dev"},
          "head": {"ref": "head-21", "sha": "h21"}, "merge_commit_sha": "m21"},
         {"id": 22, "node_id": "PRN22", "number": 22, "title": "PR 22", "body": None,
          "html_url": "https://github.com/acme/one/pull/22", "state": "open",
          "user": {"login": "bob"}, "draft": False, "created_at": "2026-12-12T00:00:00Z",
          "updated_at": "2026-12-12T00:00:00Z", "closed_at": None, "merged_at": None,
          "base": {"ref": "main"}, "head": {"ref": "head-22", "sha": "h22"}, "merge_commit_sha": None}]


def test_pending_release_state_uses_tags_commits_and_pulls():
    pulls = [pull_payload(1), pull_payload(2, sha=None), pull_payload(3, base="dev"),
             {"number": 4, "merged_at": None, "base": {"ref": "main"}, "merge_commit_sha": "m4"}]

    # Without a published release every merged default-branch change is pending.
    result = pending_release_state(CompareClient(None), "/repos/acme/one", pulls, [], "main", {})
    assert result == {"state": "ok", "reason": "no_release", "pending_pulls": [1]}

    # Draft and prerelease releases are ignored, also when they are the newest.
    result = pending_release_state(CompareClient(None), "/repos/acme/one", pulls,
                                   [release_payload("v1", "2026-12-10", draft=True),
                                    release_payload("v2", "2026-12-15", prerelease=True)], "main", {})
    assert result["reason"] == "no_release"

    # The newest published release's tag defines the compared commit range.
    client = CompareClient({"status": "ahead", "total_commits": 2,
                            "commits": [{"sha": "m1"}, {"sha": "c2"}]})
    result = pending_release_state(client, "/repos/acme/one", pulls,
                                   [release_payload("v1", "2026-12-10"),
                                    release_payload("v9", "2026-12-15", draft=True)], "main",
                                   {"v1": "t1", "v9": "t9"})
    assert result == {"state": "ok", "reason": None, "pending_pulls": [1]}
    assert client.calls[0][0] == "/repos/acme/one/compare/t1...main"

    # Only merge commits inside the range are pending; identical and behind ranges are empty.
    for status in ("identical", "behind"):
        result = pending_release_state(CompareClient({"status": status, "total_commits": 0, "commits": []}),
                                       "/repos/acme/one", pulls, [release_payload("v1", "2026-12-10")],
                                       "main", {"v1": "t1"})
        assert result == {"state": "ok", "reason": None, "pending_pulls": []}, status

    # Unresolvable tags, diverged history and API errors must not look like zero pending.
    result = pending_release_state(CompareClient(None), "/repos/acme/one", pulls,
                                   [release_payload("v1", "2026-12-10")], "main", {})
    assert result == {"state": "unknown", "reason": "Release tag commits are unavailable."}
    result = pending_release_state(CompareClient(None), "/repos/acme/one", pulls,
                                   [release_payload("v1", "2026-12-10")], "main", {"other": "t0"})
    assert result == {"state": "unknown", "reason": "Release tag v1 could not be resolved to a commit."}
    result = pending_release_state(CompareClient({"status": "diverged", "total_commits": 1, "commits": []}),
                                   "/repos/acme/one", pulls, [release_payload("v1", "2026-12-10")],
                                   "main", {"v1": "t1"})
    assert result["state"] == "unknown" and "diverged" in result["reason"]
    result = pending_release_state(CompareClient(GitHubError("Compare failed", 500)),
                                   "/repos/acme/one", pulls, [release_payload("v1", "2026-12-10")],
                                   "main", {"v1": "t1"})
    assert result["state"] == "unknown" and "Compare failed" in result["reason"]


class PagingCompareClient:
    def __init__(self, pages):
        self.pages = pages
        self.calls = []

    def get(self, path, **params):
        self.calls.append(params)
        return self.pages[params["page"] - 1]


def test_release_commit_range_paginates_the_compare_result():
    client = PagingCompareClient([
        {"status": "ahead", "total_commits": 3, "commits": [{"sha": "a"}, {"sha": "b"}]},
        {"status": "ahead", "total_commits": 3, "commits": [{"sha": "c"}]},
    ])
    status, commits = release_commit_range(client, "/repos/acme/one", "t1", "main")
    assert status == "ahead" and [commit["sha"] for commit in commits] == ["a", "b", "c"]
    assert [call["page"] for call in client.calls] == [1, 2]
    assert all(call["per_page"] == 250 for call in client.calls)


def test_issue_is_pending_release_when_closed_completed_and_pr_unreleased():
    ok = {"state": "ok", "reason": None, "pending_pulls": [20]}
    repos = [SimpleNamespace(name="One", pending_release=ok),
             SimpleNamespace(name="Two", pending_release={"state": "unknown", "reason": "x"}),
             SimpleNamespace(name="Three", pending_release=None)]
    sets = pending_release_sets(repos)
    assert sets == {"One": {20}, "Two": None, "Three": None}

    def issue(related, **overrides):
        row = {"state": "closed", "state_reason": "completed", "repository_name": "One", "related_pulls": related}
        row.update(overrides)
        return SimpleNamespace(**row)

    assert is_pending_release_issue(issue([{"number": 20, "state": "merged"}]), sets)
    assert is_pending_release_issue(issue([{"number": 21, "state": "merged"},
                                           {"number": 20, "state": "merged"}]), sets)
    # Cross-repository PR reference resolves against the PR's repository.
    assert is_pending_release_issue(issue([{"number": 20, "state": "merged", "repository": "One"}],
                                          repository_name="Other"), sets)
    assert not is_pending_release_issue(issue([{"number": 20, "state": "merged"}], state="open"), sets)
    assert not is_pending_release_issue(issue([{"number": 20, "state": "merged"}], state_reason="not_planned"), sets)
    assert not is_pending_release_issue(issue([{"number": 20, "state": "merged"}], state_reason=None), sets)
    assert not is_pending_release_issue(issue([{"number": 21, "state": "merged"}]), sets)
    assert not is_pending_release_issue(issue([{"number": 20, "state": "open"}]), sets)
    assert not is_pending_release_issue(issue([]), sets)
    # A merged PR in a repository whose evaluation is unknown is no evidence.
    assert not is_pending_release_issue(issue([{"number": 20, "state": "merged", "repository": "Two"}]), sets)
    # Personal draft rows without a state_reason attribute are not pending.
    assert not is_pending_release_issue(SimpleNamespace(state="closed", repository_name="One",
                                                        related_pulls=[{"number": 20, "state": "merged"}]), sets)


def test_pending_release_counts_are_per_repository_and_only_for_available_evaluations():
    repos = [SimpleNamespace(name="One", pending_release={"state": "ok", "reason": None, "pending_pulls": [20]}),
             SimpleNamespace(name="Two", pending_release={"state": "unknown",
                                                          "reason": "Release tag commits are unavailable."}),
             SimpleNamespace(name="Three", pending_release=None)]

    def issue(number, related, repository="One"):
        return SimpleNamespace(repository_name=repository, number=number, state="closed",
                               state_reason="completed", related_pulls=related)

    counts = pending_release_counts([
        issue(1, [{"number": 20, "state": "merged"}]),
        issue(2, [{"number": 21, "state": "merged"}]),
        issue(3, [{"number": 20, "state": "open"}]),
        issue(4, [{"number": 20, "state": "merged"}], repository="Two"),
        issue(5, [{"number": 20, "state": "merged"}], repository="Three"),
        SimpleNamespace(repository_name="Personal · alice", number=None, state="closed",
                        related_pulls=[{"number": 20, "state": "merged"}]),
    ], repos)
    assert counts["One"] == {"available": True, "reason": None, "count": 1}
    assert counts["Two"] == {"available": False, "reason": "Release tag commits are unavailable.", "count": 0}
    assert counts["Three"] == {"available": False, "reason": None, "count": 0}


def test_existing_database_gains_pending_release_columns(tmp_path):
    path = tmp_path / "old.sqlite"
    with sqlite3.connect(path) as connection:
        connection.execute("""CREATE TABLE repositories (
            name VARCHAR PRIMARY KEY, full_name VARCHAR, github_url VARCHAR, project_number INTEGER,
            project_state VARCHAR, error TEXT, last_sync DATETIME)""")
        connection.execute("""INSERT INTO repositories VALUES
            ('One', 'acme/one', 'https://github.com/acme/one', NULL, 'unavailable', NULL, NULL)""")
        connection.execute("""CREATE TABLE issues (
            github_id INTEGER PRIMARY KEY, repository_name VARCHAR, number INTEGER, title TEXT, body TEXT,
            url VARCHAR, state VARCHAR, author VARCHAR, assignees JSON, labels JSON, milestone VARCHAR,
            created_at DATETIME, updated_at DATETIME, closed_at DATETIME, workflow VARCHAR,
            workflow_state VARCHAR, priority VARCHAR, priority_state VARCHAR,
            project_item_id VARCHAR, related_pulls JSON)""")
        connection.execute("""CREATE TABLE pulls (
            github_id INTEGER PRIMARY KEY, repository_name VARCHAR, number INTEGER, title TEXT, body TEXT,
            url VARCHAR, author VARCHAR, assignees JSON, requested_reviewers JSON, reviews JSON,
            draft BOOLEAN, state VARCHAR, merged BOOLEAN, created_at DATETIME, updated_at DATETIME,
            closed_at DATETIME, merged_at DATETIME, base_branch VARCHAR, head_branch VARCHAR,
            head_sha VARCHAR, mergeable BOOLEAN, mergeable_state VARCHAR, ci_state VARCHAR,
            review_state VARCHAR, related_issues JSON)""")
    sessions = make_session(path)
    with sessions() as session:
        session.get(Repository, "One").pending_release = {"state": "ok", "pending_pulls": [20]}
        session.add(Issue(github_id=10, repository_name="One", number=10, title="t", url="u",
                          state="closed", state_reason="completed", created_at=datetime(2026, 1, 1),
                          updated_at=datetime(2026, 1, 1)))
        session.add(Pull(github_id=20, repository_name="One", number=20, title="p", url="p",
                         author=None, assignees=[], requested_reviewers=[], reviews=[], draft=False,
                         state="merged", merged=True, created_at=datetime(2026, 1, 1),
                         updated_at=datetime(2026, 1, 1), merged_at=datetime(2026, 1, 2),
                         base_branch="main", head_branch="work", head_sha="h",
                         merge_commit_sha="m20", ci_state="Unknown", review_state="Merged",
                         related_issues=[]))
        session.commit()
    with make_session(path)() as session:
        assert session.get(Repository, "One").pending_release == {"state": "ok", "pending_pulls": [20]}
        assert session.get(Issue, 10).state_reason == "completed"
        assert session.get(Pull, 20).merge_commit_sha == "m20"


def test_releases_table_and_issues_filter_share_the_same_evaluation(tmp_path):
    config = tmp_path / "config.yml"
    config.write_text("""github:
  organization: acme
  username: alice
repositories:
  - name: One
    url: /acme/one
  - name: Two
    url: /acme/two
team:
  - github: alice
    name: Alice
""", encoding="utf-8")
    database = tmp_path / "pending.sqlite"
    app = create_app(config_path=config, database_path=database, auto_sync=False)
    now = datetime.now(timezone.utc)
    with make_session(database)() as session:
        one = session.get(Repository, "One")
        two = session.get(Repository, "Two")
        one.pending_release = {"state": "ok", "reason": None, "pending_pulls": [20]}
        two.pending_release = {"state": "unknown", "reason": "Release tag commits are unavailable."}
        session.add(Release(github_id=30, repository_name="One", tag="v1",
                            url="https://github.com/acme/one/releases/tag/v1",
                            created_at=now - timedelta(days=5), published_at=now - timedelta(days=5),
                            draft=False, prerelease=False))
        for number, title, reason, related in ((10, "Pending work", "completed",
                                                [{"number": 20, "state": "merged", "repository": "One"}]),
                                               (11, "Not planned work", "not_planned",
                                                [{"number": 20, "state": "merged", "repository": "One"}]),
                                               (12, "Open work", None, [])):
            session.add(Issue(github_id=number, repository_name="One", number=number, title=title,
                              url=f"https://github.com/acme/one/issues/{number}", state="closed" if reason else "open",
                              state_reason=reason, related_pulls=related, created_at=now, updated_at=now,
                              closed_at=now if reason else None))
        session.commit()

    with app.test_client() as client:
        releases = client.get("/releases").get_data(as_text=True)
        status_section = releases.split('id="release-status-heading"', 1)[1].split("</section>", 1)[0]
        assert "<th>Pending Issues</th>" in status_section
        one_row = status_section.split(">One</a>", 1)[1].split("</tr>", 1)[0]
        assert '<a href="/issues?repo=One&amp;pending_release=1" title="Merged on the default branch but not yet part of a published release.">1</a>' in one_row
        two_row = status_section.split(">Two</a>", 1)[1].split("</tr>", 1)[0]
        assert '<span class="zero-value" title="Release tag commits are unavailable.">—</span>' in two_row
        # The Releases filter does not hide the per-project overview.
        filtered = client.get("/releases?repo=Two").get_data(as_text=True)
        assert ">One</a>" in filtered.split('id="release-status-heading"', 1)[1]

        page = client.get("/issues?pending_release=1").get_data(as_text=True)
        assert "Pending work" in page
        assert "Not planned work" not in page and "Open work" not in page
        assert '<option value="1" selected>Pending release</option>' in page
        assert '<option value="closed" selected>Closed</option>' in page
        assert 'href="/issues?pending_release=1"' in page  # Quick link.
        # The filter combines with the other existing filters.
        assert "Pending work" in client.get("/issues?repo=One&pending_release=1").get_data(as_text=True)
        assert "Pending work" not in client.get("/issues?repo=Two&pending_release=1").get_data(as_text=True)
        assert "Pending work" in client.get("/issues?pending_release=1&q=pending").get_data(as_text=True)
        assert "Pending work" not in client.get("/issues?pending_release=1&state=open").get_data(as_text=True)
        assert "Pending work" not in client.get("/issues?pending_release=1&member=nobody").get_data(as_text=True)
        # Without the filter the default state remains open.
        default = client.get("/issues").get_data(as_text=True)
        assert "Pending work" not in default
        assert '<option value="open" selected>Open</option>' in default


def make_api_handler(state):
    def handler(request):
        path = request.url.path
        if path == "/user":
            return CliResponse(200, json={"login": "alice"})
        if path == "/search/issues":
            return CliResponse(200, json={"total_count": 0, "incomplete_results": False, "items": []})
        if path == "/graphql":
            variables = json.loads(request.content)["variables"]
            if "ids" in variables:
                nodes = []
                for node_id in variables["ids"]:
                    refs = state.relations.get(node_id)
                    if refs is None:
                        nodes.append(None)
                        continue
                    number = next((p["number"] for p in PULLS if p["node_id"] == node_id), None)
                    nodes.append({"id": node_id, "number": number,
                                  "closingIssuesReferences": {
                                      "nodes": [{"number": n, "repository": {"nameWithOwner": "acme/one"}}
                                                for n in refs],
                                      "pageInfo": {"hasNextPage": False, "endCursor": None}}})
                return CliResponse(200, json={"data": {"nodes": nodes}})
            return CliResponse(200, json={"data": {}})
        if path == "/repos/acme/one":
            return CliResponse(200, json={"html_url": "https://github.com/acme/one", "default_branch": "main"})
        if path == "/repos/acme/one/issues":
            return CliResponse(200, json=ISSUES)
        if path.startswith("/repos/acme/one/issues/"):
            number = int(path.split("/")[-1])
            issue = next((i for i in ISSUES if i["number"] == number), None)
            return CliResponse(200, json=issue) if issue else CliResponse(404, json={"message": "Not Found"})
        if path == "/repos/acme/one/pulls":
            return CliResponse(200, json=PULLS)
        if path == "/repos/acme/one/releases":
            return CliResponse(200, json=state.releases)
        if path == "/repos/acme/one/tags":
            return CliResponse(200, json=state.tags)
        if path.startswith("/repos/acme/one/compare/"):
            return CliResponse(200, json=state.compare)
        if path.startswith("/repos/acme/one/pulls/"):
            parts = path.split("/")
            number = int(parts[5])
            if parts[6:7] in (["reviews"], ["commits"]):
                return CliResponse(200, json=[])
            pull = next((p for p in PULLS if p["number"] == number), None)
            if pull is None:
                return CliResponse(404, json={"message": "Not Found"})
            detail = dict(pull, assignees=[], requested_reviewers=[], mergeable=True,
                          mergeable_state="clean", base={**pull["base"], "sha": "b20"})
            return CliResponse(200, json=detail)
        if path == "/repos/acme/one/branches":
            return CliResponse(200, json=[{"name": "main", "commit": {"sha": "t2"}}])
        if path == "/repos/acme/one/commits":
            return CliResponse(200, json=[])
        if path.startswith("/repos/acme/one/commits/"):
            return CliResponse(200, json={"total_count": 0, "check_runs": [], "statuses": []})
        raise AssertionError(path)
    return handler


class CliResponse:
    def __init__(self, status_code, json):
        self.status_code = status_code
        self.payload = json


def test_sync_marks_pending_issues_and_a_new_release_clears_them(tmp_path, monkeypatch):
    import app.sync as sync_module
    state = ReleaseState()

    def runner(args, **kwargs):
        path = "/graphql" if args[2] == "graphql" else "/" + args[2].lstrip("/")
        request = SimpleNamespace(url=SimpleNamespace(path=path),
                                  content=(kwargs.get("input") or "").encode())
        response = make_api_handler(state)(request)
        if response.status_code >= 400:
            raise subprocess.CalledProcessError(1, args, stderr="gh: Not Found (HTTP 404)")
        return subprocess.CompletedProcess(args, 0,
                                           f'HTTP/2.0 200 OK\nETag: "p-{path}"\n\n{json.dumps(response.payload)}', "")

    monkeypatch.setattr(sync_module, "GitHubCliClient", lambda **kwargs: GitHubCliClient(runner=runner, **kwargs))
    config = tmp_path / "config.yml"
    config.write_text("""github:
  organization: acme
  username: alice
repositories:
  - name: One
    url: /acme/one
team:
  - github: alice
    name: Alice
sync:
  interval_seconds: 60
""", encoding="utf-8")
    database = tmp_path / "pending-sync.sqlite"
    app = create_app(config_path=config, database_path=database, auto_sync=False)
    assert app.config["SYNC_MANAGER"].run_sync()

    with make_session(database)() as session:
        repo = session.get(Repository, "One")
        assert repo.error is None
        assert repo.pending_release["state"] == "ok"
        assert repo.pending_release["pending_pulls"] == [20]
        assert session.get(Issue, 10).state_reason == "completed"
        assert session.get(Issue, 10).related_pulls == [
            {"number": 20, "url": "https://github.com/acme/one/pull/20", "state": "merged", "repository": "One"}]
        pull = session.get(Pull, 20)
        assert pull.state == "merged" and pull.merge_commit_sha == "m20"
        assert pull.related_issues == [{"repository": "acme/one", "number": 10}]

    with app.test_client() as client:
        page = client.get("/issues?pending_release=1").get_data(as_text=True)
        assert "Shipped fix" in page and "Not planned" not in page and "Still open" not in page
        releases = client.get("/releases").get_data(as_text=True)
        status_section = releases.split('id="release-status-heading"', 1)[1].split("</section>", 1)[0]
        row = status_section.split(">One</a>", 1)[1].split("</tr>", 1)[0]
        assert 'href="/issues?repo=One&amp;pending_release=1"' in row and ">1</a>" in row

    # Publishing a release that contains the merge commit removes the issue from the evaluation.
    state.publish_v2()
    assert app.config["SYNC_MANAGER"].run_sync()
    with make_session(database)() as session:
        assert session.get(Repository, "One").pending_release["pending_pulls"] == []
        assert session.get(Issue, 10).related_pulls == []

    with app.test_client() as client:
        page = client.get("/issues?pending_release=1").get_data(as_text=True)
        assert "Shipped fix" not in page
        releases = client.get("/releases").get_data(as_text=True)
        status_section = releases.split('id="release-status-heading"', 1)[1].split("</section>", 1)[0]
        row = status_section.split(">One</a>", 1)[1].split("</tr>", 1)[0]
        assert '<span class="zero-value">0</span>' in row
