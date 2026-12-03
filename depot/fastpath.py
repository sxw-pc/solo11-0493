"""Cross-process reusable fast path for :func:`depot.orders.available`.

The ordinary query recomputes the answer from the append-only business
revisions on every call.  This module persists complete per-station answer
snapshots keyed by the journal sequence they were computed at, together with
three small relation indexes that make incremental maintenance bounded:

* ``fast_lineage`` — direct split-parent edges (immutable once a split child
  is created); the transitive parent chain is walked with indexed lookups.
* ``fast_install`` — current installation edges (child item -> host item).
* ``fast_promise`` — current work-order/transfer reservation promises.

A ``fast_only`` read either returns an exact retained snapshot (it decodes no
business revision) or reports that the requested sequence needs the ordinary
query.  When the requested sequence is the current journal head and a retained
base snapshot exists, the module applies only the revisions written since the
base and re-evaluates the small affected closure with targeted ``View`` reads;
it never performs a site-wide rescan inside a fast-only call.  The one full
read is the initial build, triggered by an ordinary ``available`` query.

Every publish replaces a station's list(s) inside one ``BEGIN IMMEDIATE``
transaction, so another process can never observe a half-updated list.  The
retention policy is single and fixed: keep the newest ``capacity`` complete
snapshots per station (default one).  Relation indexes are metadata for
maintenance, not second list copies; with capacity one exactly one directly
returnable list row exists per station.
"""
import json

from .store import require

POLICY = 'newest-n'
DEFAULT_CAPACITY = 1
INDEX_WATERMARK = 'index_seq'
CAP_KEY = 'cap:{station}'

_SCHEMA = (
    '''CREATE TABLE IF NOT EXISTS fast_snapshot (station TEXT NOT NULL, seq INTEGER NOT NULL,
       payload TEXT NOT NULL, PRIMARY KEY (station, seq)) WITHOUT ROWID''',
    '''CREATE TABLE IF NOT EXISTS fast_meta (key TEXT PRIMARY KEY, value TEXT NOT NULL) WITHOUT ROWID''',
    '''CREATE TABLE IF NOT EXISTS fast_lineage (child TEXT PRIMARY KEY, parent TEXT NOT NULL) WITHOUT ROWID''',
    'CREATE INDEX IF NOT EXISTS fast_lineage_parent ON fast_lineage(parent)',
    '''CREATE TABLE IF NOT EXISTS fast_install (child TEXT PRIMARY KEY, host TEXT NOT NULL) WITHOUT ROWID''',
    'CREATE INDEX IF NOT EXISTS fast_install_host ON fast_install(host)',
    '''CREATE TABLE IF NOT EXISTS fast_promise (item TEXT PRIMARY KEY,
       owner_kind TEXT NOT NULL, owner_id TEXT NOT NULL) WITHOUT ROWID''',
)


def ensure_schema(db):
    for sql in _SCHEMA:
        db.execute(sql)


def _dumps(value):
    return json.dumps(value, sort_keys=True, ensure_ascii=False, allow_nan=False)


def _capacity(db, station, override=None):
    if override is not None:
        require(isinstance(override, int) and not isinstance(override, bool) and override >= 1,
                'fast capacity must be a positive integer')
        db.execute('INSERT INTO fast_meta(key, value) VALUES (?, ?) '
                   'ON CONFLICT(key) DO UPDATE SET value=excluded.value',
                   (CAP_KEY.format(station=station), str(override)))
        return override
    row = db.execute('SELECT value FROM fast_meta WHERE key=?',
                     (CAP_KEY.format(station=station),)).fetchone()
    return int(row[0]) if row else DEFAULT_CAPACITY


def _meta_get(db, key):
    row = db.execute('SELECT value FROM fast_meta WHERE key=?', (key,)).fetchone()
    return int(row[0]) if row else None


def _meta_set(db, key, value):
    db.execute('INSERT INTO fast_meta(key, value) VALUES (?, ?) '
               'ON CONFLICT(key) DO UPDATE SET value=excluded.value', (key, str(value)))


def _ready(station, seq, items, capacity, *, refreshed=False, snapshot_seq=None):
    return {
        'fast': True,
        'ready': True,
        'needs_query': False,
        'station': station,
        'seq': seq,
        'known': seq,
        'snapshot_seq': seq if snapshot_seq is None else snapshot_seq,
        'policy': POLICY,
        'capacity': capacity,
        'count': len(items),
        'ids': [part['id'] for part in items],
        'items': items,
        # Convenience aliases so shift terminals can read the list under the
        # same name as the ordinary query result.
        'list': items,
        'available': items,
        'refreshed': refreshed,
    }


def _not_ready(station, seq, reason, capacity):
    return {
        'fast': True,
        'ready': False,
        'needs_query': True,
        'station': station,
        'seq': seq,
        'known': seq,
        'policy': POLICY,
        'capacity': capacity,
        'reason': reason,
        'message': 'no reusable complete list for this sequence; run available without fast_only',
    }


class RecordCache:
    """Per-refresh cache of decoded entity revisions (fixed cutoff)."""

    def __init__(self, view):
        self.view = view
        self._records = {}

    def get(self, kind, key):
        if key is None:
            return None
        token = (kind, key)
        if token not in self._records:
            self._records[token] = self.view.get(kind, key)
        return self._records[token]


# ---------------------------------------------------------------------------
# Relation index maintenance
# ---------------------------------------------------------------------------

def _index_item(db, item):
    item_id = item['id']
    if item.get('state') == 'installed' and item.get('host'):
        db.execute('INSERT INTO fast_install(child, host) VALUES (?, ?) '
                   'ON CONFLICT(child) DO UPDATE SET host=excluded.host',
                   (item_id, item['host']))
    else:
        db.execute('DELETE FROM fast_install WHERE child=?', (item_id,))
    parent = item.get('parent')
    if parent:
        db.execute('INSERT INTO fast_lineage(child, parent) VALUES (?, ?) '
                   'ON CONFLICT(child) DO UPDATE SET parent=excluded.parent',
                   (item_id, parent))
    else:
        db.execute('DELETE FROM fast_lineage WHERE child=?', (item_id,))


def _index_order(db, order):
    for line in order.get('lines', {}).values():
        item_id = line.get('item')
        if not item_id:
            continue
        if line.get('state') == 'reserved':
            db.execute('INSERT INTO fast_promise(item, owner_kind, owner_id) VALUES (?, ?, ?) '
                       'ON CONFLICT(item) DO UPDATE SET owner_kind=excluded.owner_kind, '
                       'owner_id=excluded.owner_id', (item_id, 'order', order['id']))
        else:
            db.execute('DELETE FROM fast_promise WHERE item=? AND owner_kind=? AND owner_id=?',
                       (item_id, 'order', order['id']))


def _index_transfer(db, transfer):
    for item_id, line in transfer.get('lines', {}).items():
        if line.get('state') == 'requested':
            db.execute('INSERT INTO fast_promise(item, owner_kind, owner_id) VALUES (?, ?, ?) '
                       'ON CONFLICT(item) DO UPDATE SET owner_kind=excluded.owner_kind, '
                       'owner_id=excluded.owner_id', (item_id, 'transfer', transfer['id']))
        else:
            db.execute('DELETE FROM fast_promise WHERE item=? AND owner_kind=? AND owner_id=?',
                       (item_id, 'transfer', transfer['id']))


def _full_build_indexes(view):
    db = view.db
    db.execute('DELETE FROM fast_lineage')
    db.execute('DELETE FROM fast_install')
    db.execute('DELETE FROM fast_promise')
    for item in view.all('item'):
        _index_item(db, item)
    for order in view.all('order'):
        _index_order(db, order)
    for transfer in view.all('transfer'):
        _index_transfer(db, transfer)


def _delta_keys(db, after_seq, up_to_seq):
    return db.execute('SELECT DISTINCT kind, id FROM revisions '
                      'WHERE seq > ? AND seq <= ?', (after_seq, up_to_seq)).fetchall()


def _apply_delta_indexes(view, after_seq, up_to_seq, cache):
    db = view.db
    for row in _delta_keys(db, after_seq, up_to_seq):
        kind, entity_id = row['kind'], row['id']
        record = cache.get(kind, entity_id)
        if record is None:
            continue
        if kind == 'item':
            _index_item(db, record)
        elif kind == 'order':
            _index_order(db, record)
        elif kind == 'transfer':
            _index_transfer(db, record)


# ---------------------------------------------------------------------------
# Relation walks over derived indexes (no business revision decoding)
# ---------------------------------------------------------------------------

def _lineage_ancestors(db, item_id):
    ancestors = {item_id}
    current = item_id
    while current:
        row = db.execute('SELECT parent FROM fast_lineage WHERE child=?', (current,)).fetchone()
        if row is None:
            break
        current = row[0]
        if current in ancestors:  # defensive against a cycle
            break
        ancestors.add(current)
    return ancestors


def _lineage_descendants(db, ancestor):
    result = []
    frontier = [ancestor]
    seen = {ancestor}
    while frontier:
        current = frontier.pop()
        for row in db.execute('SELECT child FROM fast_lineage WHERE parent=?', (current,)):
            child = row[0]
            if child not in seen:
                seen.add(child)
                result.append(child)
                frontier.append(child)
    return result


def _install_ancestors(db, child):
    hosts = []
    current = child
    seen = set()
    while current and current not in seen:
        seen.add(current)
        row = db.execute('SELECT host FROM fast_install WHERE child=?', (current,)).fetchone()
        if row is None:
            break
        current = row[0]
        hosts.append(current)
    return hosts


def _install_descendants(db, host):
    result = []
    frontier = [host]
    seen = {host}
    while frontier:
        current = frontier.pop()
        for row in db.execute('SELECT child FROM fast_install WHERE host=?', (current,)):
            child = row[0]
            if child not in seen:
                seen.add(child)
                result.append(child)
                frontier.append(child)
    return result


# ---------------------------------------------------------------------------
# Targeted acceptance evaluation (semantics identical to intake.accepted and
# repairs.installed_components, but every business read is targeted/cached)
# ---------------------------------------------------------------------------

def _is_held(db, item_id, incidents):
    ancestors = _lineage_ancestors(db, item_id)
    for incident in incidents:
        targets = incident.get('targets', [])
        if any(target in ancestors for target in targets):
            review = incident.get('reviews', {}).get(item_id)
            if not review or review.get('outcome') != 'clear':
                return True
    return False


def _accepted_targeted(view, item, db, incidents, cache):
    inspection_id = item.get('inspection')
    if not inspection_id:
        return False
    inspection = cache.get('inspection', inspection_id)
    if inspection is None or inspection.get('outcome') != 'pass':
        return False
    return not _is_held(db, item['id'], incidents)


def _evaluate_candidate(view, item_id, station, db, incidents, cache):
    """Return (eligible, fresh_item_record) for one candidate at the cutoff."""
    item = cache.get('item', item_id)
    if item is None:
        return False, None
    if item.get('state') != 'stored' or item.get('station') != station:
        return False, item
    if db.execute('SELECT 1 FROM fast_promise WHERE item=?', (item_id,)).fetchone():
        return False, item
    if not _accepted_targeted(view, item, db, incidents, cache):
        return False, item
    for child_id in _install_descendants(db, item_id):
        child = cache.get('item', child_id)
        if child is None or not _accepted_targeted(view, child, db, incidents, cache):
            return False, item
    return True, item


def _candidate_ids(changed, db):
    candidates = set()
    for kind, entity_id, record in changed:
        if record is None:
            continue
        if kind == 'item':
            candidates.add(entity_id)
        elif kind == 'order':
            for line in record.get('lines', {}).values():
                if line.get('item'):
                    candidates.add(line['item'])
        elif kind == 'transfer':
            candidates.update(record.get('lines', {}).keys())
        elif kind == 'incident':
            affected = set(record.get('targets', []))
            for target in record.get('targets', []):
                affected.update(_lineage_descendants(db, target))
            for affected_id in affected:
                candidates.add(affected_id)
                candidates.update(_install_ancestors(db, affected_id))
            for reviewed_id in record.get('reviews', {}).keys():
                candidates.add(reviewed_id)
                candidates.update(_install_ancestors(db, reviewed_id))
        elif kind == 'review':
            item_id = record.get('item')
            if item_id:
                candidates.add(item_id)
                candidates.update(_install_ancestors(db, item_id))
        elif kind == 'inspection':
            item_id = record.get('item')
            if item_id:
                candidates.add(item_id)
                candidates.update(_install_ancestors(db, item_id))
    return candidates


# ---------------------------------------------------------------------------
# Snapshot persistence and retention
# ---------------------------------------------------------------------------

def _write_snapshot_locked(db, station, seq, items, capacity):
    db.execute('INSERT OR REPLACE INTO fast_snapshot(station, seq, payload) VALUES (?, ?, ?)',
               (station, seq, _dumps({'items': items})))
    rows = db.execute('SELECT seq FROM fast_snapshot WHERE station=? ORDER BY seq DESC',
                      (station,)).fetchall()
    for stale in [row[0] for row in rows[capacity:]]:
        db.execute('DELETE FROM fast_snapshot WHERE station=? AND seq=?', (station, stale))


def publish_current(view, station, items, capacity=None):
    """Publish an ordinary query's exact answer at the current journal head.

    Historical (``--known``) ordinary queries are pure reads and never replace
    the retained current list.  The ordinary answer has already been computed
    by the caller; a persistence error propagates like any store error.
    """
    db = view.db
    ensure_schema(db)
    head = db.execute('SELECT coalesce(max(seq), 0) FROM journal').fetchone()[0]
    if view.seq != head:
        return
    cap = _capacity(db, station, capacity)
    db.execute('BEGIN IMMEDIATE')
    try:
        watermark = _meta_get(db, INDEX_WATERMARK)
        cache = RecordCache(view)
        if watermark is None:
            _full_build_indexes(view)
            watermark = 0
        if watermark < view.seq:
            _apply_delta_indexes(view, watermark, view.seq, cache)
        _meta_set(db, INDEX_WATERMARK, view.seq)
        _write_snapshot_locked(db, station, view.seq, items, cap)
        db.commit()
    except BaseException:
        db.rollback()
        raise


def _refresh(view, station, target, base_seq, base_items, capacity):
    db = view.db
    cache = RecordCache(view)
    keys = _delta_keys(db, base_seq, target)
    changed = [(row['kind'], row['id'], cache.get(row['kind'], row['id'])) for row in keys]

    db.execute('BEGIN IMMEDIATE')
    try:
        existing = db.execute('SELECT payload FROM fast_snapshot WHERE station=? AND seq=?',
                              (station, target)).fetchone()
        if existing is not None:
            db.commit()
            return _ready(station, target, json.loads(existing[0])['items'], capacity)

        watermark = _meta_get(db, INDEX_WATERMARK)
        if watermark is None:
            # A base snapshot without indexes cannot happen through the public
            # paths; refuse rather than performing a full rescan here.
            db.rollback()
            return _not_ready(station, target, 'fast_path_not_built', capacity)
        if watermark < target:
            _apply_delta_indexes(view, watermark, target, cache)
            _meta_set(db, INDEX_WATERMARK, target)

        candidates = _candidate_ids(changed, db)
        incidents = view.all('incident')

        records = {part['id']: part for part in base_items}
        for candidate_id in sorted(candidates):
            eligible, record = _evaluate_candidate(view, candidate_id, station, db,
                                                   incidents, cache)
            if eligible:
                records[candidate_id] = record
            else:
                records.pop(candidate_id, None)

        items = [records[item_id] for item_id in sorted(records)]
        _write_snapshot_locked(db, station, target, items, capacity)
        db.commit()
    except BaseException:
        db.rollback()
        raise

    return _ready(station, target, items, capacity, refreshed=True)


def fast_available(view, station, capacity=None):
    """Return the fast-path envelope for ``available(station)`` at ``view.seq``."""
    view.need('station', station)
    db = view.db
    ensure_schema(db)
    cap = _capacity(db, station, capacity)

    exact = db.execute('SELECT payload FROM fast_snapshot WHERE station=? AND seq=?',
                       (station, view.seq)).fetchone()
    if exact is not None:
        items = json.loads(exact[0])['items']
        return _ready(station, view.seq, items, cap)

    head = db.execute('SELECT coalesce(max(seq), 0) FROM journal').fetchone()[0]
    if view.seq != head:
        return _not_ready(station, view.seq, 'historical_sequence_not_retained', cap)

    base = db.execute('SELECT seq, payload FROM fast_snapshot WHERE station=? AND seq<=? '
                      'ORDER BY seq DESC LIMIT 1', (station, view.seq)).fetchone()
    if base is None:
        return _not_ready(station, view.seq, 'fast_path_not_built', cap)

    base_items = json.loads(base['payload'])['items']
    return _refresh(view, station, view.seq, base['seq'], base_items, cap)
