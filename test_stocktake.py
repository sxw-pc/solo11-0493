import tempfile
import unittest
from pathlib import Path

from depot.service import command, query
from depot.store import Rule, Store


class StocktakeTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.db = self.enterContext(Store(Path(temp.name) / 'depot.db'))
        self.counter = 0
        self.do('station', id='A')
        self.do('source', id='S', model='M', owner='community')

    def do(self, action, **args):
        self.counter += 1
        return command(self.db, action, str(self.counter), args)

    def show(self, action, known=None, **args):
        return query(self.db, action, args, known)

    def part(self, key, component='motor'):
        self.do('receive', id=key, source='S', batch='B1', component=component,
                station='A', location='rack')
        self.do('inspect', id=f'{key}-QC', item=key, outcome='pass', observation='bench pass')

    def order_for(self, key, item, component='motor'):
        self.do('order', id=key, station='A',
                lines={'line': dict(model='M', component=component, mode='loan')})
        self.do('reserve', order=key, assignments={'line': item})
        self.do('confirm', order=key)

    def repair(self, key, item, installs):
        self.do('begin_repair', id=key, item=item, station='A', responsible='A', observation='job')
        for install_id, slot, component, effective in installs:
            self.do('install', id=install_id, repair=key, slot=slot, component=component,
                    effective=effective, supply='stock')
        self.do('inspect', id=f'{key}-release', item=item, outcome='pass', observation='release')
        self.do('finish_repair', repair=key, inspection=f'{key}-release')

    def test_ambiguous_pairs_still_confirm_every_number(self):
        for key in 'ABC':
            self.part(key)
        known = self.db.view().seq
        args = dict(id='ST1', station='A', known=known, hosts=[], parts=['A', 'B', 'C'],
                    observations=[{'id': 'o1', 'candidates': ['A', 'B']},
                                  {'id': 'o2', 'candidates': ['A', 'B']},
                                  {'id': 'o3', 'candidates': ['B', 'C']}])
        batch = command(self.db, 'stocktake', 'req-st1', args)
        self.assertEqual(batch['conclusions'], {'A': 'sighted', 'B': 'sighted', 'C': 'sighted'})
        self.assertEqual([(s['observations'], s['status']) for s in batch['scopes']],
                         [(['o1', 'o2', 'o3'], 'settled')])
        self.assertEqual(command(self.db, 'stocktake', 'req-st1', args), batch)
        self.order_for('W1', 'B')
        self.assertIn('line', self.do('issue', order='W1', station='A', lines=['line'])['issued'])

    def test_component_observation_ties_parent_host(self):
        self.part('H1', 'assembly')
        self.part('H2', 'assembly')
        self.part('D')
        self.repair('R1', 'H2', [('I1', 'drive', 'D', '2026-01-01')])
        known = self.db.view().seq
        batch = self.do('stocktake', id='ST2', station='A', known=known, hosts=['H1', 'H2'],
                        parts=[], observations=[{'id': 'o1', 'candidates': ['H1', 'H2']},
                                                {'id': 'o2', 'candidates': ['D'], 'parent': 'o1'}])
        self.assertEqual(batch['expected'], ['D', 'H1', 'H2'])
        self.assertEqual(batch['conclusions'], {'D': 'sighted', 'H1': 'missed', 'H2': 'sighted'})
        self.order_for('W1', 'H1', 'assembly')
        result = self.do('issue', order='W1', station='A', lines=['line'])
        self.assertEqual(result['refused'], {'line': 'stocktake_hold'})
        self.order_for('W2', 'H2', 'assembly')
        self.assertIn('line', self.do('issue', order='W2', station='A', lines=['line'])['issued'])

    def test_hold_follows_number_across_component_swap(self):
        self.part('H', 'assembly')
        for key in ('C', 'E', 'K'):
            self.part(key)
        known = self.db.view().seq
        batch = self.do('stocktake', id='ST3', station='A', known=known, hosts=['H'],
                        parts=['C', 'E', 'K'],
                        observations=[{'id': 'o1', 'candidates': ['H']},
                                      {'id': 'o2', 'candidates': ['C', 'E']},
                                      {'id': 'o3', 'candidates': ['K']}])
        self.assertEqual(batch['conclusions'],
                         {'H': 'sighted', 'C': 'ambiguous', 'E': 'ambiguous', 'K': 'sighted'})
        self.repair('R1', 'H', [('I1', 'drive', 'C', '2026-02-01')])
        self.order_for('W1', 'H', 'assembly')
        result = self.do('issue', order='W1', station='A', lines=['line'])
        self.assertEqual(result['refused'], {'line': 'stocktake_hold'})
        self.assertEqual(self.show('work_status', order='W1')['promises'], {'line': 'H'})
        self.do('cancel', order='W1', lines=['line'])
        self.repair('R2', 'H', [('I2', 'drive', 'K', '2026-03-01')])
        self.order_for('W2', 'H', 'assembly')
        self.assertIn('line', self.do('issue', order='W2', station='A', lines=['line'])['issued'])
        status = self.show('stocktake_status', id='ST3')
        self.assertEqual(status['conclusions']['H'], 'sighted')
        self.assertEqual(status['conclusions']['C'], 'ambiguous')
        self.assertEqual(status['held'], ['C', 'E'])
        self.repair('R3', 'C', [])
        self.order_for('W3', 'C')
        result = self.do('issue', order='W3', station='A', lines=['line'])
        self.assertEqual(result['refused'], {'line': 'stocktake_hold'})

    def test_independent_scopes_settle_separately(self):
        for key in ('A', 'B', 'Z'):
            self.part(key)
        self.order_for('WA', 'A')
        self.order_for('WB', 'B')
        known = self.db.view().seq
        batch = self.do('stocktake', id='ST4', station='A', known=known, hosts=[], parts=['A', 'B'],
                        observations=[{'id': 'o1', 'candidates': ['A']},
                                      {'id': 'o2', 'candidates': ['B']},
                                      {'id': 'o3', 'candidates': ['B']}])
        scopes = {tuple(scope['observations']): scope['status'] for scope in batch['scopes']}
        self.assertEqual(scopes, {('o1',): 'settled', ('o2', 'o3'): 'conflict'})
        self.assertEqual(batch['conclusions'], {'A': 'sighted', 'B': 'conflict'})
        self.assertIn('line', self.do('issue', order='WA', station='A', lines=['line'])['issued'])
        result = self.do('issue', order='WB', station='A', lines=['line'])
        self.assertEqual(result['refused'], {'line': 'stocktake_hold'})
        self.assertEqual(self.show('work_status', order='WB')['promises'], {'line': 'B'})
        status = self.show('stocktake_status', id='ST4')
        self.assertEqual(status['held'], ['B'])
        self.order_for('WZ', 'Z')
        self.assertIn('line', self.do('issue', order='WZ', station='A', lines=['line'])['issued'])

    def test_shared_candidate_merges_shelf_evidence(self):
        for key in ('A', 'B'):
            self.part(key)
        self.order_for('WA', 'A')
        self.order_for('WB', 'B')
        known = self.db.view().seq
        batch = self.do('stocktake', id='ST5', station='A', known=known, hosts=[], parts=['A', 'B'],
                        observations=[{'id': 'o1', 'candidates': ['A']},
                                      {'id': 'o2', 'candidates': ['B']},
                                      {'id': 'o3', 'candidates': ['A', 'B']}])
        self.assertEqual([(s['observations'], s['status']) for s in batch['scopes']],
                         [(['o1', 'o2', 'o3'], 'conflict')])
        self.assertEqual(batch['conclusions'], {'A': 'conflict', 'B': 'conflict'})
        for order in ('WA', 'WB'):
            result = self.do('issue', order=order, station='A', lines=['line'])
            self.assertEqual(result['refused'], {'line': 'stocktake_hold'})

    def test_later_batch_supersedes_earlier_conclusion(self):
        self.part('B')
        self.order_for('WB', 'B')
        known = self.db.view().seq
        rows = [{'id': 'o1', 'candidates': ['B']}, {'id': 'o2', 'candidates': ['B']}]
        first = self.do('stocktake', id='ST6', station='A', known=known, hosts=[], parts=['B'],
                        observations=rows)
        self.assertEqual(first['conclusions'], {'B': 'conflict'})
        result = self.do('issue', order='WB', station='A', lines=['line'])
        self.assertEqual(result['refused'], {'line': 'stocktake_hold'})
        second = self.do('stocktake', id='ST7', station='A', known=known, hosts=[], parts=['B'],
                         observations=[{'id': 'o1', 'candidates': ['B']}])
        self.assertEqual(second['conclusions'], {'B': 'sighted'})
        self.assertIn('line', self.do('issue', order='WB', station='A', lines=['line'])['issued'])
        self.assertEqual(self.show('stocktake_status', id='ST6')['held'], ['B'])

    def test_bad_input(self):
        self.part('A')
        known = self.db.view().seq
        base = dict(id='ST6', station='A', known=known, hosts=[], parts=['A'])
        with self.assertRaises(Rule):
            self.do('stocktake', **(base | dict(observations=[{'id': 'o1', 'candidates': ['NOPE']}])))
        with self.assertRaises(Rule):
            self.do('stocktake', **(base | dict(known=known + 5, observations=[])))
        with self.assertRaises(Rule):
            self.do('stocktake', **(base | dict(observations=[
                {'id': 'o1', 'candidates': ['A'], 'parent': 'o2'},
                {'id': 'o2', 'candidates': ['A'], 'parent': 'o1'}])))
        with self.assertRaises(Rule):
            self.do('stocktake', **(base | dict(observations=[{'id': 'o1', 'candidates': ['A'],
                                                              'parent': 'o9'}])))
        self.assertEqual(self.show('available', station='A')[0]['id'], 'A')


if __name__ == '__main__':
    unittest.main()
