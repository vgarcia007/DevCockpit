import json
import sqlite3
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import select

from app.github import GitHubError, RateLimitError
from app.history import event, record, save_topic, week_start, weeks
from app.history_sync import _compare_commits, collect_commits, sync_history
from app.models import HistoryEvent, HistorySnapshot, HistoryTopic, Pull, Repository, SyncMeta, make_session
from app.sync import pull_data
from app.web import create_app

NOW = datetime(2026, 10, 15, 12, tzinfo=timezone.utc)
REPO = dict(name='Portal', full_name='acme/app')
PEOPLE = {'alice': {'github': 'alice', 'name': 'Alice'}, 'bob': {'github': 'bob', 'name': 'Bob'}}


def commit(sha='abc', author='alice', message='Fix token parsing', **changes):
    return dict(sha=sha, author={'login': author} if author else None,
        committer={'login': 'web-flow'}, html_url='https://github.com/acme/app/commit/' + sha,
        commit={'author': {'date': (NOW - timedelta(days=2)).isoformat()}, 'message': message},
        parents=[{'sha': 'base'}], **changes)


def topic(identity='acme/app#1', title='Login problem', **changes):
    return dict(source='github', identity=identity, title=title, url='https://github.com/' + identity.replace('#', '/issues/'),
        topic_kind='issue', project='acme/app', label='acme/app', **changes)


def topics(page, person='alice'):
    return [t for week in page for member in week['members'] if member['login'] == person
            for project in member['projects'] for t in project['topics']]


def seed_pull(sessions, merged=False):
    data = dict(id=10, number=10, title='Handle expired login', html_url='https://github.com/acme/app/pull/10',
        user={'login': 'alice'}, assignees=[], state='closed' if merged else 'open', draft=False,
        created_at=(NOW-timedelta(days=3)).isoformat(), updated_at=NOW.isoformat(),
        head={'ref': 'fix-login', 'sha': 'pr-head'}, base={'ref': 'main'})
    if merged:
        data['merged_at'] = NOW.isoformat()
        data['closed_at'] = NOW.isoformat()
    with sessions() as session:
        if not session.get(Repository, 'Portal'):
            session.add(Repository(name='Portal', full_name='acme/app', github_url='https://github.com/acme/app'))
            session.flush()
        session.merge(Pull(**pull_data(data, data, [], 'Unknown', 'known',
            [{'repository': 'acme/app', 'number': 1}], 'Portal')))
        save_topic(session, topic())
        session.commit()


class Client:
    def __init__(self):
        self.branch_heads = {'main': 'main-head', 'fix': 'fix-head'}
        self.branch_commits = {'main-head': [commit()], 'fix-head': [commit(), commit('def')]}
        self.pull_commits = [commit()]
        self.reviews = []
        self.associated = {}
        self.calls = []
        self.fail = None
    def pages(self, path, **params):
        self.calls.append((path, params))
        if self.fail and self.fail in path:
            raise GitHubError('Source unavailable')
        if path.endswith('/branches'):
            return [dict(name=name, commit={'sha': sha}) for name, sha in self.branch_heads.items()]
        if path == '/repos/acme/app/commits':
            return self.branch_commits[params['sha']]
        if path.endswith('/pulls/10/commits'):
            return self.pull_commits
        if path.endswith('/reviews'):
            return self.reviews
        if '/commits/' in path and path.endswith('/pulls'):
            sha = path.split('/commits/')[1].split('/')[0]
            return self.associated.get(sha, [])
        raise AssertionError(path)
    def get(self, path, **params):
        self.calls.append((path, params))
        if path.endswith('/pulls/10'):
            return dict(number=10, base={'sha': 'base'}, head={'sha': 'pr-head'})
        raise AssertionError(path)


def test_many_commits_and_review_form_one_problem_per_contributor(tmp_path):
    sessions = make_session(tmp_path/'history.sqlite')
    with sessions() as session:
        save_topic(session, topic())
        pr = topic('acme/app#10', 'Handle expired login', people=['alice'], state='open',
            related=[{'repository': 'acme/app', 'number': 1}], reviews=[
                dict(author='bob', state='APPROVED', submitted_at=NOW.isoformat())])
        pr['topic_kind'] = 'pull'
        record(session, 'repo', [pr], NOW)
        commits = [commit(str(n)) for n in range(20)]
        collect_commits(session, 'acme/app', commits, NOW-timedelta(weeks=4), 'github:acme/app#10')
        session.commit()
        page, _ = weeks(session, '', week_start(NOW), NOW, people=PEOPLE)
        assert len(topics(page)) == 1
        assert topics(page)[0]['title'] == 'Login problem'
        assert topics(page)[0]['activities'] == ['Worked on']
        assert len(topics(page)[0]['events']) == 20
        assert topics(page, 'bob')[0]['title'] == 'Login problem'
        assert topics(page, 'bob')[0]['activities'] == ['Reviewed']
        assert len(topics(page, 'bob')[0]['events']) == 1


def test_unlinked_code_bundled_and_merge_author_never_used(tmp_path):
    sessions = make_session(tmp_path/'code.sqlite')
    with sessions() as session:
        unknown = collect_commits(session, 'acme/app', [commit(), commit('def'), commit('unknown', None),
            {**commit('merge', 'bob'), 'parents': [{'sha': 'a'}, {'sha': 'b'}]}], NOW-timedelta(weeks=4))
        session.commit()
        assert unknown == {'unknown'}
        page, _ = weeks(session, '', week_start(NOW), NOW, people=PEOPLE)
        assert len(topics(page)) == 1
        assert topics(page)[0]['title'] == 'Other code changes'
        assert len(topics(page)[0]['events']) == 2
        assert not topics(page, 'bob')


def test_assignment_alone_hidden_and_legacy_ownership_is_observation(tmp_path):
    sessions = make_session(tmp_path/'legacy.sqlite')
    with sessions() as session:
        item = topic(people=['bob'], state='open')
        event(session, item, 'assignment', NOW, 'Assigned', people=['bob'])
        event(session, item, 'closed', NOW, 'Closed', people=['alice'])
        event(session, item, 'review', NOW, 'Review', people=['bob'])
        session.flush()
        for e in session.scalars(select(HistoryEvent)):
            e.actors = None
        session.commit()
        page, _ = weeks(session, '', week_start(NOW), NOW, people=PEOPLE)
        assert topics(page)[0]['activities'] == ['Completion observed']
        assert topics(page, 'bob')[0]['activities'] == ['Reviewed']
        assert len(topics(page, 'bob')[0]['events']) == 1


def test_sync_all_branches_deduplicates_and_caches_unchanged_heads(tmp_path):
    sessions = make_session(tmp_path/'sync.sqlite')
    client = Client()
    sync_history(sessions, client, REPO, NOW)
    with sessions() as session:
        assert len(session.scalars(select(HistoryEvent)).all()) == 2
    client.calls.clear()
    sync_history(sessions, client, REPO, NOW)
    assert [path for path, _ in client.calls] == ['/repos/acme/app/branches']
    client.branch_heads = {}  # Deletion does not delete the durable contribution.
    sync_history(sessions, client, REPO, NOW)
    with sessions() as session:
        assert len(session.scalars(select(HistoryEvent)).all()) == 2


def test_branch_and_fork_pr_commits_use_issue_title_and_actual_reviewer(tmp_path):
    sessions = make_session(tmp_path/'pull.sqlite')
    seed_pull(sessions, merged=True)
    client = Client()
    client.reviews = [dict(user={'login': 'bob'}, state='COMMENTED', submitted_at=NOW.isoformat())]
    sync_history(sessions, client, REPO, NOW)
    with sessions() as session:
        page, _ = weeks(session, '', week_start(NOW), NOW, people=PEOPLE)
        assert any(t['title'] == 'Login problem' for t in topics(page))
        assert topics(page, 'bob')[0]['title'] == 'Login problem'
        assert topics(page, 'bob')[0]['activities'] == ['Reviewed']
        assert len(session.scalars(select(HistoryEvent).where(HistoryEvent.kind == 'commit')).all()) == 2


def test_failed_links_retry_without_losing_contributions(tmp_path):
    sessions = make_session(tmp_path/'failure.sqlite')
    client = Client()
    client.fail = '/commits/abc/pulls'
    sync_history(sessions, client, REPO, NOW)
    with sessions() as session:
        state = json.loads(session.get(SyncMeta, 'history_commits:acme/app').value)
        assert state['error'] and not state.get('last_success')
        assert len(session.scalars(select(HistoryEvent)).all()) == 2
    client.fail = None
    sync_history(sessions, client, REPO, NOW)
    with sessions() as session:
        state = json.loads(session.get(SyncMeta, 'history_commits:acme/app').value)
        assert not state['error'] and state['last_success']
        assert len(session.scalars(select(HistoryEvent)).all()) == 2


def test_squash_merge_does_not_create_unrelated_code_topic(tmp_path):
    sessions = make_session(tmp_path/'squash.sqlite')
    seed_pull(sessions, merged=True)
    client = Client()
    client.branch_heads = {'main': 'main-head'}
    client.branch_commits = {'main-head': [commit('squash')]}
    client.associated['squash'] = [dict(number=10, merged_at=NOW.isoformat(), merge_commit_sha='squash')]
    sync_history(sessions, client, REPO, NOW)
    with sessions() as session:
        page, _ = weeks(session, '', week_start(NOW), NOW, people=PEOPLE)
        assert [t['title'] for t in topics(page)] == ['Login problem']
        assert len(session.scalars(select(HistoryEvent).where(HistoryEvent.kind == 'commit')).all()) == 1


def test_large_pull_comparison_paginates_and_detects_incomplete_data():
    class Comparison:
        repeated = False
        def get(self, path, **params):
            if '/pulls/' in path:
                return {'base': {'sha':'base'}, 'head': {'sha':'head'}}
            start = 0 if self.repeated else (params['page']-1)*100
            return {'total_commits': 251, 'commits': [{'sha':str(n)} for n in range(start, min(start+100, 251))]}
    client = Comparison()
    assert len(_compare_commits(client, '/repos/acme/app', 10)) == 251
    client.repeated = True
    with pytest.raises(GitHubError, match='Incomplete'):
        _compare_commits(client, '/repos/acme/app', 10)


def test_history_schema_migration_preserves_existing_events(tmp_path):
    path = tmp_path/'old.sqlite'
    sessions = make_session(path)
    with sessions() as session:
        event(session, topic(people=['alice']), 'review', NOW, 'Approved', people=['alice'], actors=['alice'])
        session.commit()
    with sqlite3.connect(path) as db:
        db.execute('ALTER TABLE history_events DROP COLUMN actors')
    sessions = make_session(path)
    with sessions() as session:
        saved = session.scalars(select(HistoryEvent)).one()
        assert saved.actors is None and saved.detail == 'Approved'
        page, _ = weeks(session, 'alice', week_start(NOW), NOW)
        assert topics(page)[0]['activities'] == ['Reviewed']


def test_own_user_default_team_filter_and_collapsed_evidence(tmp_path):
    config = tmp_path/'config.yml'
    config.write_text('repositories:\n  - name: Portal\n    url: /acme/app\ngithub:\n  username: alice\nteam:\n  - github: bob\n    name: Bob\n')
    database = tmp_path/'web.sqlite'
    app = create_app(config, database, auto_sync=False)
    with make_session(database)() as session:
        collect_commits(session, 'acme/app', [commit()], NOW-timedelta(weeks=4))
        item = topic('acme/app#10', 'Review permissions', people=['bob'])
        save_topic(session, item)
        event(session, item, 'review', NOW, 'Approved', people=['bob'], actors=['bob'])
        session.commit()
    client = app.test_client()
    html = client.get('/history?person=&before=2026-10-12').get_data(as_text=True)
    assert 'Whole team' in html and '@alice' in html and '@bob' in html
    assert 'Other code changes' in html and 'Review permissions' in html
    assert 'class="history-topic" open' not in html
    assert 'commits</' not in html and 'PRs merged' not in html
    alice = client.get('/history?before=2026-10-12').get_data(as_text=True)
    assert '<option value="alice" selected>' in alice
    explicit = client.get('/history?person=alice&before=2026-10-12').get_data(as_text=True)
    assert 'Review permissions' not in explicit
    assert 'Other code changes' in alice and 'Review permissions' not in alice
    assert 'history-topic' in client.get('/history?partial=1&before=2026-10-12').get_data(as_text=True)


def test_rate_limit_preserves_saved_work_and_marks_incomplete_collection(tmp_path):
    sessions = make_session(tmp_path/'limited.sqlite')
    with sessions() as session:
        collect_commits(session, 'acme/app', [commit('saved')], NOW-timedelta(weeks=4))
        session.commit()
    class Limited(Client):
        def pages(self, path, **params):
            raise RateLimitError('API rate limit exceeded', retry_at=NOW+timedelta(minutes=5))
    with pytest.raises(RateLimitError):
        sync_history(sessions, Limited(), REPO, NOW)
    with sessions() as session:
        assert len(session.scalars(select(HistoryEvent)).all()) == 1
        state = json.loads(session.get(SyncMeta, 'history_commits:acme/app').value)
        assert state['error'] == 'API rate limit exceeded' and not state.get('last_success')
    sync_history(sessions, Client(), REPO, NOW)
    with sessions() as session:
        assert not json.loads(session.get(SyncMeta, 'history_commits:acme/app').value)['error']


def test_same_person_code_and_review_share_topic_and_dismissed_review_counts(tmp_path):
    sessions = make_session(tmp_path/'combined.sqlite')
    with sessions() as session:
        item = topic(people=['alice'], state='open', reviews=[
            dict(author='alice', state='DISMISSED', submitted_at=NOW.isoformat())])
        record(session, 'repo', [item], NOW)
        collect_commits(session, 'acme/app', [commit()], NOW-timedelta(weeks=4), 'github:acme/app#1')
        session.commit()
        page, _ = weeks(session, 'alice', week_start(NOW), NOW)
        assert len(topics(page)) == 1
        assert topics(page)[0]['activities'] == ['Worked on', 'Reviewed']


def test_two_prs_linked_to_same_issue_do_not_make_two_topic_rows(tmp_path):
    sessions = make_session(tmp_path/'two-prs.sqlite')
    with sessions() as session:
        save_topic(session, topic())
        for number in (10, 11):
            item = topic('acme/app#'+str(number), 'PR '+str(number), people=['alice'], state='open',
                related=[{'repository': 'acme/app', 'number': 1}], reviews=[
                    dict(author='bob', state='APPROVED', submitted_at=NOW.isoformat())])
            item['topic_kind'] = 'pull'
            record(session, 'repo', [item], NOW)
            collect_commits(session, 'acme/app', [commit(str(number))], NOW-timedelta(weeks=4), 'github:acme/app#'+str(number))
        session.commit()
        page, _ = weeks(session, '', week_start(NOW), NOW, people=PEOPLE)
        assert len(topics(page)) == len(topics(page, 'bob')) == 1
        assert topics(page)[0]['title'] == topics(page, 'bob')[0]['title'] == 'Login problem'
