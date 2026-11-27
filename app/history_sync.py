"""Read-only collection of code contributions across repository branches and PRs."""
import json
from datetime import datetime, timedelta, timezone

from sqlalchemy import select

from .github import GitHubError, RateLimitError, related_issues
from .history import event, github_item, save_topic, utc
from .models import HistorySnapshot, HistoryTopic, Pull, SyncMeta


def _compare_commits(client, base, number):
    detail = client.get(f'{base}/pulls/{number}')
    comparison = f"{base}/compare/{detail['base']['sha']}...{detail['head']['sha']}"
    commits, seen, page = [], set(), 1
    while True:
        data = client.get(comparison, per_page=100, page=page)
        batch = data['commits']
        fresh = [c for c in batch if c['sha'] not in seen]
        seen.update(c['sha'] for c in fresh)
        commits.extend(fresh)
        if len(commits) >= data['total_commits']:
            return commits
        if not fresh:
            raise GitHubError('Incomplete PR commit comparison')
        page += 1


def collect_commits(session, full_name, commits, cutoff, parent=None):
    """SHA-based attribution survives branch deletion, merges and repeated imports."""
    unknown = set()
    for commit in commits:
        sha = commit['sha']
        if len(commit.get('parents', [])) > 1:
            continue  # A merge does not represent another copy of its code changes.
        authored_at = (commit.get('commit', {}).get('author') or {}).get('date')
        if not authored_at or utc(authored_at) < cutoff:
            continue
        author = (commit.get('author') or {}).get('login')
        if not author:
            unknown.add(sha)
            continue  # Never substitute the committer or guess from the display name.
        message = (commit['commit'].get('message') or 'Code change').splitlines()[0]
        item = dict(source='github', identity=full_name.casefold() + '@' + sha,
                    topic_kind='commit', label=full_name, project=full_name,
                    title=message, url=commit.get('html_url') or f'https://github.com/{full_name}/commit/{sha}',
                    people=[author], parents=[parent] if parent else [])
        save_topic(session, item)
        event(session, item, 'commit', authored_at, message, actors=[author])
    return unknown


def sync_history(sessions, client, repo, now=None):
    """Cache complete collections; retain contributions and retry incomplete reads."""
    now = now or datetime.now(timezone.utc)
    cutoff = now - timedelta(weeks=4)
    full = repo['full_name']
    base = '/repos/' + full
    state_key = 'history_commits:' + full.casefold()
    warnings, unknown = [], set()
    with sessions() as session:
        previous = session.get(SyncMeta, state_key)
        state = json.loads(previous.value) if previous else {}
        pulls = session.scalars(select(Pull).where(Pull.repository_name == repo['name'])).all()
        heads = {s.key: s.payload for s in session.scalars(select(HistorySnapshot).where(
            HistorySnapshot.key.startswith('code:' + full.casefold() + ':')))}
    completed = []
    pull_batches = []
    association_prefix = 'code:' + full.casefold() + ':association:'
    associations = {key.removeprefix(association_prefix): value.get('parents', []) for key, value in heads.items() if key.startswith(association_prefix)}
    merge_shas = {key.removeprefix(association_prefix) for key, value in heads.items() if key.startswith(association_prefix) and value.get('merge')}
    association_completed = {}
    try:
        try:
            branches = list(client.pages(f'{base}/branches'))
        except RateLimitError:
            raise
        except GitHubError as exc:
            branches = []
            warnings.append(f'Branches unavailable: {exc}')
        for branch in branches:
            name, sha = branch['name'], branch['commit']['sha']
            key = 'code:' + full.casefold() + ':branch:' + name
            if heads.get(key, {}).get('sha') == sha:
                continue
            try:
                commits = list(client.pages(f'{base}/commits', sha=sha, since=cutoff.isoformat()))
                completed.append((key, {'sha': sha}, commits, None))
            except RateLimitError:
                raise
            except GitHubError as exc:
                warnings.append(f'Branch {name} unavailable: {exc}')
        for pull in pulls:
            if pull.state != 'open' and utc(pull.updated_at) < cutoff:
                continue
            key = 'code:' + full.casefold() + ':pull:' + str(pull.number)
            old = heads.get(key, {})
            sha, updated = pull.head_sha, utc(pull.updated_at).isoformat()
            try:
                # Get explicit issue links for closed PRs too, including the initial import.
                item = github_item(pull, full)
                if old.get('updated') != updated:
                    detail = client.get(f'{base}/pulls/{pull.number}')
                    if detail.get('merged') and detail.get('merge_commit_sha'):
                        merge_shas.add(detail['merge_commit_sha'])
                    if detail.get('node_id'):
                        item['related'] = related_issues(client, [detail]).get(pull.number, [])
                    if pull.state != 'open':
                        item['reviews'] = [dict(author=(r.get('user') or {}).get('login'),
                            state=r.get('state'), submitted_at=r.get('submitted_at'))
                            for r in client.pages(f'{base}/pulls/{pull.number}/reviews')]
                    pull_batches.append(item)
                if old.get('sha') != sha:
                    commits = list(client.pages(f'{base}/pulls/{pull.number}/commits'))
                    if len(commits) >= 250:
                        commits = _compare_commits(client, base, pull.number)
                    completed.append((key, {'sha': sha, 'updated': updated}, commits,
                                      'github:' + full.casefold() + '#' + str(pull.number)))
                elif old.get('updated') != updated:
                    completed.append((key, {'sha': sha, 'updated': updated}, [], None))
            except RateLimitError:
                raise
            except GitHubError as exc:
                warnings.append(f'PR #{pull.number} unavailable: {exc}')
        # PR membership links branch commits too; squash commits must not create
        # a second, unrelated code topic when they appear on the default branch.
        known_members = {c['sha'] for _, _, batch, parent in completed if parent for c in batch}
        for _, _, batch, parent in completed:
            if parent:
                continue
            for commit in batch:
                sha = commit['sha']
                if sha in known_members or sha in associations or len(commit.get('parents', [])) > 1:
                    continue
                author_date = (commit.get('commit', {}).get('author') or {}).get('date')
                if not author_date or utc(author_date) < cutoff:
                    continue
                try:
                    associated = list(client.pages(f'{base}/commits/{sha}/pulls'))
                    associations[sha] = []
                    for pr in associated:
                        if pr.get('merged_at') and pr.get('merge_commit_sha') == sha:
                            merge_shas.add(sha)
                            continue
                        parent_key = 'github:' + full.casefold() + '#' + str(pr['number'])
                        associations[sha].append(parent_key)
                        item = dict(source='github', identity=full.casefold() + '#' + str(pr['number']),
                            topic_kind='pull', project=full, label=full, title=pr['title'], url=pr['html_url'])
                        if pr.get('node_id'):
                            item['related'] = related_issues(client, [pr]).get(pr['number'], [])
                        pull_batches.append(item)
                    association_completed[sha] = {'parents': associations[sha], 'merge': sha in merge_shas}
                except RateLimitError:
                    raise
                except GitHubError as exc:
                    warnings.append(f'Commit {sha[:7]} topic links unavailable: {exc}')
        # Fetch issue headings only for explicit links whose metadata is not cached.
        linked_topics = []
        with sessions() as session:
            for item in pull_batches:
                for ref in item.get('related') or []:
                    identity = ref['repository'].casefold() + '#' + str(ref['number'])
                    saved = session.get(HistoryTopic, 'github:' + identity)
                    if saved and not saved.title.startswith('#'):
                        continue
                    try:
                        issue = client.get(f"/repos/{ref['repository']}/issues/{ref['number']}")
                        linked_topics.append(dict(source='github', identity=identity, topic_kind='issue',
                            title=issue['title'], url=issue['html_url'], label=ref['repository'], project=ref['repository']))
                    except RateLimitError:
                        raise
                    except GitHubError as exc:
                        warnings.append(f"Issue {identity} unavailable: {exc}")
                        linked_topics.append(dict(source='github', identity=identity, topic_kind='issue',
                            title='#' + str(ref['number']), url=f"https://github.com/{ref['repository']}/issues/{ref['number']}",
                            label=ref['repository'], project=ref['repository']))
        with sessions() as session:
            for item in linked_topics:
                save_topic(session, item)
            # Enrich reviews and topic links without producing state changes
            # already recorded by the repository sync.
            for item in pull_batches:
                save_topic(session, item)
                for review in item.get('reviews') or []:
                    if review.get('author') and review.get('state') in ('APPROVED', 'CHANGES_REQUESTED', 'COMMENTED', 'DISMISSED'):
                        event(session, item, 'review', review.get('submitted_at'),
                              'Review submitted: ' + review['state'].replace('_', ' ').lower(),
                              people=[review['author']], actors=[review['author']])
            for key, payload, commits, parent in completed:
                filtered = [c for c in commits if c['sha'] not in merge_shas]
                unknown.update(collect_commits(session, full, filtered, cutoff, parent))
                for commit in filtered:
                    topic = session.get(HistoryTopic, 'github:' + full.casefold() + '@' + commit['sha'])
                    if topic and associations.get(commit['sha']):
                        topic.parents = sorted(set(topic.parents or []) | set(associations[commit['sha']]))
                if not warnings:
                    session.merge(HistorySnapshot(key=key, source='github', payload=payload))
            for sha, payload in association_completed.items():
                session.merge(HistorySnapshot(key=association_prefix + sha, source='github', payload=payload))
            state.update(last_attempt=now.isoformat(), error='; '.join(warnings) or None)
            if not warnings:
                state['last_success'] = now.isoformat()
            state['unknown_authors'] = sorted(set(state.get('unknown_authors', [])) | unknown)
            session.merge(SyncMeta(key=state_key, value=json.dumps(state)))
            session.commit()
    except (GitHubError, ValueError, KeyError, TypeError) as exc:
        state.update(last_attempt=now.isoformat(), error=str(exc))
        with sessions() as session:
            session.merge(SyncMeta(key=state_key, value=json.dumps(state)))
            session.commit()
        if isinstance(exc, RateLimitError):
            raise
