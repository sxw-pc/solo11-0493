import random
import tempfile
import unittest
from itertools import product
from pathlib import Path

from depot.service import command, query
from depot.service_life import HostUsage
from depot.store import Rule, Store
from test_depot import DepotTest


class ServiceLifeTest(DepotTest):
    def life_machine(self, *chain, host='host', start_day=1, dates=None):
        """Install the slot replacement chain on the host.

        A component removed from the slot enters repair custody and must pass
        a fresh repair cycle before it can be recovered into the slot again.
        ``dates`` optionally pins an effective day (two-digit string) per link.
        """
        self.part(host)
        for component in dict.fromkeys(chain):
            self.part(f'{host}-{component}')
        self.do('begin_repair', id=f'repair-{host}', item=host, station='A',
                responsible='A', observation='scheduled work')
        fitted = set()
        for index, component in enumerate(chain):
            physical = f'{host}-{component}'
            if component in fitted:
                self.do('begin_repair', id=f'repair-{physical}-refit-{index}', item=physical,
                        station='A', responsible='A', observation='recover for refit')
                self.check(physical, f'refit-{index}')
                self.do('finish_repair', repair=f'repair-{physical}-refit-{index}',
                        inspection=f'{physical}-refit-{index}')
            fitted.add(component)
            day_value = dates[index] if dates else f'{start_day + index:02d}'
            self.do('install', id=f'I-{host}-{index}-{component}', repair=f'repair-{host}',
                    slot='drive', component=physical,
                    effective=f'2025-03-{day_value}', supply='stock')
        self.check(host, 'release')
        self.do('finish_repair', repair=f'repair-{host}', inspection=f'{host}-release')

    def period(self, host, start, end, seq=None):
        self.do('register_service_period', id=f'P-{host}-{seq or start}',
                host=host, start=start, end=end)

    def reading(self, host, start, end, hours, seq, supersedes=None):
        args = {} if supersedes is None else {'supersedes': supersedes}
        self.do('register_meter_reading', id=f'M-{host}-{seq}', host=host, start=start,
                end=end, hours=hours, **args)

    def life_order(self, key, hours, certification='segment'):
        self.do('order', id=key, station='A', lines={'line': dict(
            model='M', component='motor', mode='consume', hours=hours,
            certification=certification)})
        self.do('reserve', order=key, assignments={'line': 'host'})
        self.do('confirm', order=key)

    def test_voucher_consistency_is_all_or_nothing(self):
        self.life_machine('C')
        self.do('register_life_limit', id='LL-C', item='host-C', hours=10)
        self.period('host', '2025-03-01', '2025-03-04')
        seq = self.db.view().seq
        # Any two of the three vouchers are explainable, together they are not.
        self.reading('host', '2025-03-01', '2025-03-04', 8, 'total')
        self.reading('host', '2025-03-02', '2025-03-03', 4, 'day2')
        with self.assertRaises(Rule):
            self.reading('host', '2025-03-01', '2025-03-02', 5, 'day1')
        self.assertEqual(self.db.view().seq, seq + 2)
        status = self.show('service_life', host='host')
        self.assertEqual([r['id'] for r in status['readings']],
                         ['M-host-day2', 'M-host-total'])

    def _c_d_accounting(self, host):
        """Three service days with C, D, C fitted and the shared C/D vouchers."""
        self.period(host, '2025-03-01', '2025-03-04')
        self.reading(host, '2025-03-01', '2025-03-04', 8, 'total')
        self.reading(host, '2025-03-02', '2025-03-03', 4, 'middle')
        self.do('register_life_limit', id=f'LL-{host}-C', item=f'{host}-C', hours=10)
        self.do('register_life_limit', id=f'LL-{host}-D', item=f'{host}-D', hours=10)
        assessment = self.show('service_life', host=host)
        c = next(part for part in assessment['components'] if part['item'] == f'{host}-C')
        self.assertEqual(c['joint_max'], 4)
        self.assertEqual(c['segment_max'], 8)
        self.assertEqual([s['max_hours'] for s in c['segments']], [4, 4])
        self.assertTrue(all(s['proof_missing'] for s in c['segments']))

    def test_only_direct_installed_life_parts_gate_issue(self):
        # Build host -> C (direct, life limited) -> seal (nested, life limited).
        for key in ('host', 'C', 'seal'):
            self.part(key)
        self.do('begin_repair', id='repair-C', item='C', station='A', responsible='A',
                observation='fit seal')
        self.do('install', id='I-seal', repair='repair-C', slot='sealing', component='seal',
                effective='2025-03-01', supply='stock')
        self.check('C', 'release')
        self.do('finish_repair', repair='repair-C', inspection='C-release')
        self.do('begin_repair', id='repair-host', item='host', station='A', responsible='A',
                observation='fit C')
        self.do('install', id='I-C', repair='repair-host', slot='drive', component='C',
                effective='2025-03-01', supply='stock')
        self.check('host', 'release')
        self.do('finish_repair', repair='repair-host', inspection='host-release')
        self.do('register_life_limit', id='LL-C', item='C', hours=10)
        self.do('register_life_limit', id='LL-seal', item='seal', hours=1)
        self.period('host', '2025-03-01', '2025-03-04')
        self.reading('host', '2025-03-01', '2025-03-04', 8, 'total')
        assessment = self.show('service_life', host='host')
        self.assertEqual([part['item'] for part in assessment['components']], ['C'])
        self.do('order', id='W', station='A', lines={'line': dict(
            model='M', component='motor', mode='consume', hours=2)})
        self.do('reserve', order='W', assignments={'line': 'host'})
        self.do('confirm', order='W')
        # C alone has 10-8=2 provable hours left; the nested seal cap is ignored.
        self.assertIn('line', self.do('issue', order='W', station='A',
                                      lines=['line'])['issued'])

    def test_cross_class_contradiction_rejected_end_to_end(self):
        self.life_machine('C')
        self.do('register_life_limit', id='LL-C', item='host-C', hours=100)
        self.period('host', '2025-03-01', '2025-03-04')
        self.reading('host', '2025-03-03', '2025-03-04', 7, 'tail')
        seq = self.db.view().seq
        # First two days cannot jointly cover 56 hours (48-hour ceiling).
        with self.assertRaises(Rule):
            self.reading('host', '2025-03-01', '2025-03-03', 56, 'impossible')
        self.assertEqual(self.db.view().seq, seq)
        status = self.show('service_life', host='host')
        self.assertEqual([r['id'] for r in status['readings']], ['M-host-tail'])

    def test_segment_vs_joint_certification(self):
        self.life_machine('C', 'D', 'C')
        self._c_d_accounting('host')

        self.life_order('W-SEG', 6)
        refused = self.do('issue', order='W-SEG', station='A', lines=['line'])['refused']
        self.assertEqual(refused['line']['reason'], 'service_life')
        evidence = refused['line']['evidence']
        self.assertFalse(evidence['allowed'])
        self.assertEqual(evidence['certification'], 'segment')
        self.assertEqual(evidence['components'][0]['item'], 'host-C')
        self.assertEqual(evidence['components'][0]['remaining'], 2)
        # Reservation survives and no delivery is created.
        self.assertEqual(self.show('work_status', order='W-SEG')['promises'], {'line': 'host'})
        self.assertEqual(self.show('work_status', order='W-SEG')['deliveries'], [])

        # A second machine lets the joint certification prove the same request.
        self.life_machine('C', 'D', 'C', host='host2')
        self._c_d_accounting('host2')
        self.do('order', id='W-JOINT', station='A', lines={'line': dict(
            model='M', component='motor', mode='consume', hours=6,
            certification='joint')})
        self.do('reserve', order='W-JOINT', assignments={'line': 'host2'})
        self.do('confirm', order='W-JOINT')
        issued = self.do('issue', order='W-JOINT', station='A', lines=['line'])['issued']
        self.assertEqual(issued['line']['item'], 'host2')
        c_evidence = next(part for part in issued['line']['service_life']['components']
                          if part['item'] == 'host2-C')
        self.assertEqual(c_evidence['certified_used'], 4)
        self.assertEqual(c_evidence['remaining'], 6)

    def test_segment_certification_passes_with_split_readings(self):
        with Store(self._fresh_db_path('segment')) as db:
            do, show = self._runner(db)
            self._build_c_d_machine(do, show)
            do('register_life_limit', id='LL-C', item='host-C', hours=10)
            do('register_service_period', id='P1', host='host', start='2025-03-01',
               end='2025-03-04')
            do('register_meter_reading', id='M-total', host='host', start='2025-03-01',
               end='2025-03-04', hours=8)
            do('register_meter_reading', id='M-mid', host='host', start='2025-03-02',
               end='2025-03-03', hours=4)
            do('register_meter_reading', id='M-a', host='host', start='2025-03-01',
               end='2025-03-02', hours=2)
            do('register_meter_reading', id='M-c', host='host', start='2025-03-03',
               end='2025-03-04', hours=2)
            c = next(part for part in show('service_life', host='host')['components']
                     if part['item'] == 'host-C')
            self.assertEqual(c['segment_max'], 4)
            self.assertFalse(any(s['proof_missing'] for s in c['segments']))
            do('order', id='W', station='A', lines={'line': dict(
                model='M', component='motor', mode='consume', hours=6)})
            do('reserve', order='W', assignments={'line': 'host'})
            do('confirm', order='W')
            issued = do('issue', order='W', station='A', lines=['line'])['issued']
            self.assertEqual(issued['line']['item'], 'host')

    def test_correct_installation_moves_historical_usage(self):
        # old owns day 1, B is initially fitted on day 3; day 2 sits between them.
        self.life_machine('old', 'B', dates=['01', '03'])
        self.do('register_life_limit', id='LL-B', item='host-B', hours=7)
        self.period('host', '2025-03-01', '2025-03-04')
        for seq, day_hours in enumerate((2, 5, 1), start=1):
            self.reading('host', f'2025-03-{seq:02d}', f'2025-03-{seq + 1:02d}',
                         day_hours, f'd{seq}')
        # Reserve and confirm the 4-hour order before any date correction.
        self.life_order('W4', 4)

        # Move B's installation from day 3 to day 2 without reordering replacements.
        self.do('correct_installation', id='I-host-1-B', effective='2025-03-02',
                responsible='A', reason='job sheet correction')
        b = next(part for part in self.show('service_life', host='host')['components']
                 if part['item'] == 'host-B')
        self.assertEqual(b['segments'][0]['effective'], '2025-03-02')
        self.assertEqual(b['segment_max'], 6)
        # Issue against the original reservation: the line is refused, the
        # reservation survives and no delivery is generated.
        refused = self.do('issue', order='W4', station='A', lines=['line'])['refused']
        self.assertEqual(refused['line']['reason'], 'service_life')
        self.assertEqual(refused['line']['evidence']['components'][0]['remaining'], 1)
        self.assertEqual(self.show('work_status', order='W4')['promises'], {'line': 'host'})
        self.assertEqual(self.show('work_status', order='W4')['deliveries'], [])

        # Undo the correction on a second machine to prove the 1-hour baseline
        # and the evidence captured at an actual signing.
        self.life_machine('old', 'B', host='host2', dates=['01', '03'])
        self.do('register_life_limit', id='LL-B2', item='host2-B', hours=7)
        self.period('host2', '2025-03-01', '2025-03-04')
        for seq, day_hours in enumerate((2, 5, 1), start=1):
            self.reading('host2', f'2025-03-{seq:02d}', f'2025-03-{seq + 1:02d}',
                         day_hours, f'd{seq}')
        self.do('order', id='W4-BASE', station='A', lines={'line': dict(
            model='M', component='motor', mode='consume', hours=4)})
        self.do('reserve', order='W4-BASE', assignments={'line': 'host2'})
        self.do('confirm', order='W4-BASE')
        issued = self.do('issue', order='W4-BASE', station='A', lines=['line'])['issued']
        b_evidence = next(part for part in issued['line']['service_life']['components']
                          if part['item'] == 'host2-B')
        self.assertEqual(b_evidence['certified_used'], 1)
        signed = self.show('trace', kind='delivery', id=issued['line']['id'])
        record = next(row['record'] for row in signed['records']
                      if row['kind'] == 'delivery')
        self.assertEqual(record['service_life']['components'][0]['certified_used'], 1)

    def test_issue_before_correction_then_correction_keeps_evidence(self):
        with Store(self._fresh_db_path('reverse')) as db:
            do, show = self._runner(db)
            do('station', id='A')
            do('source', id='S', model='M', owner='community')
            for key in ('host', 'host-B', 'host-old'):
                do('receive', id=key, source='S', batch='B1', component='motor',
                   station='A', location='rack')
                do('inspect', id=f'{key}-QC', item=key, outcome='pass', observation='ok')
            do('begin_repair', id='repair', item='host', station='A', responsible='A',
               observation='x')
            do('install', id='I-old', repair='repair', slot='drive', component='host-old',
               effective='2025-03-01', supply='stock')
            do('install', id='I-B', repair='repair', slot='drive', component='host-B',
               effective='2025-03-03', supply='stock')
            do('inspect', id='host-release', item='host', outcome='pass', observation='ok')
            do('finish_repair', repair='repair', inspection='host-release')
            do('register_life_limit', id='LL-B', item='host-B', hours=7)
            do('register_service_period', id='P1', host='host', start='2025-03-01',
               end='2025-03-04')
            for seq, day_hours in enumerate((2, 5, 1), start=1):
                do('register_meter_reading', id=f'M{seq}', host='host',
                   start=f'2025-03-{seq:02d}', end=f'2025-03-{seq + 1:02d}',
                   hours=day_hours)
            do('order', id='W', station='A', lines={'line': dict(
                model='M', component='motor', mode='consume', hours=4)})
            do('reserve', order='W', assignments={'line': 'host'})
            do('confirm', order='W')
            issued = do('issue', order='W', station='A', lines=['line'])['issued']
            self.assertEqual(issued['line']['service_life']['components'][0]['certified_used'], 1)
            signing_seq = int(issued['line']['id'].split(':')[0])

            do('correct_installation', id='I-B', effective='2025-03-02',
               responsible='A', reason='job sheet correction')
            current = show('service_life', host='host')['components'][0]
            self.assertEqual(current['item'], 'host-B')
            self.assertEqual(current['segment_max'], 6)
            # Historical view at signing still shows the original one-hour attribution.
            past = query(db, 'service_life', dict(host='host'), signing_seq)
            self.assertEqual(past['components'][0]['segments'][0]['effective'], '2025-03-03')
            self.assertEqual(past['components'][0]['segment_max'], 1)

    def test_superseded_reading_and_unknown_day_margin(self):
        self.life_machine('C')
        self.do('register_life_limit', id='LL-C', item='host-C', hours=10)
        self.period('host', '2025-03-01', '2025-03-04')
        self.reading('host', '2025-03-01', '2025-03-04', 12, 'old')
        # Replacing it with a stricter voucher is allowed; the old one leaves the valid set.
        self.reading('host', '2025-03-01', '2025-03-04', 6, 'new',
                     supersedes='M-host-old')
        status = self.show('service_life', host='host')
        self.assertEqual([r['id'] for r in status['readings']], ['M-host-new'])
        c = status['components'][0]
        self.assertEqual(c['joint_max'], 6)
        # A late voucher above the 24-hour daily bound is rejected atomically.
        seq = self.db.view().seq
        with self.assertRaises(Rule):
            self.reading('host', '2025-03-01', '2025-03-02', 25, 'bad')
        self.assertEqual(self.db.view().seq, seq)
        # So is a voucher contradicting the 6-hour total once other days are fixed.
        self.reading('host', '2025-03-02', '2025-03-04', 1, 'tail')
        with self.assertRaises(Rule):
            self.reading('host', '2025-03-01', '2025-03-02', 7, 'bad2')
        self.assertEqual([r['id'] for r in self.show('service_life', host='host')['readings']],
                         ['M-host-new', 'M-host-tail'])
        # Unmetered registered days still reserve the full 24-hour worst case.
        self.period('host', '2025-03-04', '2025-03-05', 'extra')
        unknown = self.show('service_life', host='host')['components'][0]
        self.assertEqual(unknown['segment_max'], 30)
        with self.assertRaises(Rule):
            self.do('register_meter_reading', id='M-outside', host='host',
                    start='2025-03-05', end='2025-03-06', hours=1)

    def test_legacy_orders_and_bad_inputs_keep_old_rules(self):
        self.life_machine('C')
        # No life limit registered: a consumable line with hours still issues.
        self.do('order', id='W', station='A', lines={'line': dict(
            model='M', component='motor', mode='consume', hours=4)})
        self.do('reserve', order='W', assignments={'line': 'host'})
        self.do('confirm', order='W')
        issued = self.do('issue', order='W', station='A', lines=['line'])['issued']
        self.assertIsNone(issued['line']['service_life'])
        # A spare host lets the legacy (hours-less) order go through on fresh stock.
        self.part('spare')
        self.do('order', id='OLD', station='A', lines={'line': dict(
            model='M', component='motor', mode='consume')})
        self.do('reserve', order='OLD', assignments={'line': 'spare'})
        self.do('confirm', order='OLD')
        self.assertIn('line', self.do('issue', order='OLD', station='A',
                                      lines=['line'])['issued'])
        with self.assertRaises(Rule):
            self.do('order', id='BAD', station='A', lines={'line': dict(
                model='M', component='motor', mode='loan', hours=2)})
        with self.assertRaises(Rule):
            self.do('order', id='BAD2', station='A', lines={'line': dict(
                model='M', component='motor', mode='consume', hours=0)})
        with self.assertRaises(Rule):
            self.do('register_meter_reading', id='M-bad', host='host',
                    start='2025-03-01', end='2025-03-02', hours=25)

    # ------------------------------------------------------------------
    # Helpers for self-contained local databases.
    # ------------------------------------------------------------------

    def _fresh_db_path(self, label):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        return Path(temp.name) / f'{label}.db'

    def _runner(self, db):
        counter = {'n': 0}

        def do(action, **args):
            counter['n'] += 1
            return command(db, action, str(counter['n']), args)

        def show(action, **args):
            return query(db, action, args)

        return do, show

    def _build_c_d_machine(self, do, show):
        do('station', id='A')
        do('source', id='S', model='M', owner='community')
        for key in ('host', 'host-C', 'host-D'):
            do('receive', id=key, source='S', batch='B1', component='motor',
               station='A', location='rack')
            do('inspect', id=f'{key}-QC', item=key, outcome='pass', observation='ok')
        do('begin_repair', id='repair', item='host', station='A', responsible='A',
           observation='x')
        do('install', id='I1', repair='repair', slot='drive', component='host-C',
           effective='2025-03-01', supply='stock')
        do('install', id='I2', repair='repair', slot='drive', component='host-D',
           effective='2025-03-02', supply='stock')
        do('begin_repair', id='repair-C', item='host-C', station='A', responsible='A',
           observation='recover for refit')
        do('inspect', id='C-reuse', item='host-C', outcome='pass', observation='recover')
        do('finish_repair', repair='repair-C', inspection='C-reuse')
        do('install', id='I3', repair='repair', slot='drive', component='host-C',
           effective='2025-03-03', supply='stock')
        do('inspect', id='host-release', item='host', outcome='pass', observation='ok')
        do('finish_repair', repair='repair', inspection='host-release')


class SolverPropertyTest(unittest.TestCase):
    """The dual flow solver must agree with brute-force enumeration."""

    def test_bounds_and_feasibility_match_enumeration(self):
        rng = random.Random(20250301)
        day_count = 3
        days = [f'2025-03-{d:02d}' for d in range(1, day_count + 1)]
        close = f'2025-03-{day_count + 1:02d}'
        all_ends = days + [close]

        def brute_force(readings, selected):
            values = []
            for combo in product(range(MAX_DAILY + 1), repeat=day_count):
                if all(sum(combo[days.index(r['start']):all_ends.index(r['end'])]) == r['hours']
                       for r in readings):
                    values.append(sum(combo[days.index(d)] for d in selected))
            return (min(values), max(values)) if values else None

        checks = 0
        for _ in range(120):
            readings = []
            for k in range(rng.randint(0, 4)):
                i = rng.randrange(day_count)
                j = rng.randrange(i + 1, day_count + 1)
                readings.append(dict(id=f'r{k}', host='H', start=days[i], end=all_ends[j],
                                     hours=rng.randrange(0, MAX_DAILY * (j - i) + 1)))
            model = HostUsage('H', days, readings, closes=[close])
            selected = sorted(rng.sample(days, rng.randint(1, day_count)))
            expected = brute_force(readings, selected)
            if expected is None:
                self.assertFalse(model.feasible, readings)
                continue
            self.assertTrue(model.feasible, readings)
            self.assertEqual(model.bounds(selected), expected)
            checks += 1
        self.assertGreater(checks, 50)

    def test_cross_class_contradiction_is_infeasible(self):
        # x1+x2 forced to 56 over two 24-hour days, with day 3 pinned to 7.
        days = ['2025-03-01', '2025-03-02', '2025-03-03']
        model = HostUsage('H', days, [
            dict(id='a', host='H', start=days[0], end=days[2], hours=56),
            dict(id='b', host='H', start=days[2], end='2025-03-04', hours=7),
        ], closes=['2025-03-04'])
        self.assertFalse(model.feasible)


MAX_DAILY = 24


if __name__ == '__main__':
    unittest.main()
