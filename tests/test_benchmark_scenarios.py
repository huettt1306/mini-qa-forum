"""Benchmark tests with fake MongoDB commands, transactions and collections."""
import io
import json
import os
import threading
import unittest
from contextlib import ExitStack, contextmanager, redirect_stderr, redirect_stdout
from functools import partial
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import MagicMock, patch
from xml.etree import ElementTree

from bson import ObjectId
from pymongo.errors import NetworkTimeout, OperationFailure

os.environ['MONGODB_URI'] = 'mongodb://unit-test.invalid:27017'

from benchmark import benchmark as runner
from benchmark import benchmark_scenarios as scenarios
from benchmark.benchmark_render import render


def replica_evidence(outcome='passed'):
    return {'outcome': outcome, 'setName': 'forum-rs', 'method': 'replSetGetStatus',
            'observedAt': '2026-11-29T00:00:00Z', 'expectedHosts': [], 'members': [],
            'limitations': []}


class ReplicaSetTest(unittest.TestCase):
    hosts = ['first:27017', 'second:27017', 'third:27017']

    def test_status_requires_three_healthy_members_with_the_expected_roles(self):
        members = [{'name': host, 'stateStr': role, 'health': 1}
                   for host, role in zip(self.hosts, ('PRIMARY', 'SECONDARY', 'SECONDARY'))]
        with patch.object(scenarios.store, 'client') as client:
            client.admin.command.return_value = {'set': 'forum-rs', 'members': members}
            result = scenarios.inspect_replica_set(1)
            self.assertEqual(result['outcome'], 'passed')
            self.assertEqual(result['setName'], 'forum-rs')
            self.assertEqual(result['expectedHosts'], self.hosts)
            self.assertTrue(all(row['observedAt'] for row in result['members']))

            members[2]['health'] = 0
            self.assertEqual(scenarios.inspect_replica_set(1)['outcome'], 'failed')

    def test_hello_probes_members_and_keeps_permission_evidence(self):
        primary, secondary, third = self.hosts
        replies = {
            host: {'setName': 'forum-rs', 'me': host, 'hosts': self.hosts,
                   'primary': primary, 'isWritablePrimary': host == primary,
                   'secondary': host != primary}
            for host in self.hosts
        }

        def direct(uri, **_):
            mock = MagicMock()
            mock.__enter__.return_value.admin.command.return_value = replies[uri.split('/')[2]]
            return mock

        with patch.object(scenarios.store, 'client') as client, \
             patch.object(scenarios, '_direct_connection_options', return_value=('admin', {})), \
             patch.object(scenarios, 'MongoClient', side_effect=direct) as connect:
            client.admin.command.side_effect = [OperationFailure('Unauthorized', code=13), replies[primary]]
            evidence = scenarios.inspect_replica_set(1)
            self.assertEqual(evidence['method'], 'hello')
            self.assertEqual(evidence['outcome'], 'passed')
            self.assertEqual(evidence['limitations'][0]['code'], 13)
            self.assertEqual([call.args[0] for call in connect.call_args_list],
                             [f'mongodb://{secondary}/admin', f'mongodb://{third}/admin'])

            client.admin.command.side_effect = [OperationFailure('Unauthorized', code=13), replies[primary]]
            replies[third]['setName'] = 'other-rs'
            self.assertEqual(scenarios.inspect_replica_set(1)['outcome'], 'failed')

    def test_three_advertised_hosts_without_three_observed_roles_are_insufficient(self):
        with patch.object(scenarios.store, 'client') as client, \
             patch.object(scenarios, '_direct_connection_options', return_value=('', {})), \
             patch.object(scenarios, 'MongoClient', side_effect=NetworkTimeout('unreachable')):
            client.admin.command.side_effect = [
                OperationFailure('Unauthorized', code=13),
                {'setName': 'forum-rs', 'hosts': self.hosts, 'me': self.hosts[0],
                 'isWritablePrimary': True},
            ]
            evidence = scenarios.inspect_replica_set(1)
            self.assertEqual(evidence['outcome'], 'insufficient')
            self.assertEqual(evidence['expectedHosts'], self.hosts)
            self.assertEqual(len(evidence['members']), 1)
            self.assertEqual(len(evidence['limitations']), 3)

    def test_direct_probe_preserves_tls_and_authentication_options(self):
        uri = ('mongodb://test-user:test-password@unit-test.invalid:27017/app'
               '?replicaSet=forum-rs&tls=true&authSource=admin&readPreference=secondary')
        with patch.object(scenarios.store, 'load_mongo_uri', return_value=uri):
            auth_database, options = scenarios._direct_connection_options()
        self.assertEqual(auth_database, 'app')
        self.assertEqual(options['authsource'], 'admin')
        self.assertTrue(options['tls'])
        self.assertTrue(options['directconnection'])
        self.assertNotIn('replicaset', options)
        self.assertNotIn('readpreference', options)


class TransactionTest(unittest.TestCase):
    def test_trial_cleanup_finds_a_post_inserted_before_a_timeout(self):
        database = MagicMock()
        topic, actor = {'_id': ObjectId()}, {'_id': ObjectId()}
        inserted = {'_id': ObjectId()}

        def ambiguous_insert(_, __, ___, title, ____):
            inserted['title'] = title
            raise NetworkTimeout('lost acknowledgement')

        def find(query, projection):
            self.assertEqual(query['spaceId'], topic['_id'])
            self.assertEqual(query['author.userId'], actor['_id'])
            self.assertEqual(projection, {'_id': 1})
            self.assertTrue(inserted['title'].startswith(query['title']['$regex'][1:]))
            return [inserted]

        database.posts.find.side_effect = find
        with patch.object(scenarios, '_primary_database', return_value=database), \
             patch.object(scenarios.store, 'create_post', side_effect=ambiguous_insert):
            with self.assertRaises(NetworkTimeout), scenarios._trial_posts(topic, actor) as (create, _):
                create(0)
        database.comments.delete_many.assert_called_once_with({'postId': {'$in': [inserted['_id']]}})
        database.posts.delete_many.assert_called_once_with({'_id': {'$in': [inserted['_id']]}})

    def test_real_write_path_commits_and_raises_before_increment_on_rollback(self):
        database, client, session = MagicMock(), MagicMock(), MagicMock()
        client.start_session.return_value.__enter__.return_value = session
        database.with_options.return_value = database
        topic = {'_id': ObjectId()}
        actor = {'_id': ObjectId(), 'fullName': 'Student', 'role': 'STUDENT'}
        stored_posts, stored_comments, pending = {}, {}, []
        transaction_exits = []
        session.start_transaction.side_effect = lambda: transaction()

        @contextmanager
        def transaction():
            try:
                yield
            except scenarios.SimulatedRollback as error:
                transaction_exits.append(error)
                self.assertEqual([collection for collection, _ in pending], ['comments'])
                raise
            else:
                transaction_exits.append(None)
                for collection, document in pending:
                    if collection == 'comments':
                        stored_comments[document['_id']] = document
                    else:
                        stored_posts[document]['commentCount'] += 1
            finally:
                pending.clear()

        def create_post(doc):
            post_id = ObjectId()
            stored_posts[post_id] = {'_id': post_id, **doc}
            return MagicMock(inserted_id=post_id)

        def insert_comment(doc, *, session):
            pending.append(('comments', doc))

        def increment_post(query, update, *, session):
            self.assertEqual(update, {'$inc': {'commentCount': 1}})
            pending.append(('posts', query['_id']))
            return MagicMock(matched_count=1)

        def count_comments(query):
            return sum(doc['postId'] == query['postId'] for doc in stored_comments.values())

        def delete_comments(query):
            targets = query['postId']['$in']
            for key in list(stored_comments):
                if stored_comments[key]['postId'] in targets:
                    del stored_comments[key]

        def delete_posts(query):
            for post_id in query['_id']['$in']:
                del stored_posts[post_id]

        database.topics.find_one.return_value = topic
        database.posts.insert_one.side_effect = create_post
        database.posts.update_one.side_effect = increment_post
        database.posts.find_one.side_effect = lambda query, _: stored_posts.get(query['_id'])
        database.posts.find.side_effect = lambda query, _: [
            row for row in stored_posts.values()
            if row['title'].startswith(query['title']['$regex'][1:])]
        database.posts.delete_many.side_effect = delete_posts
        database.comments.insert_one.side_effect = insert_comment
        database.comments.count_documents.side_effect = count_comments
        database.comments.find_one.side_effect = lambda query, _: stored_comments.get(query['_id'])
        database.comments.delete_many.side_effect = delete_comments

        with patch.object(scenarios.store, 'database', database), patch.object(scenarios.store, 'client', client):
            commit, rollback = scenarios.verify_transactions(topic, actor, 1)

        self.assertEqual([case['outcome'] for case in (commit, rollback)], ['passed', 'passed'])
        self.assertEqual(commit['before'], {'commentCount': 0, 'actualComments': 0})
        self.assertEqual(commit['after'], {'commentCount': 1, 'actualComments': 1, 'commentExists': True})
        self.assertEqual(rollback['after'], {'commentCount': 0, 'actualComments': 0, 'commentExists': False})
        self.assertEqual(rollback['error']['type'], 'SimulatedRollback')
        self.assertNotEqual(commit['postId'], rollback['postId'])
        self.assertNotEqual(commit['commentId'], rollback['commentId'])
        self.assertIsNone(transaction_exits[0])
        self.assertIsInstance(transaction_exits[1], scenarios.SimulatedRollback)
        self.assertIs(database.comments.insert_one.call_args.kwargs['session'], session)
        self.assertEqual(database.posts.update_one.call_count, 1)
        self.assertFalse(stored_posts)
        self.assertFalse(stored_comments)
        self.assertEqual(database.posts.delete_many.call_count, 2)


class WorkloadTest(unittest.TestCase):
    def test_read_mix_and_report_use_fixed_tasks_and_consume_cursor_in_worker(self):
        main_thread = threading.get_ident()
        consumed = MagicMock()

        def find(name):
            for index in range(2):
                self.assertNotEqual(threading.get_ident(), main_thread)
                consumed(name, index)
                yield index

        factories = {name: lambda name=name: find(name) for name in runner.ALL_QUERIES[:3]}
        ids = ({'_id': ObjectId()}, {'_id': ObjectId(), 'teacherId': ObjectId()},
               {'_id': ObjectId()}, {'_id': ObjectId()})
        with patch.object(scenarios.store, 'client') as client, \
             patch.object(runner, 'query_factories', return_value=factories) as query, \
             patch.object(runner, 'teacher_report', return_value=[]) as report:
            result = runner.measure_concurrency(ids, operations=20, repeats=3, timeout_seconds=1)

        query.assert_called_once_with(ids[0], ids[2], ids[3])
        self.assertEqual(report.call_count, 20 * 3 * 3)
        self.assertEqual(consumed.call_count, 20 * 3 * 3 * 3 * 2)
        self.assertEqual(client.admin.command.call_count, (1 + 10 + 20) * 2 * 3)
        for group in result:
            expected = 180 if group['workload'] == scenarios.READ_MIX else 60
            self.assertEqual(group['metrics'][group['workload']]['successes'], expected)
            self.assertEqual(len(group['runs']), 3)
            for name in factories.keys() & group['metrics'].keys():
                self.assertEqual(group['metrics'][name]['successes'], 60)

    def test_mixed_read_metrics_count_timeout_and_mongo_write_conflict_separately(self):
        def fail(error):
            raise error

        tasks = [('query', None, call) for call in (
            lambda: None,
            partial(fail, NetworkTimeout('timeout')),
            partial(fail, OperationFailure('write conflict', code=112)),
        )]
        with patch.object(scenarios.store, 'client'):
            run = scenarios.run_workload(tasks, 1, 1)
        metrics = scenarios.load_metrics([run], ['query'])['query']
        self.assertEqual(metrics['errors'], {'NetworkTimeout': 1, 'OperationFailure (code 112)': 1})
        self.assertEqual(metrics['timeouts'], 1)
        self.assertEqual(metrics['errorRate'], 2 / 3)
        self.assertEqual(metrics['successPerSecond'], 1 / run['elapsedSeconds'])
        self.assertEqual(metrics['p50Ms'], metrics['p95Ms'])

    def test_write_modes_target_one_post_per_worker_or_a_shared_post(self):
        plans = []

        @contextmanager
        def trial_posts(*_):
            create = MagicMock(side_effect=lambda _: ObjectId())
            yield create, {}

        def workload(tasks, workers, _):
            name = tasks[0][0]
            assignments = [{target for _, target, _ in tasks[index::workers]}
                           for index in range(workers)]
            plans.append((name, assignments))
            return {'elapsedSeconds': 1, 'rows': [
                {'operation': name, 'latencyMs': 1} for _ in tasks], 'warmupErrors': {}}

        with patch.object(scenarios, '_primary_database'), \
             patch.object(scenarios, '_trial_posts', side_effect=trial_posts), \
             patch.object(scenarios, 'run_workload', side_effect=workload), \
             patch.object(scenarios, '_check_write_counts', return_value={'passed': True}) as check:
            groups = scenarios.measure_writes({}, {}, 20, 3, 1)

        self.assertEqual(len(groups), 9)
        self.assertEqual(check.call_count, 27)
        for name, targets_per_worker in plans:
            self.assertTrue(all(len(targets) == 1 for targets in targets_per_worker))
            expected = len(targets_per_worker) if name == 'create_comment_separate' else 1
            self.assertEqual(len(set.union(*targets_per_worker)), expected)

    def test_write_counts_detect_a_counter_or_persisted_success_mismatch(self):
        database = MagicMock()
        healthy, unexpected_write, wrong_counter = ObjectId(), ObjectId(), ObjectId()
        run = {'rows': [{'postId': healthy, 'latencyMs': 1},
                        {'postId': unexpected_write, 'latencyMs': None},
                        {'postId': wrong_counter, 'latencyMs': 1}]}
        with patch.object(scenarios, '_comment_state', side_effect=[
            {'commentCount': 1, 'actualComments': 1},
            {'commentCount': 1, 'actualComments': 1},
            {'commentCount': 0, 'actualComments': 1},
        ]):
            result = scenarios._check_write_counts(database, run, {}, [healthy, unexpected_write, wrong_counter])
        self.assertFalse(result['passed'])
        self.assertEqual([post['passed'] for post in result['posts']], [True, False, False])


class BenchmarkEntryPointTest(unittest.TestCase):
    def test_reuse_with_wrong_manifest_stops_before_measurement_or_reset(self):
        args = runner.parse_args(['--scales', '5000', '--reuse-existing', '--phase', 'after'])
        with TemporaryDirectory() as folder, ExitStack() as stack:
            destination = Path(folder)
            manifest = destination / 'manifest.json'
            manifest.write_text(json.dumps({'scale': 50000}), encoding='utf-8')
            database = stack.enter_context(patch.object(runner, 'database'))
            stack.enter_context(patch.object(runner, 'MANIFEST', manifest))
            stack.enter_context(patch.object(runner, 'output_dir', return_value=destination))
            stack.enter_context(patch.object(runner, 'validate_scale'))
            stack.enter_context(patch.object(runner, 'verify_indexes'))
            stack.enter_context(patch.object(runner, 'sample_ids'))
            stack.enter_context(patch.object(runner, 'dataset_signature', return_value={'scale': 5000}))
            measure = stack.enter_context(patch.object(runner, 'measure'))
            restore = stack.enter_context(patch.object(runner.subprocess, 'run'))

            with self.assertRaisesRegex(RuntimeError, 'không khớp manifest'):
                runner.run(args)

            measure.assert_not_called()
            database.drop_collection.assert_not_called()
            restore.assert_not_called()
            self.assertTrue(manifest.is_file())
            self.assertFalse((destination / 'results.json').exists())

    def test_index_run_restores_seed_after_measurement_failure(self):
        args = runner.parse_args(['--scales', '5000'])
        with TemporaryDirectory() as folder, ExitStack() as stack, redirect_stdout(io.StringIO()):
            destination = Path(folder)
            manifest = destination / 'manifest.json'
            database = stack.enter_context(patch.object(runner, 'database'))
            database.list_collection_names.return_value = ['posts']
            stack.enter_context(patch.object(runner, 'MANIFEST', manifest))
            stack.enter_context(patch.object(runner, 'output_dir', return_value=destination))
            stack.enter_context(patch.object(runner, 'append_to_scale'))
            stack.enter_context(patch.object(runner, 'sample_ids'))
            stack.enter_context(patch.object(runner, 'dataset_signature', return_value={}))
            stack.enter_context(patch.object(runner, 'measure', side_effect=RuntimeError('measurement failed')))
            ensure = stack.enter_context(patch.object(runner, 'ensure_indexes'))
            restore = stack.enter_context(patch.object(runner.subprocess, 'run'))

            with self.assertRaisesRegex(RuntimeError, 'measurement failed'):
                runner.run(args)

            database.drop_collection.assert_called_once_with('posts')
            restore.assert_called_once_with([runner.sys.executable, str(runner.ROOT / 'seed.py')], check=True)
            ensure.assert_called_once_with()
            self.assertFalse(manifest.exists())

    def test_standalone_saves_failed_evidence_and_never_resets(self):
        args = runner.parse_args(['--mode', 'writes', '--scales', '5000', '--location', 'Hanoi'])
        cases = [{'case': 'commit', 'outcome': 'passed'}, {'case': 'rollback', 'outcome': 'failed'}]
        with TemporaryDirectory() as folder, ExitStack() as stack, redirect_stdout(io.StringIO()):
            def mock(name, **kwargs):
                return stack.enter_context(patch.object(runner, name, **kwargs))

            database = mock('database')
            database.name = 'school_forum'
            database.client.options.pool_options.max_pool_size = 10
            database.client.options.server_selection_timeout = 5
            mock('output_dir', return_value=Path(folder))
            mock('inspect_replica_set', return_value=replica_evidence())
            mock('validate_scale', return_value={})
            mock('verify_indexes')
            mock('sample_ids', return_value=({}, {}, {}, {}))
            mock('dataset_signature', return_value={})
            mock('benchmark_actor')
            mock('verify_transactions', return_value=cases)
            load = mock('measure_writes')
            restore = stack.enter_context(patch.object(runner.subprocess, 'run'))

            self.assertEqual(runner.run(args), 1)
            saved = json.loads((Path(folder) / 'results.json').read_text())
            self.assertEqual(saved['verification']['transactions'], cases)
            self.assertFalse(saved['verification']['passed'])
            self.assertTrue((Path(folder) / 'benchmark_load.csv').is_file())
            load.assert_not_called()
            restore.assert_not_called()
            database.list_collection_names.assert_not_called()
            database.drop_collection.assert_not_called()

    def test_suite_reuses_lifecycle_and_runs_read_before_write_at_every_scale(self):
        args = runner.parse_args(['--mode', 'suite', '--location', 'Hanoi'])
        events = []
        cases = [{'case': name, 'outcome': 'passed'} for name in ('commit', 'rollback')]
        with TemporaryDirectory() as folder, ExitStack() as stack, redirect_stdout(io.StringIO()):
            def mock(name, **kwargs):
                return stack.enter_context(patch.object(runner, name, **kwargs))

            database = mock('database')
            database.list_collection_names.return_value = ['users']
            database.command.return_value = {'size': 0, 'totalIndexSize': 0}
            mock('MANIFEST', new=Path(folder) / 'manifest.json')
            mock('output_dir', return_value=Path(folder))
            mock('_save_results')
            mock('inspect_replica_set', side_effect=lambda *_: events.append('topology') or replica_evidence())
            mock('append_to_scale', side_effect=lambda _, scale: events.append(f'seed {scale}'))
            mock('validate_scale', return_value={})
            mocked_ids = ({'_id': 'hot'}, {'_id': 'class'}, {'_id': 'post'}, {'_id': 'mine'})
            sample = mock('sample_ids', return_value=mocked_ids)
            mock('dataset_signature', return_value={})
            mock('measure', side_effect=lambda phase, *_: events.append(phase) or {})
            mock('ensure_indexes', side_effect=lambda: events.append('index'))
            mock('benchmark_actor')
            mock('verify_transactions', side_effect=lambda *_: events.append('verify') or cases)
            read = mock('measure_concurrency', side_effect=lambda *_: events.append('read') or [])
            mock('measure_writes', side_effect=lambda *_: events.append('write') or [])
            restore = stack.enter_context(patch.object(
                runner.subprocess, 'run', side_effect=lambda *_, **__: events.append('restore')))

            self.assertEqual(runner.run(args), 0)
            self.assertEqual(events, ['topology',
                'seed 5000', 'before', 'index', 'after', 'verify', 'read', 'write',
                'seed 50000', 'before', 'index', 'after', 'read', 'write',
                'seed 100000', 'before', 'index', 'after', 'read', 'write', 'restore', 'index'])
            database.drop_collection.assert_called_once_with('users')
            sample.assert_called_once()
            self.assertTrue(all(call.args[0] is mocked_ids for call in read.call_args_list))
            restore.assert_called_once()
            self.assertFalse((Path(folder) / 'manifest.json').exists())

    def test_load_flags_require_three_repeats_and_one_scale_for_existing_data(self):
        argv = ['--mode', 'concurrency', '--location', 'Hanoi']
        with redirect_stderr(io.StringIO()):
            for options in ([], ['--scales', '5000', '50000'],
                            ['--scales', '5000', '--load-repeats', '2'],
                            ['--scales', '5000', '--timeout-seconds', 'nan']):
                with self.subTest(options=options), self.assertRaises(SystemExit):
                    runner.parse_args(argv + options)


class LoadRendererTest(unittest.TestCase):
    def test_report_separates_q4_and_compares_workers_and_scales(self):
        def groups(name, speed, tail_factor=1):
            values = {'attempted': 3, 'successes': 3, 'errorRate': 0, 'errors': {},
                      'p50Ms': 1, 'timeouts': 0}
            if not speed:
                values.update(successes=0, errorRate=1, errors={'NetworkTimeout': 3},
                              p50Ms=None, timeouts=3)
            return [{'workers': workers, 'workload': name, 'runs': [],
                     'metrics': {name: {**values, 'successPerSecond': speed * ratio,
                                        'p95Ms': workers * tail_factor if tail_factor else None}}}
                    for workers, ratio in [(1, 1), (10, 2), (20, 2)]]

        writes = (groups('create_comment_separate', 5)
                  + groups('create_comment_shared', 4, tail_factor=2)
                  + groups('create_post', 0, tail_factor=0))
        report = {
            'environment': {'host': 'test', 'location': 'Hanoi', 'database': 'school_forum',
                            'cluster': 'fixture', 'mode': 'suite', 'observedAt': '2026-11-29',
                            'maxPoolSize': 10, 'timeoutSeconds': 10, 'serverSelectionTimeoutSeconds': 5,
                            'loadRepeats': 3, 'operations': 60},
            'verification': {'replicaSet': replica_evidence('insufficient'), 'transactions': []},
            'scales': [{'scale': scale, 'concurrency': groups(scenarios.READ_MIX, speed)
                        + groups(scenarios.REPORT, speed), 'writes': writes}
                       for scale, speed in [(5000, 10), (50000, 5)]],
        }
        with TemporaryDirectory() as folder:
            path = Path(folder) / 'results.json'
            path.write_text(json.dumps(report), encoding='utf-8')
            render(path)
            csv = (path.parent / 'benchmark_load.csv').read_text(encoding='utf-8')
            md = (path.parent / 'benchmark_load.md').read_text(encoding='utf-8')
            summary = (path.parent / 'benchmark_summary.md').read_text(encoding='utf-8')
            table = (path.parent / 'benchmark_table.csv').read_text(encoding='utf-8')
            self.assertIn('| 5,000 | 20 | create_comment_shared | 8.00 | 1.00 | 40.00 |', summary)
            self.assertIn('5000,create_comment_separate,after,', table)
            self.assertNotIn('create_post', table)
            self.assertIn('throughput_vs_base_scale', csv)
            self.assertIn('Chưa đủ bằng chứng', md)
            self.assertIn('## Q4 Báo cáo giáo viên', md)
            self.assertIn('0.50× tại 5,000', md)
            self.assertIn('20.00 → 20.00 thành công/s', md)
            self.assertIn('(benchmark_throughput.svg)', md)
            self.assertIn('(benchmark_p95.svg)', md)
            throughput = ElementTree.parse(path.parent / 'benchmark_throughput.svg').getroot()
            p95 = ElementTree.parse(path.parent / 'benchmark_p95.svg').getroot()
            throughput_text = ''.join(throughput.itertext())
            p95_text = ''.join(p95.itertext())
            self.assertIn('Số luồng', throughput_text)
            self.assertIn('maxPoolSize=10', throughput_text)
            self.assertIn('5,000 doc · 1 · Thông lượng (ops/s) · 10', throughput_text)
            self.assertIn('5,000 doc · 10 · Thông lượng (ops/s) · 20', throughput_text)
            self.assertIn('50,000 doc · 20 · Thông lượng (ops/s) · 10', throughput_text)
            self.assertIn('5,000 doc · 20 · Thông lượng (ops/s) · 0', throughput_text)
            self.assertIn('Phản hồi bài riêng và bài chung · 5,000 doc', p95_text)
            self.assertIn('Bài riêng · 20 · Độ trễ p95 (ms) · 20', p95_text)
            self.assertIn('Bài chung · 20 · Độ trễ p95 (ms) · 40', p95_text)
            self.assertIn('Chưa có mẫu', p95_text)
            self.assertNotIn('Độ trễ p95 (ms) · 0', p95_text)


if __name__ == '__main__':
    unittest.main()
