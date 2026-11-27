from datetime import datetime, timedelta, timezone

from sqlalchemy import select

from app.history import github_item, otrs_items, record, week_start, weeks
from app.models import HistoryEvent, HistorySnapshot, make_session
from app.web import create_app


def task(**changes):
    row = dict(source='github', identity='acme/app#1', label='acme/app', title='Fix login',
               url='https://github.com/acme/app/issues/1', people=['alice'], state='open', workflow='Ready')
    return {**row, **changes}


def all_topics(week):
    return [topic for member in week['members'] for project in member['projects'] for topic in project['topics']]



def stamp(day):
    return datetime(2026, 10, day, 12, tzinfo=timezone.utc)


def test_durable_history_deduplicates_and_keeps_original_assignment(tmp_path):
    sessions = make_session(tmp_path / 'history.sqlite')
    with sessions() as session:
        record(session, 'repo', [task()], stamp(1))
        record(session, 'repo', [task(state='closed', closed_at=stamp(5))], stamp(5))
        record(session, 'repo', [task(state='closed', closed_at=stamp(5))], stamp(6))
        record(session, 'repo', [task(state='closed', closed_at=stamp(5), people=['bob'])], stamp(7))
        session.commit()
    with sessions() as session:
        events = session.scalars(select(HistoryEvent)).all()
        closed = [e for e in events if e.kind == 'closed']
        assert len(closed) == 1 and closed[0].people == ['alice']
        assert {e.people[0] for e in events if e.kind == 'assignment'} == {'alice', 'bob'}
        record(session, 'repo', [task(people=['bob'])], stamp(8))
        session.commit()
        assert len(session.scalars(select(HistoryEvent).where(HistoryEvent.kind == 'reopened')).all()) == 1


def test_duplicate_project_import_and_no_updated_at_noise(tmp_path):
    sessions = make_session(tmp_path / 'history.sqlite')
    with sessions() as session:
        row = task(state='closed', closed_at=stamp(2))
        record(session, 'repo', [row], stamp(3))
        record(session, 'personal', [row], stamp(3))
        record(session, 'repo', [dict(row, updated_at=stamp(4), priority='Urgent')], stamp(4))
        session.commit()
        assert len(session.scalars(select(HistoryEvent)).all()) == 1


def test_reviews_survive_replacement_and_only_submitted_reviews_count(tmp_path):
    sessions = make_session(tmp_path / 'history.sqlite')
    review = dict(author='Bob', state='APPROVED', submitted_at=stamp(2).isoformat())
    with sessions() as session:
        record(session, 'repo', [task(reviews=[review, dict(review, state='PENDING')])], stamp(3))
        record(session, 'repo', [task(state='merged', merged=True, closed_at=stamp(4), reviews=[])], stamp(4))
        session.commit()
        reviews = session.scalars(select(HistoryEvent).where(HistoryEvent.kind == 'review')).all()
        assert len(reviews) == 1 and reviews[0].people == ['bob']


def test_otrs_all_queues_and_closed_baseline(tmp_path):
    cfg = dict(url='https://tickets.example', excluded_states=['closed'], attention_queue_ids=[])
    team = [dict(github='alice', otrs_user='Agent'), dict(github='bob', otrs_user='bob')]
    row = dict(number='123', queue='Support', subject='Repair', owner='Agent', responsible='bob', state='open')
    sessions = make_session(tmp_path / 'history.sqlite')
    with sessions() as session:
        record(session, 'otrs', otrs_items([row], cfg, team), stamp(1))
        assert not session.scalars(select(HistoryEvent)).all()
        record(session, 'otrs', otrs_items([dict(row, state='closed', closed_at=stamp(2))], cfg, team), stamp(3))
        record(session, 'otrs', otrs_items([dict(row, state='closed', closed_at=stamp(2))], cfg, team), stamp(4))
        session.commit()
        closed = session.scalars(select(HistoryEvent).where(HistoryEvent.kind == 'closed')).all()
        assert len(closed) == 2 and {e.people[0] for e in closed} == {'alice', 'bob'}


def test_week_boundaries_timezone_dst_and_year():
    assert str(week_start(datetime(2026, 10, 18, 22, tzinfo=timezone.utc))) == '2026-10-19'
    assert str(week_start(datetime(2026, 10, 25, 23, tzinfo=timezone.utc))) == '2026-10-26'
    assert str(week_start(datetime(2027, 1, 1, tzinfo=timezone.utc))) == '2026-12-28'


def test_week_pagination_empty_weeks_and_person_filter(tmp_path):
    sessions = make_session(tmp_path / 'history.sqlite')
    with sessions() as session:
        record(session, 'repo', [task(state='closed', closed_at=stamp(5))], stamp(5))
        record(session, 'repo2', [task(identity='acme/app#2', state='closed', closed_at=stamp(5)-timedelta(weeks=6))], stamp(5))
        session.commit()
        start = week_start(stamp(15))
        page, next_start = weeks(session, 'alice', start, stamp(15))
        assert len(page) == 4 and page[0]['title'] == 'This week' and page[1]['title'] == 'Last week'
        assert len(all_topics(page[1])) == 1
        assert next_start == start - timedelta(weeks=4)
        older, end = weeks(session, 'alice', next_start, stamp(15))
        assert sum(len(all_topics(w)) for w in older) == 1 and end is None
        page, end = weeks(session, 'bob', start, stamp(15))
        assert not any(w['members'] for w in page) and end is None


def test_history_route_validation_and_partial(tmp_path):
    config = tmp_path / 'config.yml'
    config.write_text('repositories:\n  - name: App\n    url: /acme/app\ngithub:\n  username: alice\n')
    app = create_app(config, tmp_path / 'web.sqlite', auto_sync=False)
    client = app.test_client()
    response = client.get('/history')
    assert response.status_code == 200
    assert b'History' in response.data and b'No recorded activity' in response.data
    partial = client.get('/history?partial=1')
    assert partial.status_code == 200 and b'<!doctype' not in partial.data
    assert client.get('/history?person=unknown').status_code == 404
    assert client.get('/history?before=bad').status_code == 400
    assert client.get('/history?before=2026-10-13').status_code == 400
    assert client.get('/history?before=2099-01-05').status_code == 400


def test_no_false_closure_on_disappearance_and_failed_transaction(tmp_path):
    sessions = make_session(tmp_path / 'history.sqlite')
    with sessions() as session:
        record(session, 'repo', [task()], stamp(1))
        session.commit()
        record(session, 'repo', [], stamp(2))
        session.commit()
        assert not session.scalars(select(HistoryEvent)).all()
        record(session, 'repo', [task(state='closed', closed_at=stamp(3))], stamp(3))
        session.rollback()
        assert not session.scalars(select(HistoryEvent)).all()
        assert session.get(HistorySnapshot, 'repo:acme/app#1').payload['state'] == 'open'


def test_personal_project_sync_archival_and_incomplete_reads(tmp_path):
    from tests.test_personal import Client, CFG
    from app.personal import sync_projects
    sessions = make_session(tmp_path / 'personal.sqlite')
    client = Client()
    sync_projects(sessions, client, CFG)
    client.items[0]['status'] = {'name': 'Done'}
    sync_projects(sessions, client, CFG)
    with sessions() as session:
        closed = session.scalars(select(HistoryEvent).where(HistoryEvent.kind == 'closed')).all()
        assert len(closed) == 1 and closed[0].observed
    client.items[0]['isArchived'] = True
    sync_projects(sessions, client, CFG)
    with sessions() as session:
        assert len(session.scalars(select(HistoryEvent).where(HistoryEvent.kind == 'closed')).all()) == 1
    client.items[0]['isArchived'] = False
    client.items[0]['status'] = {'name': 'Ready'}
    client.items.append({'id': 'hidden', 'content': None})
    sync_projects(sessions, client, CFG)
    with sessions() as session:
        assert not session.scalars(select(HistoryEvent).where(HistoryEvent.kind == 'reopened')).all()


def test_otrs_missing_closed_responsible_keeps_previous_person(tmp_path):
    cfg = dict(url='https://tickets.example', excluded_states=['closed'])
    team = [dict(github='alice', otrs_user='alice'), dict(github='bob', otrs_user='bob')]
    row = dict(number='123', queue='Support', subject='Repair', owner='alice', responsible='bob', state='open')
    sessions = make_session(tmp_path / 'responsible.sqlite')
    with sessions() as session:
        record(session, 'otrs', otrs_items([row], cfg, team), stamp(1))
        record(session, 'otrs', otrs_items([dict(row, state='closed', closed_at=stamp(2), responsible=None)], cfg, team), stamp(3))
        session.commit()
        assert {e.people[0] for e in session.scalars(select(HistoryEvent).where(HistoryEvent.kind == 'closed'))} == {'alice', 'bob'}
        assert not session.scalars(select(HistoryEvent).where(HistoryEvent.kind == 'assignment')).all()


def test_history_scroll_loading_and_retry():
    import shutil
    import subprocess
    from pathlib import Path
    import pytest
    node = shutil.which('node')
    if not node:
        pytest.skip('Node.js required for history scroll checks')
    root = Path(__file__).resolve().parents[1]
    result = subprocess.run([node, str(root / 'tests/history_scroll.cjs'), str(root / 'app/static/app.js')],
                            capture_output=True, text=True, timeout=10)
    assert result.returncode == 0, result.stdout + result.stderr


def test_closed_pr_reviews_retry_after_transient_failure(tmp_path):
    from copy import deepcopy
    from app.github import GitHubError
    from app.models import Pull, Repository, SyncMeta
    from app.sync import SyncManager, pull_data
    from tests.test_personal import CFG
    cfg = deepcopy(CFG)
    cfg['repositories'][0]['project_number'] = None
    sessions = make_session(tmp_path / 'retry.sqlite')
    payload = dict(id=55, number=5, title='Login fix', html_url='https://github.com/acme/one/pull/5',
                   user={'login': 'alice'}, assignees=[], state='open', draft=False,
                   created_at=stamp(1).isoformat(), updated_at=stamp(2).isoformat(),
                   head={'ref': 'fix', 'sha': 'abc'}, base={'ref': 'main'})
    with sessions() as session:
        session.add(Repository(name='One', full_name='acme/one', github_url='https://github.com/acme/one'))
        session.flush()
        session.add(Pull(**pull_data(payload, payload, [], 'Unknown', 'known', [], 'One')))
        session.commit()
    class Client:
        fail = True
        calls = 0
        def get(self, path, **kwargs):
            return {'html_url': 'https://github.com/acme/one'}
        def pages(self, path, **kwargs):
            if path.endswith('/pulls'):
                return [dict(payload, state='closed', merged_at=stamp(3).isoformat(), closed_at=stamp(3).isoformat())]
            if path.endswith('/reviews'):
                self.calls += 1
                if self.fail:
                    raise GitHubError('Temporary review failure')
                return [dict(user={'login': 'bob'}, state='APPROVED', submitted_at=stamp(2).isoformat())]
            return []
    client = Client()
    manager = SyncManager(sessions, cfg)
    manager.sync_repo(client, cfg['repositories'][0])
    with sessions() as session:
        assert session.get(SyncMeta, 'history_review_retry:55') is not None
    client.fail = False
    manager.sync_repo(client, cfg['repositories'][0])
    with sessions() as session:
        assert session.get(SyncMeta, 'history_review_retry:55') is None
        assert session.scalars(select(HistoryEvent).where(HistoryEvent.kind == 'review')).one().people == ['bob']
    manager.sync_repo(client, cfg['repositories'][0])
    assert client.calls == 2


def test_repository_and_personal_owner_each_see_one_result(tmp_path):
    sessions = make_session(tmp_path / 'overlap.sqlite')
    with sessions() as session:
        record(session, 'repo', [task(people=['bob'], state='closed', closed_at=stamp(5))], stamp(5))
        record(session, 'project', [task(people=['alice', 'bob'], state='closed', closed_at=stamp(5))], stamp(5))
        session.commit()
        for person in ('alice', 'bob'):
            page, _ = weeks(session, person, week_start(stamp(5)), stamp(5))
            assert len(all_topics(page[0])) == 1
            assert len(all_topics(page[0])[0]['events']) == 1
