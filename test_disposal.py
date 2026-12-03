"""Coverage for recycler handovers, destruction receipts and follow-up work.

The scenarios mirror the disposal specification:
* the H -> M -> P input with the chosen default (minimal extraction of the
  must-keep number P, i.e. the "only remove P" scheme);
* the mandated only-P handover + receipt saga with P re-inspected, fitted to K
  and lent through the ordinary order entry;
* reservation rejection (order reservation and transfer reservation) with the
  original books still able to issue;
* the combined M+P disassembly followed by repairing M and fitting Q into
  P's old slot through the existing ``install`` entry;
* atomic rejection when a declared position has changed or a must-keep number
  would stay in the destruction scope;
* CLI wiring and command aliases.
"""
import json
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
from pathlib import Path

from depot.__main__ import main
from depot.service import command, query
from depot.store import Rule, Store


class DisposalTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path = Path(self.temp.name) / 'depot.db'
        self.db = self.enterContext(Store(self.path))
        self.counter = 0
        self.do('station', id='A')
        self.do('station', id='B')
        self.do('source', id='S', model='M', owner='community')

    def do(self, action, request=None, **args):
        self.counter += 1
        return command(self.db, action, request or f'req-{self.counter}', args)

    def show(self, action, known=None, **args):
        return query(self.db, action, args, known)

    def item(self, key):
        return self.db.view().need('item', key)

    def recv(self, key, component='motor', pair=None, station='A', location='rack'):
        self.do('receive', id=key, source='S', batch='B1', component=component,
                station=station, location=location, pair=pair)

    def qc(self, key, qid=None, outcome='pass'):
        qid = qid or f'QC-{key}'
        return self.do('inspect', id=qid, item=key, outcome=outcome, observation='bench pass')

    def build_hmp(self):
        """Old machine H with recyclable module M fitted; M holds pump P."""
        self.recv('H', component='machine')
        self.recv('M', component='module')
        self.recv('P', component='pump')
        self.qc('P', 'QC-P0')
        self.do('begin_repair', id='R-M0', item='M', station='A',
                responsible='A', observation='build module M')
        self.do('install', id='I-P', repair='R-M0', slot='pump', component='P',
                effective='2025-01-01', supply='stock')
        self.qc('M', 'QC-M-REL0')
        self.do('finish_repair', repair='R-M0', inspection='QC-M-REL0')
        self.do('begin_repair', id='R-H0', item='H', station='A',
                responsible='A', observation='build machine H')
        self.do('install', id='I-M', repair='R-H0', slot='module', component='M',
                effective='2025-02-01', supply='stock')
        self.qc('H', 'QC-H-REL0')
        self.do('finish_repair', repair='R-H0', inspection='QC-H-REL0')

    # ------------------------------------------------------------------ default
    def test_default_handover_extracts_must_keep_pump(self):
        self.build_hmp()
        result = self.do('handover', id='HO-DEFAULT', station='A', host='H', keep=['P'])

        # Chosen default: no positions -> sever only P's direct M/pump edge.
        self.assertTrue(result['defaulted'])
        self.assertEqual(result['scope'], ['H', 'M'])
        self.assertEqual(result['retained'], ['P'])
        self.assertEqual(result['kept_tops'], ['P'])
        self.assertEqual(result['removals'], [
            {'installation': 'I-P', 'host': 'M', 'slot': 'pump', 'component': 'P'}])

        # M stays fitted to H and both enter pending destruction at the station.
        self.assertEqual(self.item('H')['state'], 'disposing')
        self.assertEqual(self.item('M')['state'], 'disposing')
        self.assertEqual(self.item('M').get('host'), 'H')
        inv = self.show('inventory', station='A')
        self.assertEqual({row['id'] for row in inv['disposing']}, {'H', 'M'})

        # P is an independent station item but needs re-acceptance first.
        p = self.item('P')
        self.assertEqual((p['state'], p.get('host'), p['station'], p['inspection']),
                         ('stored', None, 'A', None))
        physical = {row['id']: row for row in inv['physical']}
        self.assertEqual(set(physical), {'P'})
        self.assertFalse(physical['P']['available'])
        self.assertEqual([row['id'] for row in self.show('available', station='A')], [])

        # Re-inspection makes P directly reservable and issuable through the
        # ordinary order entry.
        self.qc('P', 'QC-P-NEW')
        self.assertEqual([row['id'] for row in self.show('available', station='A')], ['P'])
        self.do('order', id='W-P', station='A',
                lines={'p': dict(model='M', component='pump', mode='loan')})
        self.do('reserve', order='W-P', assignments={'p': 'P'})
        self.do('confirm', order='W-P')
        issued = self.do('issue', order='W-P', station='A', lines=['p'])
        self.assertEqual(issued['issued']['p']['item'], 'P')
        self.assertEqual(self.item('P')['state'], 'loaned')

        # The receipt scope is exactly H and M: M is handed to the recycler
        # together with H; P never belongs to the destruction scope.
        receipt = self.do('receipt', id='RCP-D', handover='HO-DEFAULT', items=['H', 'M'])
        self.assertEqual(receipt['state'], 'accepted')
        self.assertEqual(self.item('H')['state'], 'destroyed')
        self.assertEqual(self.item('M')['state'], 'destroyed')
        self.assertEqual(self.item('P')['state'], 'loaned')
        self.assertEqual(self.show('handover_status', handover='HO-DEFAULT')
                         ['handover']['state'], 'settled')

    # ------------------------------------------------------- mandated receipt saga
    def test_only_p_handover_receipt_saga_with_k_loan(self):
        self.build_hmp()
        ho = self.do('handover', id='HO1', station='A', host='H', keep=['P'],
                     positions=[{'host': 'M', 'slot': 'pump', 'component': 'P'}])
        self.assertFalse(ho['defaulted'])
        self.assertEqual(ho['scope'], ['H', 'M'])

        # Re-accept P, fit it into another whole machine K, release K and lend
        # K through the original order/reserve/confirm/issue entry.
        self.qc('P', 'QC-P2')
        self.recv('K', component='machine')
        self.do('begin_repair', id='R-K', item='K', station='A',
                responsible='A', observation='fit recovered pump to K')
        self.do('install', id='I-KP', repair='R-K', slot='pump', component='P',
                effective='2026-05-01', supply='stock')
        self.qc('K', 'QC-K-REL')
        self.do('finish_repair', repair='R-K', inspection='QC-K-REL')
        self.do('order', id='W-K', station='A',
                lines={'k': dict(model='M', component='machine', mode='loan')})
        self.do('reserve', order='W-K', assignments={'k': 'K'})
        self.do('confirm', order='W-K')
        delivery = self.do('issue', order='W-K', station='A', lines=['k'])['issued']['k']
        self.assertEqual(delivery['item'], 'K')
        self.assertEqual(self.item('K')['state'], 'loaned')
        self.assertEqual(self.item('P')['state'], 'installed')
        self.assertEqual(self.item('P')['host'], 'K')

        # A receipt that wrongly lists P is rejected wholesale.
        bad_args = dict(id='RCP-BAD', handover='HO1', items=['H', 'M', 'P'])
        with self.assertRaises(Rule):
            command(self.db, 'receipt', 'req-bad-receipt', bad_args)
        self.assertEqual(self.item('H')['state'], 'disposing')
        self.assertEqual(self.item('M')['state'], 'disposing')
        self.assertEqual(self.db.view().need('handover', 'HO1')['state'], 'open')
        self.assertIsNone(self.db.view().get('receipt', 'RCP-BAD'))
        self.assertEqual(self.item('P')['state'], 'installed')
        self.assertEqual(self.item('P')['host'], 'K')
        work = self.show('work_status', order='W-K')
        self.assertEqual(len(work['deliveries']), 1)
        self.assertEqual(work['deliveries'][0]['id'], delivery['id'])

        # The receipt listing exactly H and M settles the handover.
        ok_args = dict(id='RCP-OK', handover='HO1', items=['H', 'M'])
        first = command(self.db, 'receipt', 'req-ok-receipt', ok_args)
        self.assertEqual(first['id'], 'RCP-OK')
        self.assertEqual(self.item('H')['state'], 'destroyed')
        self.assertEqual(self.item('M')['state'], 'destroyed')
        self.assertEqual(self.db.view().need('handover', 'HO1')['state'], 'settled')

        # K's delivery and P's current custody relation are untouched.
        work = self.show('work_status', order='W-K')
        self.assertEqual([d['id'] for d in work['deliveries']], [delivery['id']])
        self.assertEqual(self.item('K')['state'], 'loaned')
        self.assertEqual(self.item('P')['state'], 'installed')
        self.assertEqual(self.item('P')['host'], 'K')

        # The original handover still records that P was removed from M.
        status = self.show('handover_status', handover='HO1')
        self.assertEqual(status['handover']['removals'][0],
                         {'installation': 'I-P', 'host': 'M', 'slot': 'pump', 'component': 'P'})
        traced_ho = {(row['kind'], row['record']['id'])
                     for row in self.show('trace', kind='handover', id='HO1')['records']}
        self.assertIn(('installation', 'I-P'), traced_ho)
        self.assertIn(('receipt', 'RCP-OK'), traced_ho)
        traced_p = {(row['kind'], row['record']['id'])
                    for row in self.show('trace', kind='item', id='P')['records']}
        self.assertIn(('handover', 'HO1'), traced_p)

        # Retrying the successful receipt request replays the original result.
        second = command(self.db, 'receipt', 'req-ok-receipt', ok_args)
        self.assertEqual(second, first)

        # A different receipt cannot write the same handover off a second time.
        with self.assertRaises(Rule):
            command(self.db, 'receipt', 'req-double-receipt',
                    dict(id='RCP-2', handover='HO1', items=['H', 'M']))
        self.assertEqual(len(self.db.view().all('receipt')), 1)
        self.assertEqual(self.item('H')['state'], 'destroyed')
        self.assertEqual(self.item('M')['state'], 'destroyed')

    # ------------------------------------------------------------- reservations
    def test_order_reserved_host_rejects_handover_but_order_still_issues(self):
        self.build_hmp()
        self.do('order', id='W-H', station='A',
                lines={'h': dict(model='M', component='machine', mode='loan')})
        self.do('reserve', order='W-H', assignments={'h': 'H'})
        seq = self.db.view().seq
        with self.assertRaises(Rule):
            self.do('handover', id='HO-REJ', station='A', host='H', keep=['P'])
        self.assertEqual(self.db.view().seq, seq)
        self.assertIsNone(self.db.view().get('handover', 'HO-REJ'))

        # The reservation pool was not disturbed: confirm and issue H normally.
        self.do('confirm', order='W-H')
        result = self.do('issue', order='W-H', station='A', lines=['h'])
        self.assertEqual(result['issued']['h']['item'], 'H')
        self.assertEqual(self.item('H')['state'], 'loaned')
        self.assertEqual(self.item('M')['state'], 'installed')
        self.assertEqual(self.item('P')['state'], 'installed')

    def test_transfer_reservation_blocks_handover_and_empty_keep_scraps_all(self):
        self.recv('H', component='machine')
        self.qc('H', 'QC-H')
        self.do('transfer', id='T1', origin='A', destination='B', items=['H'])
        with self.assertRaises(Rule):
            self.do('handover', id='HO-T', station='A', host='H', keep=[])
        self.assertIsNone(self.db.view().get('handover', 'HO-T'))

        # Releasing the transfer reservation returns H to the shared pool; a
        # handover with no must-keep numbers scraps the whole machine.
        self.do('cancel_transfer', transfer='T1', station='A', items=['H'])
        ho = self.do('handover', id='HO-ALL', station='A', host='H', keep=[])
        self.assertTrue(ho['defaulted'])
        self.assertEqual(ho['scope'], ['H'])
        self.assertEqual(ho['retained'], [])
        receipt = self.do('receipt', id='RCP-ALL', handover='HO-ALL', items=['H'])
        self.assertEqual(receipt['state'], 'accepted')
        self.assertEqual(self.item('H')['state'], 'destroyed')

    # --------------------------------------------- combined removals and refit
    def test_combined_m_and_p_removal_allows_q_refit_in_old_p_slot(self):
        self.build_hmp()
        past = self.db.view().seq

        ho = self.do('handover', id='HO-C', station='A', host='H', keep=['M', 'P'],
                     positions=[
                         {'host': 'H', 'slot': 'module', 'component': 'M'},
                         {'host': 'M', 'slot': 'pump', 'component': 'P'},
                     ])
        self.assertEqual(set(ho['scope']), {'H'})
        self.assertEqual(set(ho['retained']), {'M', 'P'})
        self.assertEqual(set(ho['kept_tops']), {'M', 'P'})
        self.assertEqual(self.item('H')['state'], 'disposing')
        m, p = self.item('M'), self.item('P')
        self.assertEqual((m['state'], m.get('host'), m['inspection']), ('stored', None, None))
        self.assertEqual((p['state'], p.get('host'), p['inspection']), ('stored', None, None))

        # A pre-handover known query still reconstructs P fitted in M.
        responsibility = self.show('responsibility', past, item='M', effective='2025-06-01')
        self.assertEqual(responsibility['installations']['pump']['component'], 'P')
        past_inventory = self.show('inventory', past, station='A')
        self.assertEqual({row['id'] for row in past_inventory['installed']}, {'M', 'P'})

        # Repair M and fit qualified Q into P's original slot via the existing
        # install entry; the vacated slot must not swap P out again.
        self.recv('Q', component='pump')
        self.qc('Q', 'QC-Q')
        self.do('begin_repair', id='R-M2', item='M', station='A',
                responsible='A', observation='refit the emptied pump slot')
        install_q = self.do('install', id='I-Q', repair='R-M2', slot='pump', component='Q',
                            effective='2026-11-01', supply='stock')
        self.assertEqual(install_q['previous'], 'I-P')
        self.assertEqual(self.item('Q')['state'], 'installed')
        self.assertEqual(self.item('Q')['host'], 'M')
        p_after = self.item('P')
        self.assertEqual((p_after['state'], p_after.get('host')), ('stored', None))

        self.qc('M', 'QC-M-NEW')
        self.do('finish_repair', repair='R-M2', inspection='QC-M-NEW')
        self.assertEqual([row['id'] for row in self.show('available', station='A')], ['M'])

        # The original installation credentials survive and link to the handover.
        trace_ho = self.show('trace', kind='handover', id='HO-C')
        ip = next(row['record'] for row in trace_ho['records']
                  if row['kind'] == 'installation' and row['record']['id'] == 'I-P')
        self.assertEqual(ip['detached_by'], 'HO-C')
        trace_q = {(row['kind'], row['record']['id'])
                   for row in self.show('trace', kind='installation', id='I-Q')['records']}
        self.assertIn(('installation', 'I-P'), trace_q)
        self.assertIn(('handover', 'HO-C'), trace_q)

    # ------------------------------------------------------------- rejection edges
    def test_changed_declared_position_is_rejected_atomically(self):
        # Single-level machine H with P in its pump slot, later replaced by Q
        # through the normal repair replacement flow.
        self.recv('H', component='machine')
        self.qc('H', 'QC-H0')
        self.recv('P', component='pump')
        self.qc('P', 'QC-P0')
        self.do('begin_repair', id='R-H0', item='H', station='A',
                responsible='A', observation='build')
        self.do('install', id='I-P', repair='R-H0', slot='pump', component='P',
                effective='2025-01-01', supply='stock')
        self.qc('H', 'QC-H-REL0')
        self.do('finish_repair', repair='R-H0', inspection='QC-H-REL0')

        self.recv('Q', component='pump')
        self.qc('Q', 'QC-Q')
        self.do('begin_repair', id='R-H1', item='H', station='A',
                responsible='A', observation='replace pump')
        self.do('install', id='I-Q', repair='R-H1', slot='pump', component='Q',
                effective='2026-01-01', supply='stock')
        self.qc('H', 'QC-H-REL1')
        self.do('finish_repair', repair='R-H1', inspection='QC-H-REL1')

        seq = self.db.view().seq
        with self.assertRaises(Rule):
            self.do('handover', id='HO-STALE', station='A', host='H', keep=['Q'],
                    positions=[{'host': 'H', 'slot': 'pump', 'component': 'P'}])
        self.assertEqual(self.db.view().seq, seq)
        self.assertIsNone(self.db.view().get('handover', 'HO-STALE'))
        self.assertEqual(self.item('Q')['state'], 'installed')
        self.assertEqual(self.item('Q')['host'], 'H')
        p = self.item('P')
        self.assertEqual((p['state'], p.get('host'), p['station']), ('repair', None, 'A'))
        self.assertEqual(self.item('H')['state'], 'stored')

    def test_must_keep_still_in_scope_rejects_atomically(self):
        self.build_hmp()
        # Add a second branch H -> O so the declared opening does not free P.
        self.recv('O', component='aux-module')
        self.qc('O', 'QC-O')
        self.do('begin_repair', id='R-H1', item='H', station='A',
                responsible='A', observation='add aux module')
        self.do('install', id='I-O', repair='R-H1', slot='aux', component='O',
                effective='2025-03-01', supply='stock')
        self.qc('H', 'QC-H-REL1')
        self.do('finish_repair', repair='R-H1', inspection='QC-H-REL1')

        seq = self.db.view().seq
        with self.assertRaises(Rule):
            self.do('handover', id='HO-BAD', station='A', host='H', keep=['P'],
                    positions=[{'host': 'H', 'slot': 'aux', 'component': 'O'}])
        self.assertEqual(self.db.view().seq, seq)
        self.assertIsNone(self.db.view().get('handover', 'HO-BAD'))
        # Nothing was partitioned: every original fitting is intact.
        self.assertEqual(self.item('O')['state'], 'installed')
        self.assertEqual(self.item('O')['host'], 'H')
        self.assertEqual(self.item('M')['state'], 'installed')
        self.assertEqual(self.item('M')['host'], 'H')
        self.assertEqual(self.item('P')['state'], 'installed')
        self.assertEqual(self.item('P')['host'], 'M')

    # ------------------------------------------------------------------- routing
    def test_action_and_query_aliases_route_to_same_handler(self):
        self.recv('H', component='machine')
        self.qc('H', 'QC-H')
        # Reference-style vocabulary: action "disposal", keys machine/must_keep.
        ho = command(self.db, 'disposal', 'req-alias-ho',
                     dict(id='HO-A', station='A', machine='H', must_keep=[]))
        self.assertEqual(ho['id'], 'HO-A')
        self.assertEqual(ho['machine'], 'H')
        self.assertEqual(ho['scope'], ['H'])
        # Status query accepts the disposal pointer key under several names.
        status = query(self.db, 'disposal_status', dict(disposal='HO-A'))
        self.assertEqual(status['handover']['id'], 'HO-A')
        status2 = query(self.db, 'disposal', dict(id='HO-A'))
        self.assertEqual(status2['handover']['id'], 'HO-A')
        # Receipt action and pointer key "disposal".
        receipt = command(self.db, 'disposal_receipt', 'req-alias-rc',
                          dict(id='RCP-A', disposal='HO-A', items=['H']))
        self.assertEqual(receipt['id'], 'RCP-A')
        self.assertEqual(receipt['disposal'], 'HO-A')
        self.assertEqual(self.item('H')['state'], 'destroyed')
        listings = query(self.db, 'handovers', dict(station='A'))
        self.assertEqual([h['id'] for h in listings['handovers']], ['HO-A'])
        # The shift view carries open handovers only; this one is settled.
        self.assertEqual(self.show('shift', station='A')['disposals'], [])

    def test_cli_handover_receipt_and_query(self):
        self.build_hmp()
        stdout = StringIO()
        with redirect_stdout(stdout):
            rc = main(['--db', str(self.path), 'do', 'handover', 'cli-req-1',
                       json.dumps(dict(id='HO-CLI', station='A', host='H', keep=['P']))])
        self.assertEqual(rc, 0)
        payload = json.loads(stdout.getvalue())
        self.assertEqual(payload['scope'], ['H', 'M'])

        stderr = StringIO()
        with redirect_stderr(stderr):
            rc = main(['--db', str(self.path), 'do', 'receipt', 'cli-req-bad',
                       json.dumps(dict(id='RCP-CLI-BAD', handover='HO-CLI',
                                      items=['H', 'M', 'P']))])
        self.assertEqual(rc, 1)
        self.assertIn('error', json.loads(stderr.getvalue()))
        self.assertEqual(self.item('H')['state'], 'disposing')

        stdout = StringIO()
        with redirect_stdout(stdout):
            rc = main(['--db', str(self.path), 'do', 'receipt', 'cli-req-ok',
                       json.dumps(dict(id='RCP-CLI-OK', handover='HO-CLI', items=['H', 'M']))])
        self.assertEqual(rc, 0)
        self.assertEqual(json.loads(stdout.getvalue())['id'], 'RCP-CLI-OK')
        self.assertEqual(self.item('H')['state'], 'destroyed')

        stdout = StringIO()
        with redirect_stdout(stdout):
            rc = main(['--db', str(self.path), 'show', 'handover_status',
                       json.dumps(dict(handover='HO-CLI'))])
        self.assertEqual(rc, 0)
        status = json.loads(stdout.getvalue())
        self.assertEqual(status['handover']['state'], 'settled')
        self.assertEqual([r['id'] for r in status['receipts']], ['RCP-CLI-OK'])


if __name__ == '__main__':
    unittest.main()
