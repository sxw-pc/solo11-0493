import concurrent.futures
from contextlib import redirect_stdout
from io import StringIO
import tempfile
import threading
import unittest
from pathlib import Path

from depot.__main__ import main
from depot.service import command, query
from depot.store import Rule, Store


class DepotTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.path = Path(temp.name) / 'depot.db'
        self.db = self.enterContext(Store(self.path))
        self.counter = 0
        for station in ('A', 'B'):
            self.do('station', id=station)
        self.do('source', id='S', model='M', owner='community')

    def do(self, action, **args):
        self.counter += 1
        return command(self.db, action, str(self.counter), args)

    def show(self, action, known=None, **args):
        return query(self.db, action, args, known)

    def part(self, key, component='motor', pair=None):
        self.do('receive', id=key, source='S', batch='B1', component=component,
                station='A', location='rack', pair=pair)
        self.check(key)

    def check(self, key, suffix='QC'):
        return self.do('inspect', id=f'{key}-{suffix}', item=key, outcome='pass', observation='bench pass')

    def work(self, key, **lines):
        self.do('order', id=key, station='A', lines={name: dict(model='M', component=part, mode='loan')
                                                   for name, part in lines.items()})

    def test_concurrent_reserve_and_issue_replay(self):
        self.part('X')
        for order in ('one', 'two'):
            self.work(order, line='motor')
        barrier = threading.Barrier(2)

        def attempt(order):
            with Store(self.path) as db:
                barrier.wait(timeout=5)
                try:
                    command(db, 'reserve', order, dict(order=order, assignments={'line': 'X'}))
                    return order
                except Rule:
                    return None

        with concurrent.futures.ThreadPoolExecutor(2) as pool:
            winners = [x for x in pool.map(attempt, ('one', 'two')) if x is not None]
        self.assertEqual(len(winners), 1)
        order = winners[0]
        self.assertEqual(self.show('available', station='A'), [])
        self.do('confirm', order=order)
        args = dict(order=order, station='A', lines=['line'])
        def handoff(_):
            with Store(self.path) as db:
                barrier.wait(timeout=5)
                return command(db, 'issue', 'handoff', args)

        with concurrent.futures.ThreadPoolExecutor(2) as pool:
            first, second = pool.map(handoff, range(2))
        self.assertEqual(first, second)
        self.assertEqual(first['issued']['line']['item'], 'X')
        with self.assertRaises(Rule):
            command(self.db, 'issue', 'handoff', args | {'station': 'B'})
        self.assertEqual(len(self.show('work_status', order=order)['deliveries']), 1)

    def test_partial_transfer_history_and_withdrawal(self):
        for item in ('X', 'Y', 'Z'):
            self.part(item)
        self.do('transfer', id='T', origin='A', destination='B', items=['X', 'Y', 'Z'])
        args = dict(transfer='T', station='B', location='inbound', items=['X'])
        with self.assertRaises(Rule):
            self.do('sign', **args)
        self.do('load', transfer='T', station='A', items=['X', 'Y'])
        self.do('dispatch', transfer='T', station='A', items=['X', 'Y'])
        self.do('withdraw_acceptance', id='withdraw-X', transfer='T', station='A', item='X', observation='label mismatch')
        self.do('sign', **args)
        past = self.db.view().seq
        self.do('difference', id='D', transfer='T', station='B', item='Y', observation='not on dock')
        self.assertEqual(self.show('shift', station='B')['differences'][0]['id'], 'D')
        status = self.show('transfer_status', transfer='T')
        self.assertEqual(status['next_actions'], {'X': 'review_quality', 'Y': 'reconcile', 'Z': 'load_or_cancel'})
        self.do('resolve_difference', id='D', station='B', outcome='received', location='dock', observation='second crate')
        self.assertEqual([p['id'] for p in self.show('available', station='B')], ['Y'])
        self.assertEqual([(p['id'], p['available']) for p in self.show('inventory', past, station='B')['physical']],
                         [('X', False)])
        trace = self.show('trace', kind='difference', id='D')
        self.assertTrue(any(row['kind'] == 'transfer' for row in trace['records']))

    def test_recall_split_and_exact_review(self):
        self.part('root', 'assembly')
        self.do('split', item='root', inspection='root-QC', children=[{'id': key, 'component': 'motor'}
                                                                     for key in ('X', 'Y', 'Z')])
        for key in ('X', 'Y', 'Z'):
            self.check(key)
        self.work('W', x='motor', y='motor')
        self.do('reserve', order='W', assignments={'x': 'X', 'y': 'Y'})
        with self.assertRaises(Rule):
            self.do('issue', order='W', station='A', lines=['x'])
        self.do('confirm', order='W')
        delivery = self.do('issue', order='W', station='A', lines=['x'])['issued']['x']
        self.do('incident', id='Q', batch='B1', evidence='confirmed root provenance', targets=['root'])
        self.assertEqual(self.do('issue', order='W', station='A', lines=['y'])['refused'], {'y': 'unavailable'})
        self.assertEqual(self.show('shift', station='A')['recalls'][0]['delivery'], delivery['id'])
        self.do('review', id='RY', incident='Q', item='Y', observation='sound normal', outcome='clear')
        self.assertEqual(self.show('available', station='A'), [])
        with self.assertRaises(Rule):
            self.do('close', order='W')
        self.do('return_items', order='W', station='B', location='bench', received={'x': {'disposition': 'repair'}})
        recall = self.show('shift', station='B')['recalls'][0]
        with self.assertRaises(Rule):
            self.do('resolve_recall', id=recall['id'], station='B', resolution='tested', review='RY')
        self.do('review', id='RX', incident='Q', item='X', observation='bench confirms clear', outcome='clear')
        self.do('resolve_recall', id=recall['id'], station='B', resolution='tested', review='RX')
        self.assertFalse(self.show('shift', station='B')['recalls'])
        self.assertIn('y', self.do('issue', order='W', station='A', lines=['y'])['issued'])

    def test_repair_effective_and_known_dates(self):
        for key in ('host', 'old', 'new'):
            self.part(key)
        self.do('begin_repair', id='repair', item='host', station='A', responsible='A', observation='failure')
        self.do('install', id='I1', repair='repair', slot='drive', component='old', effective='2025-01-01', supply='recovered')
        self.do('warranty', id='W1', item='old', station='A', start='2025-01-01', end='2026-01-01', installation='I1')
        self.do('install', id='I2', repair='repair', slot='drive', component='new', effective='2025-06-01', supply='stock')
        old_knowledge = self.db.view().seq
        self.do('correct_installation', id='I2', effective='2025-07-01', responsible='B', reason='signed job sheet')
        original = self.show('responsibility', old_knowledge, item='host', effective='2025-06-20')
        revised = self.show('responsibility', item='host', effective='2025-06-20')
        self.assertEqual(original['installations']['drive']['component'], 'new')
        self.assertEqual(original['warranties'], [])
        self.assertEqual(revised['warranties'][0]['id'], 'W1')
        self.assertEqual(self.show('responsibility', item='host', effective='2025-07-02')['installations']['drive']['responsible'], 'B')
        self.check('host', 'release')
        self.do('finish_repair', repair='repair', inspection='host-release')
        self.assertEqual([item['id'] for item in self.show('available', station='A')], ['host'])

    def test_missing_then_approved_substitute_and_bad_input(self):
        for key in ('X', 'Y', 'Z'):
            self.part(key)
        self.work('W', x='motor', y='motor')
        self.do('reserve', order='W', assignments={'x': 'X', 'y': 'Y'})
        self.do('confirm', order='W')
        seq = self.db.view().seq
        with self.assertRaises(Rule):
            self.do('issue', order='W', station='A', lines=['x', 'invalid'])
        self.assertEqual(self.db.view().seq, seq)
        self.assertEqual(self.show('work_status', order='W')['deliveries'], [])
        self.do('issue', order='W', station='A', lines=['x', 'y'])
        self.do('return_items', order='W', station='B', location='bench',
                received={'x': {'disposition': 'stored'}}, missing=['y'])
        self.assertEqual(self.show('shift', station='A')['missing'][0]['item'], 'Y')
        with self.assertRaises(Rule):
            self.do('close', order='W')
        self.do('approve_substitute', id='sub', order='W', line='y', item='Z', reason='approved compatible unit')
        self.do('return_items', order='W', station='A', location='bench', received={'y': {'disposition': 'repair', 'approval': 'sub'}})
        self.assertEqual(self.do('close', order='W')['state'], 'closed')
        self.assertEqual(self.show('work_status', order='W')['deliveries'][1]['returned_item'], 'Z')

    def test_partial_arrival_pairing_and_consumption(self):
        self.part('X', pair='P1')
        lines = {
            'x': dict(model='M', component='motor', pair='P1', mode='consume'),
            'y': dict(model='M', component='motor', pair='P2', mode='loan'),
            'z': dict(model='M', component='motor', mode='loan'),
        }
        self.do('order', id='W', station='A', lines=lines)
        with self.assertRaises(Rule):
            self.do('reserve', order='W', assignments={'y': 'X'})
        self.do('reserve', order='W', assignments={'x': 'X'})
        self.do('confirm', order='W')
        initial = self.do('issue', order='W', station='A', lines=['x', 'y'])
        self.assertEqual(initial['issued']['x']['state'], 'consumed')
        self.assertEqual(initial['refused'], {'y': 'pending'})
        self.part('Y', pair='P2')
        self.part('Z')
        self.do('reserve', order='W', assignments={'y': 'Y', 'z': 'Z'})
        self.do('cancel', order='W', lines=['z'])
        status = self.show('work_status', order='W')
        self.assertEqual(status['promises'], {'y': 'Y'})
        self.assertEqual([p['id'] for p in status['available']], ['Z'])
        result = self.do('issue', order='W', station='A', lines=['x', 'y'])
        self.assertEqual(result['issued']['y']['state'], 'loaned')
        self.assertEqual(result['refused'], {'x': 'consumed'})
        with self.assertRaises(Rule):
            self.do('return_items', order='W', station='A', location='rack',
                    received={'x': {'disposition': 'stored'}})

    def test_cli_demo_is_replayable(self):
        argv = ['--db', str(self.path), 'demo']
        runs = []
        for _ in range(2):
            with redirect_stdout(StringIO()) as output:
                self.assertEqual(main(argv), 0)
            runs.append(output.getvalue())
        self.assertEqual(*runs)
