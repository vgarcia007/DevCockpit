from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

from app.models import Release, make_session
from app.web import create_app, release_statuses


def test_release_status_threshold_and_production_selection():
    now = datetime(2026, 12, 8, 12, tzinfo=timezone.utc)
    repos = [SimpleNamespace(name=name) for name in ("Old", "Boundary", "Fresh", "Empty", "Future")]

    def release(repo, days, **kwargs):
        return SimpleNamespace(repository_name=repo, published_at=(now - timedelta(days=days)).replace(tzinfo=None),
                               draft=kwargs.get("draft", False), prerelease=kwargs.get("prerelease", False))

    old = release("Old", 20)
    releases = [old, release("Old", 1, draft=True), release("Old", 2, prerelease=True),
                release("Boundary", 14), release("Fresh", 0), release("Future", -1)]
    statuses = {status["repo"].name: status for status in release_statuses(repos, releases, now)}
    assert statuses["Old"]["latest"] is old
    assert statuses["Old"]["days"] == 20 and statuses["Old"]["overdue"]
    assert statuses["Boundary"]["days"] == 14 and not statuses["Boundary"]["overdue"]
    assert statuses["Fresh"]["days"] == statuses["Future"]["days"] == 0
    assert statuses["Empty"]["days"] is None and not statuses["Empty"]["overdue"]
    old.published_at = (now - timedelta(days=14, seconds=1)).replace(tzinfo=None)
    assert release_statuses([repos[0]], [old], now)[0]["overdue"]


def test_release_overview_and_home_warning_refresh_after_new_release(tmp_path):
    config = tmp_path / "config.yml"
    config.write_text("""github:
  username: alice
repositories:
  - name: Old
    url: /acme/old
  - name: Fresh
    url: /acme/fresh
  - name: Empty
    url: /acme/empty
""")
    database = tmp_path / "releases.sqlite"
    app = create_app(config, database, auto_sync=False)
    now = datetime.now(timezone.utc)

    def release(number, repo, days, **kwargs):
        return Release(github_id=number, repository_name=repo, tag=f"v{number}",
                       url=f"https://github.com/acme/{repo.lower()}/releases/tag/v{number}",
                       created_at=now - timedelta(days=days), published_at=now - timedelta(days=days),
                       draft=kwargs.get("draft", False), prerelease=kwargs.get("prerelease", False))

    with make_session(database)() as session:
        session.add_all([release(1, "Old", 20), release(2, "Fresh", 1),
                         release(3, "Old", 0, prerelease=True), release(4, "Old", 0, draft=True)])
        session.commit()
    client = app.test_client()
    page = client.get("/releases?repo=Fresh").get_data(as_text=True)
    overview = page.split('id="release-status-heading"', 1)[1].split("</section>", 1)[0]
    assert all(name in overview for name in ("Old", "Fresh", "Empty"))
    assert "20 days" in overview and "No releases" in overview
    assert overview.index("Empty") < overview.index("Fresh") < overview.index("Old")
    home = client.get("/").get_data(as_text=True)
    attention = home.split('id="needs-heading"', 1)[1].split("</section>", 1)[0]
    assert "Releases older than 14 days" in attention
    assert "20 days since last production release" in attention
    assert 'href="/releases?repo=Old"' in attention
    assert 'class="story-count">1</span>' in attention
    assert "No items needing attention." not in attention
    with make_session(database)() as session:
        session.add(release(5, "Old", 0))
        session.commit()
    refreshed = client.get("/").get_data(as_text=True)
    assert "Releases older than 14 days" not in refreshed
    assert "No items needing attention." in refreshed
