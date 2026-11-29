"""Verification and worker workloads for the indexed benchmark."""
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import datetime, timezone
from functools import partial
from math import ceil
from statistics import median
from threading import Barrier
from time import perf_counter
from urllib.parse import quote

from bson import ObjectId
from pymongo import MongoClient, ReadPreference, timeout
from pymongo.errors import PyMongoError
from pymongo.uri_parser import parse_uri

from api import db as store

WORKERS = (1, 10, 20)
READ_MIX = 'Q1-Q3'
REPORT = 'Q4_teacher_report'


def timestamp():
    return datetime.now(timezone.utc).isoformat()


def error_details(error):
    details = {'type': type(error).__name__}
    if getattr(error, 'code', None) is not None:
        details['code'] = error.code
    return details


def _hello_member(reply, address):
    if reply.get('isWritablePrimary', reply.get('ismaster', False)):
        role = 'PRIMARY'
    elif reply.get('secondary'):
        role = 'SECONDARY'
    elif reply.get('arbiterOnly'):
        role = 'ARBITER'
    else:
        role = 'OTHER'
    return {'host': (reply.get('me') or address).lower(), 'role': role, 'health': 1,
            'setName': reply.get('setName'), 'observedAt': timestamp(),
            'reportedPrimary': (reply.get('primary') or '').lower()}


def _announced_hosts(reply):
    return {host.lower() for key in ('hosts', 'passives', 'arbiters')
            for host in reply.get(key, [])}


def _direct_connection_options():
    parsed = parse_uri(store.load_mongo_uri())
    excluded = {'replicaset', 'directconnection', 'loadbalanced', 'srvmaxhosts',
                'srvservicename', 'srvallowedhostssuffix', 'readpreference',
                'readpreferencetags', 'maxstalenessseconds'}
    options = {key.lower(): value for key, value in parsed['options'].items()
               if key.lower() not in excluded}
    for key in ('username', 'password'):
        if parsed[key] is not None:
            options[key] = parsed[key]
    options.update(directconnection=True, serverselectiontimeoutms=5000, connect=False)
    return quote(parsed['database'] or '', safe=''), options


def _topology_outcome(set_name, hosts, members):
    if not set_name or len(hosts) > 3 or len(members) > 3:
        return 'failed'
    if any(row['health'] != 1 or row['setName'] != set_name
           or row['role'] not in ('PRIMARY', 'SECONDARY') for row in members):
        return 'failed'
    if len(members) != len(hosts) or {row['host'] for row in members} != hosts:
        return 'insufficient'
    roles = Counter(row['role'] for row in members)
    return 'passed' if roles == {'PRIMARY': 1, 'SECONDARY': 2} else 'failed'


def inspect_replica_set(timeout_seconds):
    evidence = {'observedAt': timestamp(), 'method': 'replSetGetStatus',
                'setName': None, 'members': [], 'expectedHosts': [], 'limitations': []}
    try:
        with timeout(timeout_seconds):
            status = store.client.admin.command('replSetGetStatus', read_preference=ReadPreference.PRIMARY)
    except PyMongoError as error:
        evidence['limitations'].append({'command': 'replSetGetStatus', **error_details(error)})
    else:
        set_name = status.get('set')
        observed_at = str(status.get('date') or timestamp())
        members = [{'host': row['name'].lower(), 'role': row['stateStr'],
                    'health': row['health'], 'setName': set_name, 'observedAt': observed_at}
                   for row in status['members']]
        hosts = {row['host'] for row in members}
        evidence.update(setName=set_name, members=members, expectedHosts=sorted(hosts),
                        setDate=observed_at, outcome=_topology_outcome(set_name, hosts, members))
        return evidence

    evidence['method'] = 'hello'
    try:
        with timeout(timeout_seconds):
            reply = store.client.admin.command('hello', read_preference=ReadPreference.PRIMARY)
    except PyMongoError as error:
        evidence['limitations'].append({'command': 'hello', **error_details(error)})
        evidence['outcome'] = 'insufficient'
        return evidence

    set_name = reply.get('setName')
    announced = _announced_hosts(reply)
    hosts = set(announced)
    members = {}
    if reply.get('me'):
        member = _hello_member(reply, reply['me'])
        members[member['host']] = member
        hosts.add(member['host'])

    pending = hosts - members.keys()
    if pending:
        try:
            auth_database, options = _direct_connection_options()
        except PyMongoError as error:
            evidence['limitations'].append({'command': 'hello/direct', **error_details(error)})
        else:
            for host in sorted(pending):
                try:
                    with MongoClient(f'mongodb://{host}/{auth_database}', **options) as direct:
                        with timeout(timeout_seconds):
                            member_reply = direct.admin.command('hello')
                except PyMongoError as error:
                    evidence['limitations'].append({'command': 'hello', 'host': host,
                                                    **error_details(error)})
                    continue
                member = _hello_member(member_reply, host)
                if member['host'] != host:
                    evidence['limitations'].append({'command': 'hello', 'host': host,
                                                    'reportedHost': member['host']})
                    continue
                members[host] = member
                hosts.update(_announced_hosts(member_reply))

    observed = [members[host] for host in sorted(members)]
    outcome = _topology_outcome(set_name, hosts, observed)
    if set_name and not announced and len(hosts) < 3:
        outcome = 'insufficient'
    if outcome == 'passed':
        primary = next(row['host'] for row in observed if row['role'] == 'PRIMARY')
        if any(row['reportedPrimary'] not in ('', primary) for row in observed):
            evidence['limitations'].append({'reason': 'Các phản hồi hello không thống nhất về PRIMARY'})
            outcome = 'insufficient'
    evidence.update(setName=set_name, members=observed, expectedHosts=sorted(hosts),
                    maxWireVersion=reply.get('maxWireVersion'), outcome=outcome)
    return evidence


def _primary_database():
    return store.database.with_options(read_preference=ReadPreference.PRIMARY)


def benchmark_actor():
    actor = _primary_database().users.find_one({'role': 'STUDENT'}, sort=[('_id', 1)])
    if actor is None:
        raise RuntimeError('Thiếu tài khoản học sinh trong bộ dữ liệu benchmark')
    return actor


@contextmanager
def _trial_posts(topic, actor):
    """Identify this trial's inserts even when a write acknowledgement is ambiguous."""
    database = _primary_database()
    prefix = f'Benchmark {ObjectId()} '
    post_filter = {'spaceType': 'TOPIC', 'spaceId': topic['_id'],
                   'author.userId': actor['_id'], 'title': {'$regex': f'^{prefix}'}}

    def create(number):
        return store.create_post('TOPIC', topic['_id'], actor, f'{prefix}{number}',
                                 'Dữ liệu thử nghiệm benchmark')

    try:
        yield create, post_filter
    finally:
        ids = [post['_id'] for post in database.posts.find(post_filter, {'_id': 1})]
        if ids:
            database.comments.delete_many({'postId': {'$in': ids}})
            database.posts.delete_many({'_id': {'$in': ids}})


class SimulatedRollback(Exception):
    pass


def _comment_state(database, post_id, comment_id=None):
    post = database.posts.find_one({'_id': post_id}, {'commentCount': 1})
    query = {'postId': post_id}
    state = {'commentCount': post.get('commentCount') if post else None,
             'actualComments': database.comments.count_documents(query)}
    if comment_id is not None:
        state['commentExists'] = database.comments.find_one(
            {**query, '_id': comment_id}, {'_id': 1}) is not None
    return state


def _verify_transaction(case, database, topic, actor, timeout_seconds):
    evidence = {'case': case, 'observedAt': timestamp(), 'outcome': 'failed'}
    comment_id = None
    simulated = SimulatedRollback('Lỗi mô phỏng sau khi chèn phản hồi, trước khi tăng bộ đếm')

    def fail_after_insert(inserted_id):
        nonlocal comment_id
        comment_id = inserted_id
        raise simulated

    try:
        with _trial_posts(topic, actor) as (create, _):
            post_id = create(case)
            evidence['postId'] = post_id
            before = evidence['before'] = _comment_state(database, post_id)
            expected_error = False
            try:
                with timeout(timeout_seconds):
                    if case == 'commit':
                        comment_id = store.create_comment({'_id': post_id}, actor, 'Benchmark commit')
                    else:
                        store.create_comment({'_id': post_id}, actor, 'Benchmark rollback',
                                             _after_insert=fail_after_insert)
            except (PyMongoError, store.ForumError, SimulatedRollback) as error:
                evidence['error'] = error_details(error)
                expected_error = case == 'rollback' and error is simulated
                if expected_error:
                    evidence['error']['message'] = str(error)
            evidence['commentId'] = comment_id
            after = evidence['after'] = _comment_state(database, post_id, comment_id)
            initialized = before['commentCount'] == before['actualComments'] == 0
            committed = (case == 'commit' and 'error' not in evidence
                         and after['commentCount'] == after['actualComments'] == 1
                         and after.get('commentExists') is True)
            rolled_back = (expected_error and after['commentCount'] == after['actualComments'] == 0
                           and after.get('commentExists') is False)
            if initialized and (committed or rolled_back):
                evidence['outcome'] = 'passed'
    except (PyMongoError, store.ForumError) as error:
        evidence.update(outcome='failed', fixtureError=error_details(error))
    return evidence


def verify_transactions(topic, actor, timeout_seconds):
    database = _primary_database()
    return [_verify_transaction(case, database, topic, actor, timeout_seconds)
            for case in ('commit', 'rollback')]


def _error_label(error):
    code = getattr(error, 'code', None)
    return type(error).__name__ if code is None else f'{type(error).__name__} (code {code})'


def run_workload(tasks, workers, timeout_seconds):
    """Warm the pool and run fixed worker queues, measuring each attempted task."""
    started_at = None

    def start_trial():
        nonlocal started_at
        started_at = perf_counter()

    ready = Barrier(workers, timeout=timeout_seconds + 30)
    start = Barrier(workers, action=start_trial, timeout=timeout_seconds + 30)

    def worker(index):
        ready.wait()
        warmup_error = None
        try:
            with timeout(timeout_seconds):
                store.client.admin.command('ping', read_preference=ReadPreference.PRIMARY)
        except PyMongoError as error:
            warmup_error = _error_label(error)
        start.wait()
        readings = []
        for name, target, execute in tasks[index::workers]:
            row = {'operation': name, 'latencyMs': None}
            if target is not None:
                row['postId'] = target
            started = perf_counter()
            try:
                with timeout(timeout_seconds):
                    execute()
            except (PyMongoError, store.ForumError) as error:
                row.update(error=_error_label(error), timeout=bool(getattr(error, 'timeout', False)))
            else:
                row['latencyMs'] = (perf_counter() - started) * 1000
            readings.append(row)
        return readings, warmup_error, perf_counter()

    with ThreadPoolExecutor(max_workers=workers) as executor:
        futures = [executor.submit(worker, index) for index in range(workers)]
        results = [future.result() for future in futures]
    return {'elapsedSeconds': max(ended_at for _, _, ended_at in results) - started_at,
            'rows': [row for rows, _, _ in results for row in rows],
            'warmupErrors': dict(Counter(error for _, error, _ in results if error))}


def load_metrics(runs, names):
    elapsed = sum(run['elapsedSeconds'] for run in runs)
    rows = [row for run in runs for row in run['rows']]
    metrics = {}
    for name in names:
        selected = rows if name == READ_MIX else [row for row in rows if row['operation'] == name]
        latencies = sorted(row['latencyMs'] for row in selected if row['latencyMs'] is not None)
        errors = Counter(row['error'] for row in selected if 'error' in row)
        metrics[name] = {
            'attempted': len(selected), 'successes': len(latencies),
            'successPerSecond': len(latencies) / elapsed,
            'p50Ms': median(latencies) if latencies else None,
            'p95Ms': latencies[ceil(len(latencies) * .95) - 1] if latencies else None,
            'errorRate': sum(errors.values()) / len(selected),
            'errors': dict(errors), 'timeouts': sum(row.get('timeout', False) for row in selected),
        }
    return metrics


def _check_write_counts(database, run, post_filter, posts):
    successes = Counter(row.get('postId') for row in run['rows'] if row['latencyMs'] is not None)
    if not posts:
        actual = database.posts.count_documents(post_filter)
        return {'actualPosts': actual, 'successfulPosts': successes[None],
                'passed': actual == successes[None]}

    checked = []
    for post_id in posts:
        state = _comment_state(database, post_id)
        count = successes[post_id]
        checked.append({'postId': post_id, 'successfulComments': count, **state,
                        'passed': state['commentCount'] == state['actualComments'] == count})
    return {'posts': checked, 'passed': all(row['passed'] for row in checked)}


def measure_writes(topic, actor, operations, repeats, timeout_seconds):
    database = _primary_database()
    results = []
    for name in ('create_post', 'create_comment_separate', 'create_comment_shared'):
        for workers in WORKERS:
            runs = []
            for _ in range(repeats):
                with _trial_posts(topic, actor) as (create, post_filter):
                    posts = []
                    if name == 'create_post':
                        tasks = [(name, None, partial(create, index)) for index in range(operations)]
                    else:
                        fixture_count = workers if name == 'create_comment_separate' else 1
                        posts = [create(index) for index in range(fixture_count)]
                        targets = [posts[index % fixture_count] for index in range(operations)]
                        tasks = [(name, post_id, partial(store.create_comment,
                                  {'_id': post_id}, actor, 'Benchmark phản hồi'))
                                 for post_id in targets]
                    run = run_workload(tasks, workers, timeout_seconds)
                    run['consistency'] = _check_write_counts(database, run, post_filter, posts)
                    runs.append(run)
            results.append({'workers': workers, 'workload': name,
                            'metrics': load_metrics(runs, [name]), 'runs': runs})
    return results
