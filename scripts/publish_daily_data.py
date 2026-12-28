#!/usr/bin/env python3
"""Publish the daily data pull request when nothing in it needs a person.

    python scripts/publish_daily_data.py --repo OWNER/REPO --branch feature/daily-scrape-... \
        --head SHA --develop SHA

Merges the data pull request into develop, then opens and merges the
develop -> main promotion. Both are ordinary merge-commit pull requests; nothing
is pushed to develop or main. The data pull request must be the exact commit
this run pushed and may change only generated data files, so a later push to
the branch, or anything that is not data, is never merged here. A page counts
as data only when the scrape's month and year stamps are all that changed in it. The one
exception is Copilot's own fix: when the automatic review leaves a thread open,
Copilot is asked once to address it, and commits it adds on top of the run's
commit are accepted when they too change only generated data. Once Copilot has
finished, a thread it answered as fixed or as a wrong finding is resolved here.
The daily data always publishes: a review that blocks or does not finish, a
thread Copilot leaves open, and an open thread on a daily pull request whose
data this one carries are reported as warnings for a person to follow up, and
never hold the data back. The branch rules refuse to merge while a thread is
open, so a finding Copilot leaves is listed on the follow-up issue and its
thread is resolved. A thread a person opened is never resolved here and stops
the run. Each merge requires that:

- the required checks have passed on the exact head commit,
- develop is still the commit the run started from, so the promotion carries
  this run's data and nothing a person has not promoted. Daily data an earlier
  run merged into develop but could not promote is promoted with this run's.

Any other outcome leaves the pull request open and exits 1, so the run fails
and the workflow-failure email tells a person to merge it by hand.
"""
from preconditions import preconditions
import argparse
import os
import json
import re
import subprocess
import sys
import time

POLL_SECONDS = 20
CHECK_TIMEOUT = 20 * 60
REVIEW_TIMEOUT = 20 * 60
FIX_TIMEOUT = 45 * 60
HEAD_TIMEOUT = 2 * 60
# The account GitHub's automatic review posts as. A substring match would let
# any account with a similar name satisfy the review gate.
REVIEWER = 'copilot-pull-request-reviewer[bot]'
# How a Copilot fix commit is recognised: authored by the account that asked,
# committed and signed by GitHub on the agent's behalf, with this trailer. Any
# other commit on the branch after the run's commit needs a person.
FIXER_TRAILER = 'Co-authored-by: copilot-swe-agent[bot] <'
# Posted with the write-capable token: Copilot acts only on a comment from an
# account with write access. What a fix may touch is spelled out in AGENTS.md.
FIX_REQUEST = ('@copilot Address every open review thread on this pull request by committing to this branch. '
               'Follow "Review findings on daily data pull requests" in AGENTS.md: check each finding against '
               'the cited source before changing anything, change only generated data, and regenerate and '
               'verify the publication. Reply on every thread, starting the reply with "Fixed:", '
               '"No change needed:" or "Needs a person:".')
# The app Copilot's fix runs as, and the account its thread replies come from.
FIXER = 'copilot-swe-agent'
# How a reply has to start for its thread to be resolved here. Anything else,
# "Needs a person:" included, leaves the thread open.
SETTLED = ('fixed:', 'no change needed:')
# The one open issue that lists the findings published without an answer.
FOLLOW_UP = 'Daily data: review findings to follow up'
# The files a daily scrape generates. Code, workflows and pages are not data.
GENERATED = re.compile(r'(models\.json|current\.json|news\.json|og-image\.png|ig-image\.png|sitemap\.xml|llms\.txt'
                       r'|data/[^/]+\.jsonl?|social/[^/]+\.(png|json))')
# The scrape also keeps the month and year printed on these pages current
# (scrape_models.update_index_meta_description and update_page_years). A page
# is accepted only when those stamps are all that changed in it.
PAGES = ('index.html', 'history.html', 'news.html', 'about.html', 'privacy.html', 'terms.html')
STAMPS = (re.compile(r'(<meta name="description"[^>]*content="[^"]*?Updated )[A-Z][a-z]+ \d{4}(\.")'),
          re.compile(r'(Compare Top AI Models )\d{4}()'),
          re.compile(r'(AI Race Timeline )\d{4}()'),
          re.compile(r'(&copy; )\d{4}( US vs CHINA AI)'))
THREADS = '''query($owner: String!, $name: String!, $number: Int!, $cursor: String) {
  repository(owner: $owner, name: $name) { pullRequest(number: $number) {
    reviewThreads(first: 100, after: $cursor) { nodes { id isResolved path
      opened: comments(first: 1) { nodes { url author { login __typename } } }
      comments(last: 1) { nodes { author { login __typename } createdAt body } } }
      pageInfo { hasNextPage endCursor } } } } }'''
RESOLVE = 'mutation($thread: ID!) { resolveReviewThread(input: {threadId: $thread}) { thread { isResolved } } }'


class NeedsPerson(Exception):
    """Publication stopped; `recovery` says what a person has to do."""

    @preconditions(reason='text', recovery='?text')
    def __init__(self, reason, recovery=None):
        super().__init__(reason)
        self.recovery = recovery


@preconditions(message='text')
def warn(message):
    """Report a review problem that a person should follow up; publication continues."""
    print(f'::warning::{message}')
    if summary := os.environ.get('GITHUB_STEP_SUMMARY'):
        with open(summary, 'a', encoding='utf-8') as handle:
            print(f'\n- {message}', file=handle)


@preconditions(args='sequence', check='bool', token='?text')
def gh(args, check=True, token=None):
    """Run the GitHub CLI, as `token` when given; returns (exit code, stdout)."""
    env = {**os.environ, 'GH_TOKEN': token} if token else None
    done = subprocess.run(['gh', *args], capture_output=True, text=True, env=env)
    if check and done.returncode:
        raise NeedsPerson(f"gh {' '.join(args[:3])} failed: {done.stderr.strip()[:200]}")
    return done.returncode, done.stdout


@preconditions(repo='nonempty', pr='positive_int', head='nonempty', timeout='nonnegative')
def wait_for_checks(repo, pr, head, timeout):
    """Block until every required check has passed on this head commit."""
    deadline = time.monotonic() + timeout
    while True:
        _, out = gh(['pr', 'checks', str(pr), '--repo', repo, '--required', '--json', 'name,bucket'], check=False)
        try:
            checks = json.loads(out or '[]')
        except ValueError:
            checks = []
        buckets = {check['bucket'] for check in checks}
        if buckets & {'fail', 'cancel'}:
            failed = sorted(c['name'] for c in checks if c['bucket'] in ('fail', 'cancel'))
            raise NeedsPerson('required checks failed: ' + ', '.join(failed))
        if checks and buckets <= {'pass', 'skipping'}:
            if pull_request(repo, pr)['headRefOid'] != head:
                raise NeedsPerson('the pull request head changed while its checks ran')
            return
        if time.monotonic() >= deadline:
            raise NeedsPerson('required checks did not finish in time')
        time.sleep(POLL_SECONDS)


@preconditions(repo='nonempty', pr='positive_int', head='nonempty', timeout='nonnegative')
def wait_for_review(repo, pr, head, timeout):
    """Wait for the automatic reviewer to review this head commit.

    The wait gives Copilot's findings a chance to be fixed before publication;
    a review that blocks or does not arrive in time is only reported.
    """
    deadline = time.monotonic() + timeout
    while True:
        reviews, page = [], 1
        while True:  # every page: the decisive review may not be on the first
            _, out = gh(['api', f'repos/{repo}/pulls/{pr}/reviews?per_page=100&page={page}'])
            batch = json.loads(out)
            reviews += batch
            if len(batch) < 100:
                break
            page += 1
        mine = [review for review in reviews
                if review.get('commit_id') == head and (review.get('user') or {}).get('login') == REVIEWER]
        if mine:
            # The reviewer's latest word on this commit decides. A request for
            # changes, or a review that was dismissed, is not a finished review.
            latest = max(mine, key=lambda review: review.get('submitted_at') or '')
            if latest.get('state') not in ('COMMENTED', 'APPROVED'):
                warn(f"The automatic review on #{pr} is {str(latest.get('state')).lower().replace('_', ' ')}; "
                     'publishing anyway.')
            return
        if time.monotonic() >= deadline:
            warn(f'The automatic review did not finish on #{pr} in time; publishing anyway.')
            return
        time.sleep(POLL_SECONDS)


@preconditions(repo='nonempty', pr='positive_int')
def open_threads(repo, pr):
    """The unresolved review threads, each with its latest comment."""
    owner, name = repo.split('/', 1)
    found, cursor = [], None
    while True:
        args = ['api', 'graphql', '-f', 'query=' + THREADS, '-F', f'owner={owner}', '-F', f'name={name}',
                '-F', f'number={pr}']
        if cursor:
            args += ['-F', f'cursor={cursor}']
        _, out = gh(args)
        payload = json.loads(out)
        if payload.get('errors'):
            raise NeedsPerson('review threads could not be read')
        threads = payload['data']['repository']['pullRequest']['reviewThreads']
        found += [node for node in threads['nodes'] if not node['isResolved']]
        if not threads['pageInfo']['hasNextPage']:
            return found
        cursor = threads['pageInfo']['endCursor']


@preconditions(commit='mapping', requester='nonempty')
def copilot_commit(commit, requester):
    detail = commit.get('commit') or {}
    return ((commit.get('author') or {}).get('login') == requester
            and (commit.get('committer') or {}).get('login') == 'web-flow'
            and bool((detail.get('verification') or {}).get('verified'))
            and FIXER_TRAILER in (detail.get('message') or ''))


@preconditions(repo='nonempty', head='nonempty')
def release_checks(repo, head):
    """Start the workflow runs GitHub holds for approval on a Copilot push.

    Called only after the push is known to be Copilot's and to change nothing
    but generated data. A run that cannot be started leaves its check pending,
    and the wait for checks then stops for a person.
    """
    _, out = gh(['api', f'repos/{repo}/actions/runs?head_sha={head}&per_page=100'])
    for run in json.loads(out).get('workflow_runs') or []:
        if run.get('conclusion') == 'action_required':
            gh(['run', 'rerun', str(run['id']), '--repo', repo], check=False)


@preconditions(repo='nonempty', pr='positive_int', asked='nonempty')
def fix_finished(repo, pr, asked):
    """Whether Copilot has ended the work it was asked for after `asked`.

    The automatic reviewer records the same kinds of event under its own app,
    so only events from the fixer's app are read.
    """
    page = 1
    while True:
        _, out = gh(['api', f'repos/{repo}/issues/{pr}/timeline?per_page=100&page={page}'])
        events = json.loads(out)
        for event in events:
            if ((event.get('performed_via_github_app') or {}).get('slug') != FIXER
                    or (event.get('created_at') or '') <= asked):
                continue
            if event.get('event') == 'copilot_work_finished_failure':
                warn(f'Copilot could not finish addressing the review threads on #{pr}.')
                return True
            if event.get('event') == 'copilot_work_finished':
                return True
        if len(events) < 100:
            return False
        page += 1


@preconditions(thread='mapping', asked='nonempty')
def settled(thread, asked):
    """Whether Copilot's fix answered this thread as fixed or as a wrong finding."""
    last = ((thread.get('comments') or {}).get('nodes') or [{}])[-1] or {}
    author = last.get('author') or {}
    verdict = (last.get('body') or '').lstrip(' *_#>\n').casefold()
    return (author.get('__typename') == 'Bot' and author.get('login') == FIXER
            and (last.get('createdAt') or '') > asked and verdict.startswith(SETTLED))


@preconditions(repo='nonempty', pr='positive_int', head='nonempty', timeout='nonnegative')
def copilot_fix(repo, pr, head, timeout):
    """Ask Copilot to clear the open review threads; returns the head to merge.

    Copilot commits its fix to the branch and replies on each thread. When its
    work has finished, the threads it answered as fixed or as a wrong finding
    are resolved here. A thread it left for a person, did not answer, or had
    not answered when the time ran out stays open and is reported; it does not
    stop publication. The branch may only have moved forward from the run's
    commit, by Copilot's commits alone.
    """
    # Copilot authors its commits as the account that asked.
    _, out = gh(['api', 'user'])
    requester = json.loads(out)['login']
    _, out = gh(['api', '-X', 'POST', f'repos/{repo}/issues/{pr}/comments', '-f', 'body=' + FIX_REQUEST])
    asked = json.loads(out)['created_at']
    print(f'Review threads are open on #{pr}; asked Copilot to address them.')
    deadline = time.monotonic() + timeout
    while True:
        # Read before the threads: Copilot replies before it reports the end.
        finished = fix_finished(repo, pr, asked)
        threads = open_threads(repo, pr)
        if not threads:
            break
        if finished:
            answered = [thread for thread in threads if settled(thread, asked)]
            for thread in answered:
                gh(['api', 'graphql', '-f', 'query=' + RESOLVE, '-f', f"thread={thread['id']}"])
            print(f'Copilot answered {len(answered)} of {len(threads)} open review threads on #{pr}; '
                  f'resolved {len(answered)}.')
            if len(answered) < len(threads):
                warn(f'Copilot left {len(threads) - len(answered)} review thread(s) on #{pr} for a person; '
                     'publishing anyway.')
            break
        if time.monotonic() >= deadline:
            warn(f'Copilot did not clear the open review threads on #{pr} in time; publishing anyway.')
            break
        time.sleep(POLL_SECONDS)
    fixed = pull_request(repo, pr)['headRefOid']
    if fixed != head:
        _, out = gh(['api', f'repos/{repo}/compare/{head}...{fixed}'])
        compared = json.loads(out)
        commits = compared.get('commits') or []
        if compared.get('status') != 'ahead' or not commits or not all(
                copilot_commit(commit, requester) for commit in commits):
            raise NeedsPerson('the branch gained commits that are not Copilot fixes on top of this run')
        print(f'Copilot fixed #{pr} at {fixed[:7]}.')
    return fixed


@preconditions(repo='nonempty', pr='positive_int')
def hand_over(repo, pr):
    """Clear the review threads still open on a pull request that is about to merge.

    The branch rules refuse the merge while any thread is open. A finding the
    automatic reviewer raised is listed on the follow-up issue, so it is not
    lost, and its thread is resolved. A thread anyone else opened is theirs to
    resolve and stops publication.
    """
    threads = open_threads(repo, pr)
    if not threads:
        return
    links = []
    for thread in threads:
        opened = ((thread.get('opened') or {}).get('nodes') or [{}])[0] or {}
        author = opened.get('author') or {}
        if author.get('__typename') != 'Bot' or author.get('login') != REVIEWER.removesuffix('[bot]'):
            raise NeedsPerson(f'#{pr} has an open review thread that the automatic reviewer did not start')
        links.append(f"- [#{pr} {thread.get('path') or 'review thread'}]({opened.get('url')})")
    try:
        issue = record_findings(repo, '\n'.join(links))
        warn(f'Publishing #{pr} with {len(links)} unanswered review finding(s); listed on #{issue} for a person.')
    except (NeedsPerson, ValueError) as reason:  # the list is a convenience; the data still publishes
        warn(f'Publishing #{pr} with unanswered review findings that could not be listed on an issue ({reason}): '
             + ' '.join(links))
    for thread in threads:
        gh(['api', 'graphql', '-f', 'query=' + RESOLVE, '-f', f"thread={thread['id']}"])


@preconditions(repo='nonempty', body='nonempty')
def record_findings(repo, body):
    """Add the findings to the open follow-up issue, or open it; returns its number."""
    token = os.environ.get('ISSUES_TOKEN')
    _, out = gh(['issue', 'list', '--repo', repo, '--state', 'open', '--limit', '1000', '--json', 'number,title'],
                token=token)
    for issue in json.loads(out):
        if issue['title'] == FOLLOW_UP:
            gh(['issue', 'comment', str(issue['number']), '--repo', repo, '--body', body], token=token)
            return issue['number']
    _, url = gh(['issue', 'create', '--repo', repo, '--title', FOLLOW_UP, '--body', body], token=token)
    return int(url.strip().rsplit('/', 1)[-1])


@preconditions(repo='nonempty', pr='json')
def pull_request(repo, pr):
    _, out = gh(['pr', 'view', str(pr), '--repo', repo, '--json',
                 'number,state,headRefOid,baseRefName,headRefName,mergeCommit,isCrossRepository'])
    return json.loads(out)


@preconditions(repo='nonempty', pr='positive_int', head='nonempty', base='nonempty', review='bool', base_tip='?text')
def merge_when_clean(repo, pr, head, base, review, base_tip=None):
    """Merge with a merge commit once the gates hold; returns the merge commit.

    Checks and review take minutes. The pull request and its base are read
    again immediately before merging, so one that was retargeted, closed or
    pushed to in the meantime, or a base that moved, is not merged.
    """
    wait_for_checks(repo, pr, head, CHECK_TIMEOUT)
    if review:
        wait_for_review(repo, pr, head, REVIEW_TIMEOUT)
    hand_over(repo, pr)
    current = pull_request(repo, pr)
    if (current['state'] != 'OPEN' or current['baseRefName'] != base or current['headRefOid'] != head
            or current['isCrossRepository']):
        raise NeedsPerson('the pull request changed while its checks and review ran')
    if base_tip and branch_tip(repo, base) != base_tip:
        raise NeedsPerson(f'{base} changed while the checks and review ran')
    gh(['pr', 'merge', str(pr), '--repo', repo, '--merge', '--match-head-commit', head])
    merged = pull_request(repo, pr)
    if merged['state'] != 'MERGED' or merged['headRefOid'] != head or not merged.get('mergeCommit'):
        raise NeedsPerson('GitHub did not report the merge')
    return merged['mergeCommit']['oid']


@preconditions(repo='nonempty', branch='nonempty')
def branch_tip(repo, branch):
    _, out = gh(['api', f'repos/{repo}/git/ref/heads/{branch}'])
    return json.loads(out)['object']['sha']


@preconditions(patch='?text')
def stamps_only(patch):
    """True when a page's diff changes nothing but the scrape's month and year stamps."""
    def blank(line):
        for stamp in STAMPS:
            line = stamp.sub(r'\g<1>\g<2>', line)
        return line
    lines = (patch or '').split('\n')
    removed = [line[1:] for line in lines if line.startswith('-')]
    added = [line[1:] for line in lines if line.startswith('+')]
    # Each removed line is replaced by the same line with a new stamp. A line
    # that is identical on both sides was moved, which is not a stamp change.
    return (bool(removed) and len(removed) == len(added)
            and all(old != new and blank(old) == blank(new) for old, new in zip(removed, added)))


@preconditions(files='sequence')
def outside_data(files):
    """The paths among these changed files that are not generated data, including the old name of a rename."""
    paths = []
    for item in files:
        names = [name for name in (item.get('filename'), item.get('previous_filename')) if name]
        if (len(names) == 1 and names[0] in PAGES and item.get('status') == 'modified'
                and stamps_only(item.get('patch'))):
            continue
        paths.extend(name for name in names if not GENERATED.fullmatch(name))
    return paths


@preconditions(repo='nonempty', pr='positive_int')
def not_generated(repo, pr):
    """Every path the pull request changes that is not generated data."""
    paths, page = [], 1
    while True:
        _, out = gh(['api', f'repos/{repo}/pulls/{pr}/files?per_page=100&page={page}'])
        files = json.loads(out)
        paths += outside_data(files)
        if len(files) < 100:
            return sorted(paths)
        page += 1


@preconditions(repo='nonempty', pr='positive_int')
def carried_pulls(repo, pr):
    """Unmerged daily pull requests whose data this one carries.

    A run that finds an unmerged daily pull request builds on it and closes it,
    so that pull request's head is one of this one's commits until the data
    reaches develop.
    """
    commits, page = set(), 1
    while True:
        _, out = gh(['api', f'repos/{repo}/pulls/{pr}/commits?per_page=100&page={page}'])
        batch = json.loads(out)
        commits.update(commit['sha'] for commit in batch)
        if len(batch) < 100:
            break
        page += 1
    carried, page = [], 1
    while True:  # every page: a superseded pull request may be far down the list
        _, out = gh(['api', f'repos/{repo}/pulls?state=all&base=develop&per_page=100&page={page}'])
        batch = json.loads(out)
        carried += [pull['number'] for pull in batch
                    if pull['number'] != pr and not pull.get('merged_at')
                    and pull['head']['ref'].startswith('feature/daily-scrape-') and pull['head']['sha'] in commits]
        if len(batch) < 100:
            return sorted(carried)
        page += 1


@preconditions(repo='nonempty', develop='nonempty')
def only_daily_data(repo, develop):
    """Whether everything develop holds that main lacks is daily data this automation merged.

    A promotion that failed leaves its data on develop. The next run may
    promote that data with its own, but nothing else: every commit on
    develop's own line must be the merge of a daily data pull request, and the
    files that differ from main must all be generated data.
    """
    _, out = gh(['api', f'repos/{repo}/compare/main...{develop}'])
    compared = json.loads(out)
    ahead = {commit['sha']: commit for commit in compared.get('commits') or []}
    files = compared.get('files') or []
    # GitHub cuts long comparisons short; one that may be incomplete proves nothing.
    if compared.get('total_commits') != len(ahead) or len(files) >= 300 or outside_data(files):
        return False
    merges, page = {}, 1
    while True:
        _, out = gh(['api', f'repos/{repo}/pulls?state=closed&base=develop&per_page=100&page={page}'])
        batch = json.loads(out)
        merges.update({pull['merge_commit_sha']: pull['head']['sha'] for pull in batch
                       if pull.get('merged_at') and pull['head']['ref'].startswith('feature/daily-scrape-')
                       and (pull['head'].get('repo') or {}).get('full_name') == repo})
        if len(batch) < 100:
            break
        page += 1
    tip = develop
    while tip in ahead:
        parents = [parent['sha'] for parent in ahead[tip]['parents']]
        if len(parents) != 2 or merges.get(tip) != parents[1]:
            return False
        tip = parents[0]
    return True


@preconditions(repo='nonempty', branch='nonempty', head='nonempty', started_from='nonempty', promoted='bool')
def publish(repo, branch, head, started_from, promoted):
    if not promoted and not only_daily_data(repo, started_from):
        raise NeedsPerson('develop held changes not yet on main before this run',
                          'Merge the data pull request and promote develop by hand.')
    data = pull_request(repo, branch)
    if (data['state'] != 'OPEN' or data['baseRefName'] != 'develop' or data['isCrossRepository']
            or not data['headRefName'].startswith('feature/daily-scrape-')):
        raise NeedsPerson('this is not an open daily data pull request into develop')
    # Only the commit this run generated, and only data. Anything pushed to
    # the branch afterwards, or any code, workflow or page change, needs review.
    if data['headRefOid'] != head:
        raise NeedsPerson('the pull request head is not the commit this run pushed')
    other = not_generated(repo, data['number'])
    if other:
        raise NeedsPerson('the pull request changes files that are not generated data: ' + ', '.join(other[:5]))
    # Anything merged into develop during the run would ride along to main.
    if branch_tip(repo, 'develop') != started_from:
        raise NeedsPerson('develop changed while the scrape ran')
    # This review sees the carried data again; a finding left open on the pull
    # request it first appeared in is reported for a person to answer there.
    for number in carried_pulls(repo, data['number']):
        if open_threads(repo, number):
            warn(f'#{number}, whose data this pull request carries, has an open review thread: '
                 f'https://github.com/{repo}/pull/{number}/files')
    wait_for_checks(repo, data['number'], head, CHECK_TIMEOUT)
    wait_for_review(repo, data['number'], head, REVIEW_TIMEOUT)
    if open_threads(repo, data['number']):
        data['headRefOid'] = copilot_fix(repo, data['number'], head, FIX_TIMEOUT)
        other = not_generated(repo, data['number'])
        if other:
            raise NeedsPerson('the fix changes files that are not generated data: ' + ', '.join(other[:5]))
        if data['headRefOid'] != head:
            release_checks(repo, data['headRefOid'])
    develop = merge_when_clean(repo, data['number'], data['headRefOid'], 'develop', review=True,
                               base_tip=started_from)
    print(f"Merged data pull request #{data['number']} into develop at {develop[:7]}.")
    # A merged feature branch is never left behind. Failing to delete it does not undo the merge.
    gh(['api', '-X', 'DELETE', f"repos/{repo}/git/refs/heads/{data['headRefName']}"], check=False)
    try:
        promote(repo, data, develop, started_from)
    except NeedsPerson as reason:
        # The data pull request is merged; telling a person to merge it would mislead.
        raise NeedsPerson(str(reason), reason.recovery or
                          f"Data pull request #{data['number']} is already merged into develop. "
                          'Review develop and promote it to main by hand.') from reason


@preconditions(repo='nonempty', data='mapping', develop='nonempty', started_from='nonempty')
def promote(repo, data, develop, started_from):
    _, out = gh(['api', f'repos/{repo}/commits/{develop}'])
    parents = [parent['sha'] for parent in json.loads(out)['parents']]
    if parents != [started_from, data['headRefOid']]:
        raise NeedsPerson('the data merged onto a develop commit this run did not start from')
    text = ['--title', f"Publish daily data from #{data['number']}",
            '--body', f"Promotes #{data['number']}. Opened and merged by the daily scrape after its "
                      'required checks passed.']
    # A promotion an earlier run could not finish is still open and now holds this data too.
    _, out = gh(['api', f"repos/{repo}/pulls?state=open&base=main&head={repo.split('/', 1)[0]}:develop"])
    if unfinished := json.loads(out):
        promotion = unfinished[0]['number']
        gh(['pr', 'edit', str(promotion), '--repo', repo, *text])
    else:
        _, url = gh(['pr', 'create', '--repo', repo, '--base', 'main', '--head', 'develop', *text])
        promotion = int(url.strip().rsplit('/', 1)[-1])
    waiting = (f"Data pull request #{data['number']} is already merged into develop. "
               f'Promotion #{promotion} is open: review and merge it by hand.')
    # An open pull request takes a moment to show the commit just merged into its head branch.
    deadline = time.monotonic() + HEAD_TIMEOUT
    while pull_request(repo, promotion)['headRefOid'] != develop:
        if time.monotonic() >= deadline:
            raise NeedsPerson(f'develop moved before promotion #{promotion} was opened', waiting)
        time.sleep(POLL_SECONDS)
    try:
        main = merge_when_clean(repo, promotion, develop, 'main', review=False)
    except NeedsPerson as reason:
        raise NeedsPerson(str(reason), waiting) from reason
    print(f'Promoted develop to main at {main[:7]} through #{promotion}.')


@preconditions()
def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--repo', required=True)
    parser.add_argument('--branch', required=True)
    parser.add_argument('--head', required=True, help='The commit this run pushed to the branch')
    parser.add_argument('--develop', required=True, help='The develop commit the run started from')
    parser.add_argument('--promoted', required=True, help='"true" when main already held that develop commit')
    args = parser.parse_args()
    try:
        publish(args.repo, args.branch, args.head, args.develop, args.promoted == 'true')
    except NeedsPerson as reason:
        recovery = reason.recovery or 'Review the open data pull request, then merge it and promote develop by hand.'
        print(f'::error::Daily data was not published automatically: {reason}. {recovery}')
        return 1
    return 0


if __name__ == '__main__':
    sys.exit(main())
