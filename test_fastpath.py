"""Acceptance tests for the cross-process reusable ``available`` fast path.

Every check goes through the public entries :func:`depot.service.command` and
:func:`depot.service.query` (and the CLI in a subprocess for the
cross-process/reopen guarantee).  The decode meter counts raw business entity
revisions (rows of ``revisions``) decoded through ``depot.store.View``.
"""
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from depot.service import command, query
from depot.store import MIGRATIONS, Rule, Store, View, encode

WORKSPACE = Path(__file__).resolve().parent


class RevisionDecodeMeter:
    """Count revision rows decoded via ``View.get``/``View.all``.

    A ``View.get`` decodes at most one latest revision; a ``View.all`` decodes
    one latest revision per entity id.  The counting SELECTs only inspect the
    ``revisions`` table and never decode payloads themselves.
    """

    def __init__(self):
        self.count = 0
        self._get = View.get
        self._all = View.all

    def __enter__(self):
        meter = self

        def counted_get(self, kind, key, default=None):
            row = self.db.execute(
                'SELECT 1 FROM revisions WHERE kind=? AND id=? AND seq<=? '
                'ORDER BY seq DESC LIMIT 1',
                (kind, str(key), self.seq)).fetchone()
            if row is not None:
                meter.count += 1
            return meter._get(self, kind, key, default)

        def counted_all(self, kind):
            rows = self.db.execute(
                '''SELECT r.data FROM revisions r JOIN
                   (SELECT id, max(seq) AS seq FROM revisions
                    WHERE kind=? AND seq<=? GROUP BY id) latest
                   ON r.id = latest.id AND r.seq = latest.seq
                   WHERE r.kind=?''', (kind, self.seq, kind)).fetchall()
            meter.count += len(rows)
            return meter._all(self, kind)

        View.get = counted_get
        View.all = counted_all
        return self

    def __exit__(self, *exc):
        View.get = self._get
        View.all = self._all


class FastPathTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.path = Path(temp.name) / 'depot.db'
        self.db = self.enterContext(Store(self.path))
        self.counter = 0
        self.do('station', id='A')
        self.do('station', id='B')
        self.do('source', id='S', model='M', owner='community')

    # -- public-entry helpers ------------------------------------------------
    def do(self, action, **args):
        self.counter += 1
        return command(self.db, action, str(self.counter), args)

    def do_request(self, request, action, **args):
        return command(self.db, action, request, args)

    def show(self, action, known=None, **args):
        return query(self.db, action, args, known)

    def part(self, key, component='motor', batch='B1', station='A'):
        self.do('receive', id=key, source='S', batch=batch, component=component,
                station=station, location='rack')
        self.check(key)

    def check(self, key, suffix='QC', outcome='pass'):
        return self.do('inspect', id=f'{key}-{suffix}', item=key, outcome=outcome,
                       observation='bench release')

    def build_c_chain(self, parent='P', child='C', module='M', machine='H'):
        """Normal jobs: split P -> C, fit C into M, fit M into H, release each."""
        self.do('receive', id=parent, source='S', batch='B1', component='assembly',
                station='A', location='parent-rack')
        self.check(parent)
        self.do('split', item=parent, inspection=f'{parent}-QC',
                children=[{'id': child, 'component': 'motor'}])
        self.check(child)
        self.do('receive', id=module, source='S', batch='B1', component='module',
                station='A', location='module-rack')
        self.do('begin_repair', id='RM', item=module, station='A', responsible='A',
                observation='build module')
        self.do('install', id='IM-C', repair='RM', slot='drive', component=child,
                effective='2026-01-01', supply='stock')
        self.check(module, suffix='release')
        self.do('finish_repair', repair='RM', inspection=f'{module}-release')
        self.do('receive', id=machine, source='S', batch='B1', component='machine',
                station='A', location='machine-rack')
        self.do('begin_repair', id='RH', item=machine, station='A', responsible='A',
                observation='build machine')
        self.do('install', id='IH-M', repair='RH', slot='module', component=module,
                effective='2026-02-01', supply='stock')
        self.check(machine, suffix='release')
        self.do('finish_repair', repair='RH', inspection=f'{machine}-release')

    def cli_show(self, arguments, *extra):
        proc = subprocess.run(
            [sys.executable, '-B', '-m', 'depot', '--db', str(self.path),
             'show', 'available', json.dumps(arguments), *extra],
            cwd=str(WORKSPACE), capture_output=True, text=True,
            env={**os.environ, 'PYTHONPATH': str(WORKSPACE)}, timeout=60)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        return json.loads(proc.stdout)

    # -- the headline handover scenario -------------------------------------
    def test_quality_event_on_split_parent_propagates_through_install_chain(self):
        for key in ('L1', 'L2'):
            self.part(key)
        self.build_c_chain()

        before = [p['id'] for p in self.show('available', station='A')]
        self.assertIn('H', before)
        self.assertIn('L1', before)
        self.assertIn('L2', before)

        # Quality event registered against C's split parent P.  The physical
        # records of H, M and C are untouched by this command.
        self.do('incident', id='Q1', batch='B1', evidence='P trace confirms defect',
                targets=['P'])
        k_seq = self.db.view().seq
        ordinary_k = self.show('available', k_seq, station='A')
        ids_k = [p['id'] for p in ordinary_k]
        self.assertNotIn('H', ids_k)
        self.assertNotIn('C', ids_k)   # C is installed, never a stored candidate
        self.assertNotIn('M', ids_k)
        self.assertIn('L1', ids_k)     # unaffected loose parts stay available
        self.assertIn('L2', ids_k)

        # The current (head) ordinary query agrees and publishes K's snapshot.
        current_k = [p['id'] for p in self.show('available', station='A')]
        self.assertEqual(current_k, ids_k)
        fast_k = self.show('available', station='A', fast_only=True)
        self.assertTrue(fast_k['ready'])
        self.assertEqual(fast_k['seq'], k_seq)
        self.assertEqual(fast_k['ids'], ids_k)

        # Re-inspect / clear only C: the event's restriction on C is lifted.
        self.do('review', id='RC1', incident='Q1', item='C',
                observation='rebench confirms clear', outcome='clear')
        l_seq = self.db.view().seq
        ordinary_l = self.show('available', station='A')
        ids_l = [p['id'] for p in ordinary_l]
        self.assertIn('H', ids_l)      # chain accepts again
        self.assertEqual(
            [p['id'] for p in self.show('available', k_seq, station='A')], ids_k)

        fast_l = self.show('available', station='A', fast_only=True)
        self.assertTrue(fast_l['ready'])
        self.assertEqual(fast_l['seq'], l_seq)
        self.assertEqual(fast_l['items'], ordinary_l)

        # Reopen the database in a brand-new process via the original CLI:
        # the persisted fast result and the historical semantics both survive.
        cli_current = self.cli_show({'station': 'A', 'fast_only': True})
        self.assertTrue(cli_current['ready'])
        self.assertEqual(cli_current['ids'], ids_l)
        cli_k_history = self.cli_show({'station': 'A'}, '--known', str(k_seq))
        self.assertNotIn('H', [p['id'] for p in cli_k_history])
        cli_fast_k = self.cli_show({'station': 'A', 'fast_only': True},
                                   '--known', str(k_seq))
        # Default capacity is one newest list: K was evicted by the L publish,
        # so the fast answer honestly asks for an ordinary query.
        self.assertFalse(cli_fast_k['ready'])
        self.assertTrue(cli_fast_k['needs_query'])
        self.assertNotIn('items', cli_fast_k)

        # An in-process second connection (closed/reopened Store) sees the same.
        with Store(self.path) as reopened:
            reopened_fast = query(reopened, 'available',
                                  {'station': 'A', 'fast_only': True})
            self.assertTrue(reopened_fast['ready'])
            self.assertEqual(reopened_fast['ids'], ids_l)

    # -- reservation fast path with replay / rejected attempts --------------
    def test_reservation_lifecycle_replay_and_rejected_attempt(self):
        self.part('X')
        self.part('Y')
        # First ordinary query establishes the fast path (full read allowed).
        self.assertEqual([p['id'] for p in self.show('available', station='A')],
                         ['X', 'Y'])
        before = self.show('available', station='A', fast_only=True)
        self.assertTrue(before['ready'])
        seq_before = before['seq']
        self.assertIn('X', before['ids'])

        # Origin-station transfer reservation of the already-available X.
        self.do('transfer', id='T1', origin='A', destination='B', items=['X'])
        seq_reserved = self.db.view().seq
        during = self.show('available', station='A', fast_only=True)
        self.assertTrue(during['ready'])
        self.assertEqual(during['seq'], seq_reserved)
        self.assertNotIn('X', during['ids'])
        self.assertIn('Y', during['ids'])
        self.assertEqual(during['items'], self.show('available', station='A'))
        self.assertNotIn('X', [p['id']
                               for p in self.show('available', seq_reserved, station='A')])

        # Cancel the not-yet-loaded reservation; X returns.
        cancel_request = str(self.counter + 1)  # assigned by the next do()
        self.do('cancel_transfer', transfer='T1', station='A', items=['X'])
        seq_cancelled = self.db.view().seq
        after = self.show('available', station='A', fast_only=True)
        self.assertTrue(after['ready'])
        self.assertEqual(after['seq'], seq_cancelled)
        self.assertIn('X', after['ids'])
        self.assertEqual(after['items'], self.show('available', station='A'))
        self.assertIn('X', [p['id']
                            for p in self.show('available', seq_cancelled, station='A')])
        self.assertLess(seq_before, seq_reserved)
        self.assertLess(seq_reserved, seq_cancelled)

        # Replaying the cancel under its original request number returns the
        # original response and creates no new journal sequence; the reusable
        # snapshot stays valid (exact hit, no maintenance).
        cancel_args = dict(transfer='T1', station='A', items=['X'])
        first_replay = self.do_request(cancel_request, 'cancel_transfer', **cancel_args)
        second_replay = self.do_request(cancel_request, 'cancel_transfer', **cancel_args)
        self.assertEqual(first_replay, second_replay)
        self.assertEqual(self.db.view().seq, seq_cancelled)
        with RevisionDecodeMeter() as meter:
            replayed = self.show('available', station='A', fast_only=True)
        self.assertEqual(replayed['seq'], seq_cancelled)
        self.assertFalse(replayed.get('refreshed'))
        self.assertEqual(replayed['ids'], after['ids'])
        self.assertLessEqual(meter.count, 2)  # only the station existence checks

        # A rejected reservation rolls back (no journal seq, no revisions) and
        # must not invalidate the reusable result.
        with self.assertRaises(Rule):
            self.do_request('rejected-reserve-1', 'reserve',
                           order='missing-order', assignments={'line': 'X'})
        with self.assertRaises(Rule):
            self.do_request('rejected-transfer-1', 'transfer',
                            id='T-BAD', origin='A', destination='A', items=['X'])
        self.assertEqual(self.db.view().seq, seq_cancelled)
        with RevisionDecodeMeter() as meter:
            still = self.show('available', station='A', fast_only=True)
        self.assertTrue(still['ready'])
        self.assertEqual(still['seq'], seq_cancelled)
        self.assertEqual(still['ids'], after['ids'])
        self.assertLessEqual(meter.count, 2)

    # -- incremental decode budget with 200 independent loose parts ---------
    def test_incremental_decode_budget_with_200_loose_parts(self):
        for i in range(200):
            self.part(f'L{i:03d}')
        x_key = 'L001'
        self.build_c_chain()

        # The initial establishment may read everything; meter it just to
        # record that the full read really happens once.
        with RevisionDecodeMeter() as build_meter:
            built = self.show('available', station='A')
        build_ids = [p['id'] for p in built]
        self.assertGreater(build_meter.count, 40)
        self.assertIn('H', build_ids)
        self.assertIn(x_key, build_ids)
        self.assertEqual(len([i for i in build_ids if i.startswith('L')]), 200)

        def measured_cycle(label, change):
            change()
            with RevisionDecodeMeter() as meter:
                fast = self.show('available', station='A', fast_only=True)
            ordinary = self.show('available', station='A')
            self.assertTrue(fast['ready'], f'{label}: fast not ready: {fast}')
            self.assertLessEqual(meter.count, 40,
                                 f'{label}: decoded {meter.count} raw revisions (>40)')
            self.assertEqual(fast['items'], ordinary, f'{label}: list mismatch')
            return fast, meter.count

        f_incident, n_incident = measured_cycle(
            'incident', lambda: self.do('incident', id='Q-BIG', batch='B1',
                                        evidence='parent trace', targets=['P']))
        self.assertNotIn('H', f_incident['ids'])
        self.assertIn(x_key, f_incident['ids'])
        self.assertLessEqual(n_incident, 40)

        f_review, n_review = measured_cycle(
            'review-clear-C', lambda: self.do('review', id='RC-BIG', incident='Q-BIG',
                                              item='C', observation='clear', outcome='clear'))
        self.assertIn('H', f_review['ids'])
        self.assertLessEqual(n_review, 40)

        f_reserve, n_reserve = measured_cycle(
            'transfer-reserve-X',
            lambda: self.do('transfer', id='T-BIG', origin='A', destination='B',
                            items=[x_key]))
        self.assertNotIn(x_key, f_reserve['ids'])
        self.assertIn('H', f_reserve['ids'])
        self.assertLessEqual(n_reserve, 40)

        f_cancel, n_cancel = measured_cycle(
            'cancel-transfer-X',
            lambda: self.do('cancel_transfer', transfer='T-BIG', station='A', items=[x_key]))
        self.assertIn(x_key, f_cancel['ids'])
        self.assertLessEqual(n_cancel, 40)

        # A no-change fast re-read is an exact snapshot hit: no entity revision
        # is decoded by the maintenance/read machinery.
        with RevisionDecodeMeter() as meter:
            hit = self.show('available', station='A', fast_only=True)
        self.assertTrue(hit['ready'])
        self.assertFalse(hit.get('refreshed'))
        self.assertLessEqual(meter.count, 2)

    # -- chosen retention policy: newest single list guarantees incoming ----
    def test_capacity_one_policy_guarantees_incoming_shift_confirmation(self):
        self.part('KEEP1')
        self.part('KEEP2')
        self.build_c_chain()
        self.show('available', station='A')  # build S0

        self.do('incident', id='Q-HAND', batch='B1', evidence='handoff quality event',
                targets=['P'])
        k_seq = self.db.view().seq
        k_list = [p['id'] for p in self.show('available', station='A')]
        self.assertNotIn('H', k_list)
        k_fast = self.show('available', station='A', fast_only=True)
        self.assertTrue(k_fast['ready'])
        self.assertEqual(k_fast['seq'], k_seq)
        self.assertEqual(k_fast['ids'], k_list)
        # K's complete list is the one directly returnable list at handoff.
        self.assertEqual(self._snapshot_seqs('A'), [k_seq])

        # C is re-released; the current list must contain H again.
        self.do('review', id='RC-HAND', incident='Q-HAND', item='C',
                observation='cleared', outcome='clear')
        l_seq = self.db.view().seq
        current_list = [p['id'] for p in self.show('available', station='A')]
        self.assertIn('H', current_list)

        # The mandated sequence: ordinary current read first, then fast
        # re-queries of K and current with no writes in between.
        fast_k = self.show('available', k_seq, station='A', fast_only=True)
        self.assertFalse(fast_k['ready'])
        self.assertTrue(fast_k['needs_query'])
        self.assertEqual(fast_k['reason'], 'historical_sequence_not_retained')
        self.assertNotIn('items', fast_k)  # never an empty-list masquerade

        fast_now = self.show('available', station='A', fast_only=True)
        self.assertTrue(fast_now['ready'])
        self.assertEqual(fast_now['seq'], l_seq)
        self.assertEqual(fast_now['ids'], current_list)
        self.assertIn('H', fast_now['ids'])  # incoming shift confirms H claimable

        # Chosen policy (newest capacity=1) guarantees the INCOMING shift's
        # immediate confirmation; the day shift's K reconciliation still works
        # exactly via the unchanged ordinary historical query.
        old_ordinary = [p['id'] for p in self.show('available', k_seq, station='A')]
        self.assertEqual(old_ordinary, k_list)
        self.assertNotIn('H', old_ordinary)
        self.assertEqual([p['id'] for p in self.show('available', station='A')], current_list)

        # Capacity accounting: exactly one directly returnable list row, and
        # the derived schema contains only relation metadata besides lists.
        self.assertEqual(self._snapshot_seqs('A'), [l_seq])
        self.assertEqual(self._table_names(),
                         {'journal', 'revisions', 'fast_snapshot', 'fast_meta',
                          'fast_lineage', 'fast_install', 'fast_promise'})
        index_names = {r[0] for r in self.db.db.execute(
            "SELECT name FROM sqlite_master WHERE type='index' AND name NOT LIKE 'sqlite_%'")}
        self.assertIn('fast_lineage_parent', index_names)
        self.assertIn('fast_install_host', index_names)

    def test_capacity_setting_retains_newest_n_lists(self):
        self.part('LOOSE')
        self.build_c_chain()
        self.show('available', station='A', capacity=2)
        self.do('incident', id='Q-CAP', batch='B1', evidence='e', targets=['P'])
        k_seq = self.db.view().seq
        k_list = [p['id'] for p in self.show('available', station='A', capacity=2)]
        self.assertNotIn('H', k_list)
        self.do('review', id='RC-CAP', incident='Q-CAP', item='C',
                observation='clear', outcome='clear')
        l_seq = self.db.view().seq
        l_list = [p['id'] for p in self.show('available', station='A', capacity=2)]
        self.assertIn('H', l_list)
        self.assertEqual(sorted(self._snapshot_seqs('A')), sorted([k_seq, l_seq]))

        fast_k = self.show('available', k_seq, station='A', fast_only=True)
        fast_l = self.show('available', station='A', fast_only=True)
        self.assertTrue(fast_k['ready'])
        self.assertEqual(fast_k['ids'], k_list)
        self.assertTrue(fast_l['ready'])
        self.assertEqual(fast_l['ids'], l_list)
        cap_row = self.db.db.execute(
            "SELECT value FROM fast_meta WHERE key='cap:A'").fetchone()
        self.assertEqual(int(cap_row[0]), 2)

    # -- upgrade from a database created by the baseline schema --------------
    def test_baseline_v2_database_upgrades_and_fast_path_builds(self):
        old_path = Path(tempfile.mkdtemp()) / 'old.db'
        raw = sqlite3.connect(old_path)
        for sql in (MIGRATIONS[0][0], MIGRATIONS[0][1], MIGRATIONS[1][0]):
            raw.execute(sql)
        raw.execute('PRAGMA user_version=2')
        now = '2026-01-01T00:00:00+00:00'
        raw.execute('INSERT INTO journal VALUES (1,?,?,?,?,?)',
                    ('req-station', 'station', '{}', now, 'null'))
        raw.execute('INSERT INTO revisions VALUES (?,?,?,?)',
                    ('station', 'A', 1, encode({'id': 'A'})))
        raw.execute('INSERT INTO journal VALUES (2,?,?,?,?,?)',
                    ('req-source', 'source', '{}', now, 'null'))
        raw.execute('INSERT INTO revisions VALUES (?,?,?,?)',
                    ('source', 'S', 2, encode({'id': 'S', 'model': 'M', 'owner': 'o'})))
        item = {'id': 'OLD-X', 'source': 'S', 'batch': 'B1', 'component': 'motor',
                'pair': None, 'station': 'A', 'location': 'r', 'state': 'stored',
                'parent': None, 'split_inspection': None, 'inspection': 'OLD-QC',
                'owner': 'o'}
        raw.execute('INSERT INTO journal VALUES (3,?,?,?,?,?)',
                    ('req-item', 'receive', '{}', now, 'null'))
        raw.execute('INSERT INTO revisions VALUES (?,?,?,?)',
                    ('item', 'OLD-X', 3, encode(item | {'inspection': None})))
        raw.execute('INSERT INTO revisions VALUES (?,?,?,?)',
                    ('inspection', 'OLD-QC', 4,
                     encode({'id': 'OLD-QC', 'item': 'OLD-X', 'outcome': 'pass',
                             'observation': 'ok', 'supersedes': None})))
        raw.execute('INSERT INTO journal VALUES (4,?,?,?,?,?)',
                    ('req-qc', 'inspect', '{}', now, 'null'))
        raw.execute('INSERT INTO revisions VALUES (?,?,?,?)',
                    ('item', 'OLD-X', 4, encode(item)))
        raw.commit()
        raw.close()

        with Store(old_path) as old_db:
            self.assertEqual(old_db.db.execute('PRAGMA user_version').fetchone()[0], 3)
            ordinary = query(old_db, 'available', {'station': 'A'})
            self.assertEqual([p['id'] for p in ordinary], ['OLD-X'])
            fast = query(old_db, 'available', {'station': 'A', 'fast_only': True})
            self.assertTrue(fast['ready'])
            self.assertEqual(fast['ids'], ['OLD-X'])
            self.assertEqual(fast['items'], ordinary)

    # -- atomic publication: a failed refresh leaves the old list readable --
    def test_failed_refresh_never_publishes_half_list(self):
        self.part('X')
        self.part('Y')
        self.show('available', station='A')  # base snapshot at S0 with X, Y
        self.do('transfer', id='T-FAIL', origin='A', destination='B', items=['X'])

        import depot.fastpath as fastpath
        original_dumps = fastpath._dumps

        def boom(_value):
            raise RuntimeError('injected publish failure')

        fastpath._dumps = boom
        try:
            with self.assertRaises(RuntimeError):
                self.show('available', station='A', fast_only=True)
        finally:
            fastpath._dumps = original_dumps

        # The failed transaction rolled back: only the old complete snapshot
        # remains, and the promise index change was not committed.
        rows = self.db.db.execute(
            'SELECT seq, payload FROM fast_snapshot WHERE station=? ORDER BY seq',
            ('A',)).fetchall()
        self.assertEqual(len(rows), 1)
        old_payload = json.loads(rows[0][1])
        self.assertEqual([p['id'] for p in old_payload['items']], ['X', 'Y'])
        self.assertIsNone(self.db.db.execute(
            "SELECT 1 FROM fast_promise WHERE item='X'").fetchone())

        # A fresh connection reading the retained sequence via its cutoff gets
        # the intact old snapshot (exact hit, no maintenance).
        with Store(self.path) as reopened:
            old_fast = query(reopened, 'available',
                             {'station': 'A', 'fast_only': True}, rows[0][0])
            self.assertTrue(old_fast['ready'])
            self.assertEqual(old_fast['ids'], ['X', 'Y'])
        recovered = self.show('available', station='A', fast_only=True)
        self.assertTrue(recovered['ready'])
        self.assertEqual(recovered['ids'], ['Y'])
        self.assertEqual(recovered['items'], self.show('available', station='A'))

    # -- helpers over derived tables ----------------------------------------
    def _snapshot_seqs(self, station):
        return [r[0] for r in self.db.db.execute(
            'SELECT seq FROM fast_snapshot WHERE station=? ORDER BY seq', (station,))]

    def _table_names(self):
        return {r[0] for r in self.db.db.execute(
            "SELECT name FROM sqlite_master WHERE type='table'")}


if __name__ == '__main__':
    unittest.main()
