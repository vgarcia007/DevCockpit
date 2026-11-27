"""Durable personal activity, independent of notification retention and caches."""
import hashlib
import json
from datetime import datetime, time, timedelta, timezone
from zoneinfo import ZoneInfo

from sqlalchemy import func, select

from .models import HistoryEvent, HistorySnapshot, HistoryTopic, HistoryProgress, SyncMeta

LOCAL = ZoneInfo("Europe/Berlin")


def utc(value):
    if isinstance(value, str):
        value = datetime.fromisoformat(value.replace("Z", "+00:00"))
    return value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value.astimezone(timezone.utc)


def week_start(value):
    day = utc(value).astimezone(LOCAL).date()
    return day - timedelta(days=day.weekday())


def event(session, item, kind, stamp, detail, people=None, observed=False, actors=None):
    if not stamp:
        return
    people = sorted({p.strip().casefold() for p in (people if people is not None else item['people']) if p and p.strip()})
    if not people:
        return
    stamp = utc(stamp)
    actors = {p.casefold() for p in (actors or [])}
    # Deduplicate per person: the same task can belong to a personal Project
    # as well as repository assignees, without rewriting earlier attribution.
    for person in people:
        key = hashlib.sha256(json.dumps([item['source'], item['identity'], kind,
            stamp.isoformat(), detail, person], ensure_ascii=True).encode()).hexdigest()
        session.flush()
        if session.get(HistoryEvent, key):
            continue
        session.add(HistoryEvent(key=key, source=item['source'], identity=item['identity'],
            kind=kind, occurred_at=stamp, title=item['title'], url=item['url'],
            label=item['label'], detail=detail, people=[person], observed=observed, actors=[person] if person in actors else []))


def record(session, scope, items, now=None, in_progress=None, complete=False):
    """Record only explicit dates and comparable states, never disappearance/updated_at."""
    now = now or datetime.now(timezone.utc)
    if not session.get(SyncMeta, 'history_started'):
        session.add(SyncMeta(key='history_started', value=utc(now).isoformat()))
    for item in items:
        save_topic(session, item)
        key = scope + ':' + item['identity']
        saved = session.get(HistorySnapshot, key)
        old = saved.payload if saved else None
        if item.get('responsible_unknown') and old:
            item['responsible_people'] = old.get('responsible_people') or []
            item['people'] = sorted(set(item['owner_people'] + item['responsible_people']))
        if in_progress:
            record_progress(session, scope, item, old, now, in_progress)
        people = list(dict.fromkeys((old['people'] if old else []) + item['people']))
        # Historical dates are imported once, never attributed to a later assignee.
        if not old:
            event(session, item, 'created', item.get('created_at'), 'Created', people=list(dict.fromkeys(item.get('creators', []) + item['people'])), actors=item.get('creators', []))
            event(session, item, 'merged' if item.get('merged') else 'closed', item.get('closed_at'),
                  'PR merged' if item.get('merged') else 'Task closed', people=people, observed=item.get('closure_observed', False))
        elif old['state'] != item['state']:
            closed = item['state'] in ('closed', 'merged')
            kind = 'merged' if item.get('merged') else 'closed' if closed else 'reopened'
            event(session, item, kind, item.get('closed_at') if closed and item.get('closed_at') else now,
                  'PR merged' if kind == 'merged' else 'Task closed' if closed else 'Task reopened',
                  people=people, observed=item.get('closure_observed', False) or not (closed and item.get('closed_at')))
        if old and item.get('workflow') and old.get('workflow') and item['workflow'] != old['workflow']:
            event(session, item, 'workflow', now, f"Status: {old['workflow']} → {item['workflow']}", people=people, observed=True)
        if old and set(old['people']) != set(item['people']):
            event(session, item, 'assignment', now, 'Assignment changed', people=people, observed=True)
        for review in item.get('reviews', []):
            if review.get('state') in ('APPROVED', 'CHANGES_REQUESTED', 'COMMENTED', 'DISMISSED') and review.get('author'):
                event(session, item, 'review', review.get('submitted_at'),
                      'Review submitted: ' + review['state'].replace('_', ' ').lower(), people=[review['author']], actors=[review['author']])
        payload = {k: item.get(k) for k in ('people', 'state', 'workflow', 'responsible_people')}
        if saved:
            saved.payload = payload
        else:
            session.add(HistorySnapshot(key=key, source=item['source'], payload=payload))
        session.flush()

    if in_progress and complete:
        present = {item['source'] + ':' + item['identity'] for item in items}
        for interval in session.scalars(select(HistoryProgress).where(
                HistoryProgress.scope == scope, HistoryProgress.ended_at.is_(None))):
            if interval.topic_key not in present:
                interval.ended_at = utc(now)
                interval.end_reason = 'no longer tracked'
        session.flush()



def record_progress(session, scope, item, old, now, status):
    if item['source'] != 'github' or item.get('topic_kind') not in ('issue', 'draft'):
        return
    key = item['source'] + ':' + item['identity']
    active = session.scalar(select(HistoryProgress).where(HistoryProgress.topic_key == key,
        HistoryProgress.ended_at.is_(None)).order_by(HistoryProgress.id.desc()).limit(1))
    closed = item['state'] == 'closed'
    workflow = item.get('workflow')
    if not closed and not workflow:
        return  # Unavailable Project data must not interrupt a known interval.
    if active and active.scope != scope and not closed:
        if not scope.startswith('repository:'):
            return  # Repository Project status wins over personal Project copies.
        active.scope = scope
    progressing = not closed and workflow == status
    now = utc(now)
    if active and not progressing:
        end = utc(item['closed_at']) if closed and item.get('closed_at') else now
        active.ended_at = max(utc(active.assigned_since), min(now, end))
        active.end_reason = 'closed' if closed else 'status changed'
    elif active:
        people = sorted({p.casefold() for p in item['people']})
        if set(people) != set(active.people):
            active.ended_at = now
            active.end_reason = 'reassigned'
            session.add(HistoryProgress(source='github', topic_key=key, scope=scope,
                started_at=active.started_at, assigned_since=now, people=people,
                start_known=active.start_known))
    elif progressing:
        # Existing in-progress tasks have an unknown original start. Never use
        # their creation/updated timestamp as a guessed start of work.
        known = bool(old and old.get('workflow') and old['workflow'] != status)
        session.add(HistoryProgress(source='github', topic_key=key, scope=scope,
            started_at=now, assigned_since=now, people=sorted({p.casefold() for p in item['people']}),
            start_known=known))
    session.flush()


def progress_label(interval, as_of, finished):
    days = max(0, (utc(as_of).astimezone(LOCAL).date() - utc(interval.started_at).astimezone(LOCAL).date()).days)
    duration = 'less than a day' if days == 0 else f"{days} {'day' if days == 1 else 'days'}"
    if not interval.start_known:
        if not days:
            return 'In progress observed for less than a day · start unknown' if finished else 'In progress observed today · start unknown'
        duration = 'at least ' + duration
    return ('In progress for ' if finished else 'In progress · ') + duration


def github_item(row, full_name, personal_owner=None, workflow=True):
    def get(name, default=None):
        return row.get(name, default) if isinstance(row, dict) else getattr(row, name, default)
    is_pull = get('reviews') is not None
    identity = f"{full_name.casefold()}#{get('number')}" if full_name and get('number') else str(get('identity') or get('github_id'))
    people = list(get('assignees', []) or [])
    if personal_owner:
        people.append(personal_owner)
    author = get('author')
    if is_pull and author:
        people.append(author)
    return dict(source='github', identity=identity, label=full_name or 'Personal Project',
        title=get('title'), url=get('url'), people=sorted({p.casefold() for p in people}),
        creators=[author] if author else [], state=get('state'),
        workflow=get('workflow') if workflow and get('workflow_state') == 'known' else None,
        created_at=get('created_at'), closed_at=get('merged_at') or get('closed_at'),
        merged=get('merged', False), reviews=get('reviews', []), closure_observed=get('is_draft', False),
        topic_kind='pull' if is_pull else 'draft' if get('is_draft') else 'issue',
        project=get('history_project') or full_name or ('personal:' + personal_owner if personal_owner else 'Personal Project'),
        related=get('related_issues', []))


def otrs_items(rows, cfg, team):
    result = []
    for row in rows:
        matches = {(row.get(k) or '').strip().casefold() for k in ('owner', 'responsible', 'responsible_email')}
        email = (row.get('responsible_email') or '').casefold()
        if '@' in email:
            matches.add(email.partition('@')[0])
        people = [p['github'].casefold() for p in team if p.get('otrs_user') and p['otrs_user'].strip().casefold() in matches]
        owner_people = [p['github'].casefold() for p in team if p.get('otrs_user') and p['otrs_user'].strip().casefold() == (row.get('owner') or '').strip().casefold()]
        responsible_people = [p for p in people if p not in owner_people]
        closed = row['state'].strip().casefold() in {s.strip().casefold() for s in cfg['excluded_states']}
        result.append(dict(source='otrs', identity=row['number'], label=row['queue'], title=row['subject'],
            url=cfg['url'].rstrip('/') + '/index.pl?Action=AgentTicketZoom;TicketNumber=' + row['number'],
            topic_kind='ticket', project=row['queue'], people=people, owner_people=owner_people, responsible_people=responsible_people, responsible_unknown=row.get('responsible') is None, state='closed' if closed else 'open', workflow=row['state'], closed_at=row.get('closed_at') if closed else None))
    return result



def save_topic(session, item):
    key = item['source'] + ':' + item['identity']
    topic = session.get(HistoryTopic, key)
    if topic is None:
        topic = HistoryTopic(key=key, source=item['source'], identity=item['identity'], parents=[])
        session.add(topic)
    topic.kind = item.get('topic_kind', 'issue')
    topic.title, topic.url = item['title'], item['url']
    topic.project = item.get('project') or item['label']
    related = item.get('related')
    if related:
        topic.parents = sorted({"github:" + ref['repository'].casefold() + '#' + str(ref['number']) for ref in related})
    if item.get('parents'):
        topic.parents = sorted(set(topic.parents or []) | set(item['parents']))
    session.flush()
    return topic


def _topics_for(topic, topics, seen=None):
    """Resolve commits → PRs → issues without guessing from messages/branches."""
    seen = set(seen or ())
    if topic.key in seen:
        return []
    seen.add(topic.key)
    parents = [topics[key] for key in topic.parents if key in topics]
    if not parents:
        return [topic]
    found = {}
    for parent in parents:
        for resolved in _topics_for(parent, topics, seen):
            found[resolved.key] = resolved
    return list(found.values()) or [topic]


def weeks(session, person, start, now=None, people=None, project_names=None):
    now = utc(now or datetime.now(timezone.utc))
    current = week_start(now)
    end = start + timedelta(weeks=1)
    bottom = start - timedelta(weeks=3)
    lower = datetime.combine(bottom, time.min, LOCAL).astimezone(timezone.utc)
    upper = datetime.combine(end, time.min, LOCAL).astimezone(timezone.utc)
    person_values = func.json_each(HistoryEvent.people).table_valued('value')
    allowed = [person] if person else list(people or {})
    person_filter = select(1).select_from(person_values).where(person_values.c.value.in_(allowed)).exists()
    # A reassignment by itself is not evidence of work.
    filters = (person_filter, HistoryEvent.kind != 'assignment')
    events = session.scalars(select(HistoryEvent).where(*filters, HistoryEvent.occurred_at >= lower,
        HistoryEvent.occurred_at < upper).order_by(HistoryEvent.occurred_at.desc(), HistoryEvent.key)).all()
    progress_people = func.json_each(HistoryProgress.people).table_valued('value')
    progress_filter = select(1).select_from(progress_people).where(progress_people.c.value.in_(allowed)).exists()
    intervals = session.scalars(select(HistoryProgress).where(progress_filter,
        HistoryProgress.assigned_since < upper, HistoryProgress.assigned_since <= now,
        (HistoryProgress.ended_at.is_(None) | (HistoryProgress.ended_at > HistoryProgress.assigned_since)),
        (HistoryProgress.ended_at.is_(None) | (HistoryProgress.ended_at > lower)),
    ).order_by(HistoryProgress.assigned_since)).all()
    topics, visited = {}, set()
    pending = {e.source + ':' + e.identity for e in events} | {p.topic_key for p in intervals}
    while pending:
        keys = sorted(pending)
        visited.update(keys)
        for index in range(0, len(keys), 500):
            for topic in session.scalars(select(HistoryTopic).where(HistoryTopic.key.in_(keys[index:index + 500]))):
                topics[topic.key] = topic
        pending = {parent for key in keys if key in topics for parent in topics[key].parents} - visited
    project_names = project_names or {}
    result = []
    for offset in range(4):
        monday = start - timedelta(weeks=offset)
        selected = [e for e in events if week_start(e.occurred_at) == monday]
        members = {}
        for e in selected:
            login = e.people[0]
            member = members.setdefault(login, dict(login=login, name=(people or {}).get(login, {}).get('name', login), projects={}))
            topic = topics.get(e.source + ':' + e.identity)
            resolved = _topics_for(topic, topics) if topic else [None]
            for target in resolved:
                project_key = (target.project if target else e.label)
                project = member['projects'].setdefault((e.source, project_key), dict(
                    name=project_names.get(project_key.casefold(), project_key), topics={}))
                unlinked_commit = target and target.kind == 'commit'
                key = 'other-code' if unlinked_commit else target.key if target else e.identity
                group = project['topics'].setdefault(key, dict(
                    title='Other code changes' if unlinked_commit else target.title if target else e.title,
                    url=None if unlinked_commit else target.url if target else e.url, activities=set(), events={}, progress=None, progress_since=None))
                # Legacy reviews have reliable authorship; legacy owner assignments do not.
                actual = login in (e.actors if e.actors is not None else e.people if e.kind == 'review' else [])
                if actual:
                    activity = 'Reviewed' if e.kind == 'review' else 'Completed' if e.kind in ('closed', 'merged') else 'Worked on'
                else:
                    activity = 'Completion observed' if e.kind in ('closed', 'merged') else 'Progress observed'
                group['activities'].add(activity)
                group['events'][e.key] = dict(detail=e.detail, title=e.title, url=e.url, observed=not actual,
                    date=utc(e.occurred_at).astimezone(LOCAL).strftime('%a %d %b · %H:%M'))
        week_lower = datetime.combine(monday, time.min, LOCAL).astimezone(timezone.utc)
        week_upper = datetime.combine(monday + timedelta(weeks=1), time.min, LOCAL).astimezone(timezone.utc)
        for interval in intervals:
            interval_end = utc(interval.ended_at) if interval.ended_at else now
            if utc(interval.assigned_since) >= week_upper or interval_end <= week_lower:
                continue
            target = topics.get(interval.topic_key)
            if not target:
                continue
            as_of = min(interval_end, week_upper - timedelta(microseconds=1), now)
            finished = interval.ended_at is not None and utc(interval.ended_at) < week_upper and utc(interval.ended_at) <= now
            label = progress_label(interval, as_of, finished)
            for login in interval.people:
                if login not in allowed:
                    continue
                member = members.setdefault(login, dict(login=login, name=(people or {}).get(login, {}).get('name', login), projects={}))
                project = member['projects'].setdefault(('github', target.project), dict(
                    name=project_names.get(target.project.casefold(), target.project), topics={}))
                group = project['topics'].setdefault(target.key, dict(title=target.title, url=target.url,
                    activities=set(), events={}, progress=None, progress_since=None))
                if group['progress_since'] is None or utc(interval.assigned_since) >= group['progress_since']:
                    group['progress'], group['progress_since'] = label, utc(interval.assigned_since)
                start_date = utc(interval.started_at).astimezone(LOCAL).strftime('%d %b %Y')
                group['events']['progress:' + str(interval.id)] = dict(
                    detail=f'{label}. First observed in progress: {start_date}. Elapsed calendar time, not working time.'
                           + (f' Observation ended: {interval.end_reason}.' if finished and interval.end_reason else ''),
                    title=target.title, url=target.url, observed=True,
                    date=utc(as_of).astimezone(LOCAL).strftime('%a %d %b · %H:%M'))
        for member in members.values():
            for project in member['projects'].values():
                for group in project['topics'].values():
                    group['activities'] = [a for a in ('Worked on', 'Reviewed', 'Completed', 'Completion observed', 'Progress observed') if a in group['activities']]
                    # Once the topic has contributions, generic observations stay in its details.
                    if any(a in group['activities'] for a in ('Worked on', 'Reviewed', 'Completed')) and 'Progress observed' in group['activities']:
                        group['activities'].remove('Progress observed')
                    group['events'] = list(group['events'].values())
                project['topics'] = sorted(project['topics'].values(), key=lambda g: g['title'].casefold())
            member['projects'] = sorted(member['projects'].values(), key=lambda p: p['name'].casefold())
        members = sorted(members.values(), key=lambda p: (p['name'].casefold(), p['login']))
        title = 'This week' if monday == current else 'Last week' if monday == current - timedelta(weeks=1) else f'Week {monday.isocalendar().week:02d}'
        result.append(dict(title=title, start=monday, end=monday+timedelta(days=6), members=members))
    older = session.scalar(select(HistoryEvent.key).where(*filters, HistoryEvent.occurred_at < lower).limit(1))
    older_progress = session.scalar(select(HistoryProgress.id).where(progress_filter,
        HistoryProgress.assigned_since < lower,
        (HistoryProgress.ended_at.is_(None) | (HistoryProgress.ended_at > HistoryProgress.assigned_since))).limit(1))
    next_start = bottom - timedelta(weeks=1) if older or older_progress else None
    return result, next_start
