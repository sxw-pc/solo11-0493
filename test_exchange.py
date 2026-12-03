import tempfile
import unittest
from pathlib import Path

from depot.service import command, query
from depot.store import Rule, Store


class ExchangeTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.path = Path(temp.name) / 'depot.db'
        self.db = self.enterContext(Store(self.path))
        self.counter = 0
        self.do('station', id='ST')
        self.do('source', id='SRC', model='M-17', owner='公用设施周转库')

    def do(self, action, **args):
        self.counter += 1
        return command(self.db, action, f'req-{self.counter}', args)

    def show(self, action, known=None, **args):
        return query(self.db, action, args, known)

    def module(self, key):
        self.do('receive', id=key, source='SRC', batch='B1', component='motor',
                station='ST', location=f'rack-{key}')
        self.do('inspect', id=f'{key}-QC', item=key, outcome='pass', observation='bench pass')

    def host_pump(self, host, module, slot='drive'):
        self.do('receive', id=host, source='SRC', batch='B1', component='pump',
                station='ST', location=f'bay-{host}')
        self.do('inspect', id=f'{host}-QC', item=host, outcome='pass', observation='bench pass')
        self.do('begin_repair', id=f'{host}-build', item=host, station='ST', responsible='ST',
                observation='fit module')
        self.do('install', id=f'{host}-fit', repair=f'{host}-build', slot=slot,
                component=module, effective='2025-01-01', supply='stock')
        self.do('inspect', id=f'{host}-rel', item=host, outcome='pass', observation='release pass')
        self.do('finish_repair', repair=f'{host}-build', inspection=f'{host}-rel')

    def spare_pump(self, key):
        self.do('receive', id=key, source='SRC', batch='B1', component='pump',
                station='ST', location=f'bay-{key}')
        self.do('inspect', id=f'{key}-QC', item=key, outcome='pass', observation='bench pass')

    def bench(self, hosts=(('A', 'X'), ('B', 'Y')), spares=(), duty=('S',)):
        for key in ('X', 'Y'):
            self.module(key)
        for key in spares:
            self.module(key)
        for key in duty:
            self.spare_pump(key)
        self.host_pump('A', 'X')
        self.host_pump('B', 'Y')
        hosts = [dict(host=h, slot='drive', component=m,
                      target={'A': 'Y', 'B': 'X'}[h]) for h, m in hosts]
        spare_specs = [dict(item=t, slot='drive') for t in spares]
        return self.do('open_exchange', id='EX', station='ST', hosts=hosts,
                       trays=['P1', 'P2'], duty=list(duty), start='2025-03-01',
                       spares=spare_specs, observation='module swap across shifts')

    def status(self):
        return self.show('exchange_status', id='EX')

    def step_no(self, label):
        return next(s['step'] for s in self.status()['steps'] if s['step'].endswith(label))

    def current_step(self):
        status = self.status()
        return status['steps'][status['progress']]['step']

    def sign(self, **extra):
        return self.do('exchange_step', id='EX', step=self.current_step(), **extra)

    def release(self, host):
        # The FINISH step references the release inspection signed just before it.
        progress = self.status()['progress']
        self.do('inspect', id=f'{host}-EXREL', item=host, outcome='pass', observation='exchange release')
        step = self.status()['steps'][progress]['step']
        return self.do('exchange_step', id='EX', step=step, inspection=f'{host}-EXREL')

    # ------------------------------------------------------------------ #
    def test_open_validates_physical_state_and_guards(self):
        self.bench()
        status = self.status()
        self.assertEqual([(h['host'], h['fitted'], h['empty']) for h in status['hosts']],
                         [('A', 'X', False), ('B', 'Y', False)])
        self.assertEqual([(t['tray'], t['occupant']) for t in status['trays']],
                         [('P1', None), ('P2', None)])
        self.assertEqual(status['duty'], [dict(item='S', on_duty=True)])
        with self.assertRaises(Rule):
            self.do('open_exchange', id='EX2', station='ST',
                    hosts=[dict(host='A', slot='drive', component='X', target='Y'),
                           dict(host='B', slot='drive', component='Y', target='X')],
                    trays=['P1', 'P2'], duty=['S'], start='2025-03-02')
        # Claims block the ordinary repair and custody entries.
        with self.assertRaises(Rule):
            self.do('begin_repair', id='r1', item='A', station='ST', responsible='ST', observation='x')
        with self.assertRaises(Rule):
            self.do('locate', item='Y', station='ST', location='elsewhere')
        with self.assertRaises(Rule):
            self.do('reserve', order='W', assignments={'1': 'X'}) if False else self._reserve('X')

    def _reserve(self, item):
        self.do('order', id='OW', station='ST',
                lines={'1': dict(model='M-17', component='motor', mode='loan')})
        self.do('reserve', order='OW', assignments={'1': item})

    def test_shift_handoff_removal_trays_and_trace(self):
        self.bench()
        # Plan begins: B enters repair, Y comes off into tray P1.
        self.sign()  # begin B
        self.sign()  # remove Y -> P1
        status = self.status()
        b = next(h for h in status['hosts'] if h['host'] == 'B')
        self.assertTrue(b['empty'] and b['fitted'] is None)
        self.assertEqual(next(t for t in status['trays'] if t['tray'] == 'P1')['occupant'], 'Y')
        self.assertEqual(next(t for t in status['trays'] if t['tray'] == 'P2')['occupant'], None)
        y = next(p for p in self.show('inventory', station='ST')['physical'] if p['id'] == 'Y')
        self.assertEqual((y['state'], y['location']), ('repair', 'P1'))
        self.assertIsNone(y['inspection'])
        # The original installation voucher still traces Y to B's slot.
        trace = self.show('trace', kind='item', id='Y')
        installs = [r['record'] for r in trace['records'] if r['kind'] == 'installation']
        self.assertTrue(any(i['host'] == 'B' and i['component'] == 'Y' and i.get('removed_by')
                            for i in installs))
        # Repeating the removal, or fitting Y before its re-inspection, is refused;
        # the first removal and tray occupancy remain in force.
        seq = self.db.view().seq
        with self.assertRaises(Rule):
            self.do('exchange_step', id='EX', step=self.step_no(':begin'))
        with self.assertRaises(Rule):
            self.do('exchange_step', id='EX',
                    step=next(s['step'] for s in self.status()['steps']
                              if s['detail'].get('host') == 'A' and s['kind'] == 'install'))
        self.assertEqual(self.db.view().seq, seq)
        self.assertEqual(next(t for t in self.status()['trays'] if t['tray'] == 'P1')['occupant'], 'Y')

    def test_issue_gate_keeps_s_until_swap_is_finishable(self):
        self.bench()
        self.do('order', id='WO', station='ST',
                lines={'s': dict(model='M-17', component='pump', mode='loan')})
        self.do('reserve', order='WO', assignments={'s': 'S'})
        self.do('confirm', order='WO')
        # Before the bench opens, issuing S would leave two healthy hosts but no
        # way to finish the swap: the gate must refuse while keeping the reserve.
        result = self.do('issue', order='WO', station='ST', lines=['s'])
        self.assertEqual(result['refused'], {'s': 'exchange_unfinishable'})
        self.assertEqual(self.show('work_status', order='WO')['promises'], {'s': 'S'})
        # Drive the swap to completion.
        self._run_direct_swap()
        self.assertEqual(self.status()['state'], 'finished')
        self.assertEqual([(h['host'], h['fitted']) for h in self.status()['hosts']],
                         [('A', 'Y'), ('B', 'X')])
        # Now the same line really delivers the loan.
        issued = self.do('issue', order='WO', station='ST', lines=['s'])['issued']
        self.assertEqual(issued['s']['item'], 'S')
        s = next(p for p in self.show('inventory', station='ST')['physical']
                 if p['id'] == 'S') if any(p['id'] == 'S' for p in
                 self.show('inventory', station='ST')['physical']) else None
        self.assertIsNone(s)
        self.assertEqual(self.show('work_status', order='WO')['deliveries'][0]['state'], 'loaned')

    def test_unrelated_line_still_delivers_and_later_lines_see_delivery(self):
        self.bench()
        self.module('Z')
        self.do('order', id='WO2', station='ST',
                lines={'s': dict(model='M-17', component='pump', mode='loan'),
                       'z': dict(model='M-17', component='motor', mode='consume')})
        self.do('reserve', order='WO2', assignments={'s': 'S', 'z': 'Z'})
        self.do('confirm', order='WO2')
        result = self.do('issue', order='WO2', station='ST', lines=['z', 's'])
        self.assertEqual(set(result['issued']), {'z'})
        self.assertEqual(result['refused'], {'s': 'exchange_unfinishable'})
        # The consumed motor really left the station; the S reservation stands.
        status = self.show('work_status', order='WO2')
        self.assertEqual(status['promises'], {'s': 'S'})
        self.assertEqual(status['deliveries'][0]['state'], 'consumed')

    def _run_direct_swap(self):
        self.sign()                       # 1 begin B
        self.sign()                       # 2 remove Y -> P1
        self.sign(observation='Y bench')  # 3 inspect Y
        self.sign()                       # 4 begin A
        self.sign()                       # 5 remove X -> P2
        self.sign(observation='X bench')  # 6 inspect X
        self.sign()                       # 7 install Y into A
        self.release('A')                 # 8 release inspection + finish A
        # B stays in its continuous repair and now receives X.
        self.sign()                       # 9 install X into B
        self.release('B')                 # 10 release inspection + finish B

    def test_temporary_part_plan_allows_mid_shift_loan_and_resumes(self):
        self.bench(spares=('T',))
        status = self.status()
        self.assertEqual([s['kind'] for s in status['steps']],
                         ['begin', 'remove', 'inspect', 'install', 'finish',
                          'begin', 'remove', 'inspect', 'install', 'finish',
                          'begin', 'remove', 'install', 'finish'])
        self.do('order', id='WOT', station='ST',
                lines={'s': dict(model='M-17', component='pump', mode='loan')})
        self.do('reserve', order='WOT', assignments={'s': 'S'})
        self.do('confirm', order='WOT')
        # First shift: B goes to the bench, Y to P1, B is made healthy with T.
        for _ in range(5):
            step = self.status()['next_step']
            if step['kind'] == 'finish':
                self.release('B')
            elif step['kind'] == 'inspect':
                self.sign(observation='bench')
            else:
                self.sign()
        status = self.status()
        self.assertEqual(next(h for h in status['hosts'] if h['host'] == 'B')['fitted'], 'T')
        self.assertTrue(next(h for h in status['hosts'] if h['host'] == 'B')['on_duty'])
        # A now enters repair and Y is already on its tray; at this handoff S is
        # only needed until B relieves it — B can stand duty, so S can leave.
        self.sign()                       # 6 begin A
        result = self.do('issue', order='WOT', station='ST', lines=['s'])
        self.assertIn('s', result['issued'])
        # Reopen the database mid-shift: resume purely from signed physical state.
        with Store(self.path) as fresh:
            def again(action, **args):
                self.counter += 1
                return command(fresh, action, f'req-{self.counter}', args)

            def view(action, **args):
                return query(fresh, action, args)

            resumed = view('exchange_status', id='EX')
            self.assertEqual(resumed['loaned_auxiliary'], ['S'])
            self.assertEqual(resumed['progress'], 6)
            self.assertEqual(next(t for t in resumed['trays'] if t['tray'] == 'P1')['occupant'], 'Y')
            # S is physically gone and must not reappear in the remaining plan.
            self.assertTrue(all('S' not in str(s['detail']) for s in resumed['steps'][6:]))
            # 7 remove X -> P2, 8 inspect X, 9 install Y -> A, 10 finish A
            again('exchange_step', id='EX')
            again('exchange_step', id='EX', observation='X bench')
            again('exchange_step', id='EX')
            again('inspect', id='A-EXREL2', item='A', outcome='pass', observation='release')
            again('exchange_step', id='EX', inspection='A-EXREL2')
            # 11 begin B, 12 remove T back to its rack, 13 install X -> B, 14 finish
            again('exchange_step', id='EX')
            again('exchange_step', id='EX')
            again('exchange_step', id='EX')
            again('inspect', id='B-EXREL2', item='B', outcome='pass', observation='release')
            again('exchange_step', id='EX', inspection='B-EXREL2')
            final = view('exchange_status', id='EX')
            self.assertEqual(final['state'], 'finished')
            self.assertEqual([(h['host'], h['fitted']) for h in final['hosts']],
                             [('A', 'Y'), ('B', 'X')])
            # Every repair the exchange opened is finished; none is left open.
            trace_records = view('trace', kind='exchange', id='EX')['records']
            repairs = [r['record'] for r in trace_records if r['kind'] == 'repair']
            self.assertTrue(repairs)
            self.assertTrue(all(r['state'] == 'finished' for r in repairs))
            # B runs two exchange repairs (temp fit, then X fit); both finish.
            b_repairs = [r for r in repairs if r['item'] == 'B' and r.get('exchange') == 'EX']
            self.assertEqual(len(b_repairs), 2)
            x_install = next(r['record'] for r in trace_records
                             if r['kind'] == 'installation' and r['record']['component'] == 'X'
                             and r['record'].get('exchange') == 'EX')
            x_repair = next(r for r in b_repairs if x_install['id'] in r['installations'])
            self.assertEqual(x_repair['state'], 'finished')
            # The earlier B repair only ever held the temporary part.
            other = next(r for r in b_repairs if r is not x_repair)
            self.assertNotIn(x_install['id'], other['installations'])
            t = next(x for x in final['temporary'] if x['item'] == 'T')
            self.assertFalse(t['fitted'])
            self.assertEqual(t['location'], 'rack-T')
            self.assertTrue(all(h['on_duty'] for h in final['hosts']))
            self.assertTrue(all(tray['occupant'] is None for tray in final['trays']))
            # New installation vouchers carry the exchange and the temp marker.
            trace = view('trace', kind='exchange', id='EX')
            installs = [r['record'] for r in trace['records'] if r['kind'] == 'installation']
            exchange_installs = [i for i in installs if i.get('exchange') == 'EX']
            self.assertTrue(any(i['component'] == 'T' and i.get('temporary') for i in exchange_installs))
            self.assertTrue(exchange_installs)
            self.assertTrue(all(i.get('temporary') in (True, False) for i in exchange_installs))
            # Every swap-created installation is linked back to this exchange.
            self.assertEqual(len(exchange_installs),
                             len([i for i in installs if i['id'].startswith('EX:')]))

    def test_duty_requires_fitted_slot_and_healthy_release(self):
        self.bench()
        self.sign()  # begin B
        self.sign()  # remove Y
        # B is under repair with an empty slot: it cannot stand duty; S still can.
        status = self.status()
        self.assertFalse(next(h for h in status['hosts'] if h['host'] == 'B')['on_duty'])
        self.assertTrue(next(d for d in status['duty'] if d['item'] == 'S')['on_duty'])

    def test_rejected_bench_actions_leave_first_removal_intact(self):
        self.bench()
        self.sign()  # begin B
        self.sign()  # remove Y -> P1
        seq = self.db.view().seq
        # Fitting Y before its re-inspection is refused through the exchange gate.
        install_y = next(s['step'] for s in self.status()['steps']
                         if s['kind'] == 'install' and s['detail'].get('component') == 'Y')
        with self.assertRaises(Rule):
            self.do('exchange_step', id='EX', step=install_y)
        # The ordinary repair entry cannot touch the exchange's open repair.
        with self.assertRaises(Rule):
            self.do('install', id='rogue', repair=f'EX:{self.step_no(":begin")}:repair',
                    slot='drive', component='Y', effective='2025-03-10', supply='recovered')
        # A failed-acceptance module can never be fitted.
        self.do('inspect', id='Y-bad', item='Y', outcome='fail', observation='bench fault')
        with self.assertRaises(Rule):
            self.do('exchange_step', id='EX', step=install_y)
        # The planned re-inspection step restores acceptance and then signs off.
        self.sign(observation='Y re-checked')
        self.assertEqual(self.db.view().need('item', 'Y')['inspection'],
                         f'EX:{self.step_no(":inspect")}:inspection')
        # First removal and tray occupancy remain the physical truth.
        status = self.status()
        self.assertTrue(next(h for h in status['hosts'] if h['host'] == 'B')['empty'])
        self.assertEqual(next(t for t in status['trays'] if t['tray'] == 'P1')['occupant'], 'Y')

    def test_open_rejects_bad_initial_state(self):
        # Build the bench but then reserve S: no emergency duty pump remains.
        self.bench()
        with self.assertRaises(Rule):
            self.do('open_exchange', id='BAD', station='ST',
                    hosts=[dict(host='A', slot='drive', component='X', target='Y'),
                           dict(host='B', slot='drive', component='Y', target='X')],
                    trays=['Q1', 'Q2'], duty=[], start='2025-03-02')
        # A single tray is not enough.
        with self.assertRaises(Rule):
            self.do('open_exchange', id='BAD2', station='ST',
                    hosts=[dict(host='A', slot='drive', component='X', target='Y'),
                           dict(host='B', slot='drive', component='Y', target='X')],
                    trays=['Q1'], duty=['S'], start='2025-03-02')
        # Wrong current module in the declared slot.
        with self.assertRaises(Rule):
            self.do('open_exchange', id='BAD3', station='ST',
                    hosts=[dict(host='A', slot='drive', component='Y', target='X'),
                           dict(host='B', slot='drive', component='X', target='Y')],
                    trays=['Q1', 'Q2'], duty=['S'], start='2025-03-02')


if __name__ == '__main__':
    unittest.main()
