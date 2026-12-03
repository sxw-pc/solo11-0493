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

    def station(self, key):
        self.do('station', id=key)

    def relay_part(self, key, station):
        self.do('receive', id=key, source='S', batch='B1', component='motor',
                station=station, location='rack')
        self.check(key)

    def transfer_leg(self, key, origin, destination, item, relay):
        self.do('transfer', id=key, origin=origin, destination=destination,
                items=[item], relay=relay)

    def test_relay_holds_item_between_legs_and_after_cancelled_leg(self):
        self.station('C')
        self.relay_part('X', 'A')
        self.do('relay_waybill', id='R', item='X', origin='A', destination='B',
                routes={'via': ['A', 'C', 'B']}, reinspect=['C'])
        self.transfer_leg('L1', 'A', 'C', 'X', 'R')
        self.do('load', transfer='L1', station='A', items=['X'])
        self.do('dispatch', transfer='L1', station='A', items=['X'])
        self.do('sign', transfer='L1', station='C', location='mid', items=['X'])

        status = self.show('relay_status', relay='R')
        self.assertEqual((status['position'], status['next_station'], status['promised'],
                          status['next_action']), ('C', 'B', True, 'order_next_leg'))

        self.do('order', id='WC', station='C', lines={'motor': dict(model='M', component='motor', mode='loan')})
        with self.assertRaises(Rule):
            self.do('reserve', order='WC', assignments={'motor': 'X'})
        with self.assertRaises(Rule):
            self.do('transfer', id='plain', origin='C', destination='B', items=['X'])
        with self.assertRaises(Rule):
            self.do('sign', transfer='L1', station='C', location='again', items=['X'])

        self.transfer_leg('L2', 'C', 'B', 'X', 'R')
        with self.assertRaises(Rule):
            self.transfer_leg('L2b', 'C', 'B', 'X', 'R')
        self.do('cancel_transfer', transfer='L2', station='C', items=['X'])
        self.assertEqual(self.show('transfer_status', transfer='L2')['lines']['X']['state'], 'cancelled')
        with self.assertRaises(Rule):
            self.do('reserve', order='WC', assignments={'motor': 'X'})
        with self.assertRaises(Rule):
            self.do('load', transfer='L2', station='C', items=['X'])
        with self.assertRaises(Rule):
            self.do('sign', transfer='L2', station='B', location='lost', items=['X'])

        self.transfer_leg('L3', 'C', 'B', 'X', 'R')
        self.do('load', transfer='L3', station='C', items=['X'])
        self.do('dispatch', transfer='L3', station='C', items=['X'])
        self.do('sign', transfer='L3', station='B', location='inbound', items=['X'])
        status = self.show('relay_status', relay='R')
        self.assertEqual((status['state'], status['next_action'], status['promised']),
                         ('delivered', 'complete', False))
        self.assertEqual([row['leg'] for row in status['receipts']], ['L1', 'L3'])
        self.assertEqual([row['leg'] for row in status['dispatches']], ['L1', 'L3'])
        self.assertEqual([row['leg'] for row in status['cancelled']], ['L2'])
        self.assertEqual([part['id'] for part in self.show('available', station='B')], ['X'])

        self.do('order', id='WB', station='B', lines={'motor': dict(model='M', component='motor', mode='consume')})
        self.do('reserve', order='WB', assignments={'motor': 'X'})
        self.do('confirm', order='WB')
        self.assertEqual(self.do('issue', order='WB', station='B', lines=['motor'])['issued']['motor']['state'],
                         'consumed')

    def test_relay_withdrawal_requires_authorized_reinspection(self):
        self.station('C')
        self.relay_part('X', 'A')
        self.do('relay_waybill', id='R', item='X', origin='A', destination='B',
                routes={'via': ['A', 'C', 'B']}, reinspect=['C'])
        self.transfer_leg('L1', 'A', 'C', 'X', 'R')
        self.do('load', transfer='L1', station='A', items=['X'])
        self.do('withdraw_acceptance', id='W1', transfer='L1', station='A', item='X',
                observation='papers checked twice')
        self.do('dispatch', transfer='L1', station='A', items=['X'])
        self.do('sign', transfer='L1', station='C', location='mid', items=['X'])
        status = self.show('relay_status', relay='R')
        self.assertEqual((status['position'], status['promised'], status['next_action']),
                         ('C', True, 'relay_reinspect'))
        self.assertEqual(status['stopped']['inspection'], 'W1')

        self.transfer_leg('L2', 'C', 'B', 'X', 'R')
        with self.assertRaises(Rule):
            self.do('load', transfer='L2', station='C', items=['X'])
        self.do('inspect', id='plain-pass', item='X', outcome='pass', observation='ordinary bench pass')
        with self.assertRaises(Rule):
            self.do('load', transfer='L2', station='C', items=['X'])
        with self.assertRaises(Rule):
            self.do('relay_reinspect', id='rx-unauthorized', relay='R', station='A',
                    item='X', observation='not authorized')
        self.do('relay_reinspect', id='rx', relay='R', station='C', item='X',
                observation='authorized bench pass')
        self.do('load', transfer='L2', station='C', items=['X'])
        self.do('dispatch', transfer='L2', station='C', items=['X'])
        self.do('sign', transfer='L2', station='B', location='inbound', items=['X'])
        self.assertEqual(self.show('relay_status', relay='R')['state'], 'delivered')

        first = self.show('transfer_status', transfer='L1')['lines']['X']
        self.assertEqual((first['acceptance'], first['allocatable_on_receipt']), ('W1', False))
        trace = self.show('trace', kind='inspection', id='W1')
        self.assertEqual(trace['records'][0]['record']['outcome'], 'withdrawn')
        reinspection = self.show('trace', kind='inspection', id='rx')
        self.assertEqual(reinspection['records'][0]['record']['stop'], 'W1')

    def test_relay_route_recommendation_and_equal_conditions(self):
        for key in ('E', 'W', 'N', 'S'):
            self.station(key)
        self.relay_part('P', 'E')
        self.relay_part('Q', 'E')
        routes = {'west': dict(stations=['E', 'W', 'S'], vehicle='current'),
                  'north': dict(stations=['E', 'N', 'S'], vehicle='next')}
        self.do('relay_waybill', id='RP', item='P', origin='E', destination='S',
                routes=routes, reinspect=['N'], route='west')
        self.do('relay_waybill', id='RQ', item='Q', origin='E', destination='S',
                routes=routes, reinspect=['N'])
        suggested = self.show('relay_status', relay='RQ')
        self.assertEqual((suggested['route'], suggested['recommendation']['reason'],
                          suggested['recommendation']['direct']), ('north', 'reinspection_coverage', False))
        self.assertEqual(suggested['recommendation']['reinspection_coverage'], True)
        self.assertEqual(suggested['next_station'], 'N')
        west_choice = self.show('relay_status', relay='RP')
        self.assertEqual(west_choice['route'], 'west')
        west = [row for row in west_choice['recommendation']['considered'] if row['id'] == 'west'][0]
        self.assertEqual((west['direct'], west['reinspection_coverage']), (True, False))
        self.assertEqual(west_choice['next_station'], 'W')

        def handoff(relay, item, mid):
            self.transfer_leg(relay + '-1', 'E', mid, item, relay)
            self.do('load', transfer=relay + '-1', station='E', items=[item])
            self.do('withdraw_acceptance', id=relay + '-wd', transfer=relay + '-1', station='E',
                    item=item, observation='acceptance recalled')
            self.do('dispatch', transfer=relay + '-1', station='E', items=[item])
            self.do('sign', transfer=relay + '-1', station=mid, location=mid, items=[item])
            status = self.show('relay_status', relay=relay)
            self.assertEqual(status['position'], mid)
            self.assertEqual(status['promised'], True)

        handoff('RP', 'P', 'W')
        self.assertEqual(self.show('relay_status', relay='RP')['next_action'], 'relay_reinspect')
        self.transfer_leg('RP-2', 'W', 'S', 'P', 'RP')
        with self.assertRaises(Rule):
            self.do('load', transfer='RP-2', station='W', items=['P'])
        self.do('inspect', id='P-pass', item='P', outcome='pass', observation='ordinary pass')
        with self.assertRaises(Rule):
            self.do('load', transfer='RP-2', station='W', items=['P'])
        with self.assertRaises(Rule):
            self.do('relay_reinspect', id='P-rx', relay='RP', station='W',
                    item='P', observation='unauthorized')
        self.do('order', id='WS', station='S', lines={'motor': dict(model='M', component='motor', mode='loan')})
        with self.assertRaises(Rule):
            self.do('reserve', order='WS', assignments={'motor': 'P'})

        handoff('RQ', 'Q', 'N')
        self.assertEqual(self.show('relay_status', relay='RQ')['next_action'], 'relay_reinspect')
        self.transfer_leg('RQ-2', 'N', 'S', 'Q', 'RQ')
        with self.assertRaises(Rule):
            self.do('load', transfer='RQ-2', station='N', items=['Q'])
        self.do('relay_reinspect', id='Q-rx', relay='RQ', station='N', item='Q',
                observation='authorized pass')
        self.do('load', transfer='RQ-2', station='N', items=['Q'])
        self.do('dispatch', transfer='RQ-2', station='N', items=['Q'])
        self.do('sign', transfer='RQ-2', station='S', location='inbound', items=['Q'])
        self.assertEqual(self.show('relay_status', relay='RQ')['state'], 'delivered')
        self.do('order', id='WQ', station='S', lines={'motor': dict(model='M', component='motor', mode='consume')})
        self.do('reserve', order='WQ', assignments={'motor': 'Q'})
        self.do('confirm', order='WQ')
        self.assertEqual(self.do('issue', order='WQ', station='S', lines=['motor'])['issued']['motor']['state'],
                         'consumed')

    def test_relay_recommends_direct_when_both_routes_uncovered(self):
        for key in ('E', 'W', 'N', 'S'):
            self.station(key)
        self.relay_part('P', 'E')
        self.do('relay_waybill', id='R', item='P', origin='E', destination='S',
                routes={'west': dict(stations=['E', 'W', 'S'], vehicle='current'),
                        'north': dict(stations=['E', 'N', 'S'], vehicle='next')})
        status = self.show('relay_status', relay='R')
        self.assertEqual((status['route'], status['recommendation']['reason']),
                         ('west', 'current_direct'))
        self.assertFalse(status['recommendation']['reinspection_coverage'])

    def test_relay_rejects_base_conditions(self):
        self.station('C')
        self.relay_part('X', 'A')
        self.relay_part('Y', 'A')
        with self.assertRaises(Rule):
            self.do('relay_waybill', id='R', item='X', origin='A', destination='B',
                    routes={'bad': ['A', 'C']}, reinspect=['C'])
        with self.assertRaises(Rule):
            self.do('relay_waybill', id='R2', item='X', origin='A', destination='B',
                    routes={'via': ['A', 'C', 'B']}, reinspect=['missing'])
        self.do('transfer', id='plain', origin='A', destination='B', items=['Y'])
        with self.assertRaises(Rule):
            self.do('relay_waybill', id='R4', item='Y', origin='A', destination='B',
                    routes={'via': ['A', 'C', 'B']})

    def test_relay_ignores_plain_legs_and_replays_receipt(self):
        self.station('C')
        self.relay_part('X', 'A')
        self.relay_part('Y', 'A')
        self.do('relay_waybill', id='R', item='X', origin='A', destination='B',
                routes={'via': ['A', 'C', 'B']}, reinspect=['C'])
        self.transfer_leg('L1', 'A', 'C', 'X', 'R')
        self.do('load', transfer='L1', station='A', items=['X'])
        self.do('dispatch', transfer='L1', station='A', items=['X'])
        receipt = dict(transfer='L1', station='C', location='mid', items=['X'])
        first = command(self.db, 'sign', 'relay-receipt', receipt)
        self.assertEqual(command(self.db, 'sign', 'relay-receipt', receipt), first)
        self.assertEqual(self.show('relay_status', relay='R')['position'], 'C')
        with self.assertRaises(Rule):
            command(self.db, 'sign', 'relay-receipt-2', receipt)

        # A plain transfer that happens to run from the intermediate station
        # to the final one cannot discharge the waybill's next leg.
        self.do('transfer', id='feed', origin='A', destination='C', items=['Y'])
        self.do('load', transfer='feed', station='A', items=['Y'])
        self.do('dispatch', transfer='feed', station='A', items=['Y'])
        self.do('sign', transfer='feed', station='C', location='held', items=['Y'])
        self.do('transfer', id='plain', origin='C', destination='B', items=['Y'])
        self.do('load', transfer='plain', station='C', items=['Y'])
        self.do('dispatch', transfer='plain', station='C', items=['Y'])
        self.do('sign', transfer='plain', station='B', location='inbound', items=['Y'])
        status = self.show('relay_status', relay='R')
        self.assertEqual((status['position'], status['next_station'], status['promised']),
                         ('C', 'B', True))
        self.assertEqual(self.show('transfer_status', transfer='plain')['lines']['Y']['state'], 'received')
        self.assertEqual(self.show('available', station='C'), [])
        self.do('order', id='WC', station='C', lines={'motor': dict(model='M', component='motor', mode='loan')})
        with self.assertRaises(Rule):
            self.do('reserve', order='WC', assignments={'motor': 'X'})
        inventory = self.show('inventory', station='C')['physical']
        self.assertEqual([(row['id'], row['promise'], row['available']) for row in inventory
                          if row['id'] == 'X'], [('X', 'R', False)])
        trace = self.show('trace', kind='relay', id='R')
        self.assertTrue({'relay', 'item', 'transfer', 'inspection'} <= {row['kind'] for row in trace['records']})
        self.assertTrue(any(row['kind'] == 'transfer' for row in trace['records']))

    def test_relay_trace_keeps_old_receipt_evidence(self):
        self.station('C')
        self.relay_part('X', 'A')
        self.do('relay_waybill', id='R', item='X', origin='A', destination='B',
                routes={'via': ['A', 'C', 'B']}, reinspect=['C'])
        self.transfer_leg('L1', 'A', 'C', 'X', 'R')
        self.do('load', transfer='L1', station='A', items=['X'])
        self.do('withdraw_acceptance', id='W1', transfer='L1', station='A', item='X', observation='recalled')
        self.do('dispatch', transfer='L1', station='A', items=['X'])
        self.do('sign', transfer='L1', station='C', location='mid', items=['X'])
        trail = self.show('trace', kind='relay', id='R')
        inspection = [row['record'] for row in trail['records']
                      if row['kind'] == 'inspection' and row['record']['id'] == 'W1'][0]
        self.assertEqual(inspection['outcome'], 'withdrawn')
        self.assertEqual(inspection['transfer'], 'L1')
        last_receipt = self.show('transfer_status', transfer='L1')['lines']['X']
        self.assertEqual((last_receipt['acceptance'], last_receipt['allocatable_on_receipt']), ('W1', False))
        self.do('relay_reinspect', id='rx', relay='R', station='C', item='X', observation='authorized pass')
        superseded = [row['record'] for row in self.show('trace', kind='inspection', id='rx')['records']
                      if row['kind'] == 'inspection'][0]
        self.assertEqual(superseded['supersedes'], 'W1')
        # The old receipt still records the withdrawal that was visible then.
        self.assertFalse(self.show('transfer_status', transfer='L1')['lines']['X']['allocatable_on_receipt'])

