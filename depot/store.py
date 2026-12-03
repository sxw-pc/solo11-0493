"""SQLite command journal and historical entity revisions."""
import json
import sqlite3
from datetime import date, datetime, timezone


class Rule(ValueError):
    pass


def require(condition, message):
    if not condition:
        raise Rule(message)


def text(value):
    require(isinstance(value, str) and bool(value.strip()), 'expected nonempty text')
    return value


def day(value):
    text(value)
    require(date.fromisoformat(value).isoformat() == value, 'expected YYYY-MM-DD')
    return value


def ids(values):
    require(isinstance(values, list) and values, 'expected a nonempty list of IDs')
    result = [text(value) for value in values]
    require(len(set(result)) == len(result), 'duplicate IDs')
    return result


def encode(value):
    return json.dumps(value, sort_keys=True, ensure_ascii=False, allow_nan=False)


MIGRATIONS = (
    (
        '''CREATE TABLE journal (seq INTEGER PRIMARY KEY, request TEXT UNIQUE NOT NULL,
           action TEXT NOT NULL, arguments TEXT NOT NULL, recorded TEXT NOT NULL, result TEXT NOT NULL)''',
        '''CREATE TABLE revisions (kind TEXT NOT NULL, id TEXT NOT NULL, seq INTEGER NOT NULL
           REFERENCES journal(seq), data TEXT NOT NULL, PRIMARY KEY(kind,id,seq))''',
    ),
    ('CREATE INDEX revisions_by_event ON revisions(seq)',),
    (
        # Cross-process reusable fast path for orders.available: one complete
        # answer snapshot per (station, journal sequence), plus small relation
        # indexes used by incremental maintenance.  Derived data is
        # replaceable and never replaces the business revisions.
        '''CREATE TABLE fast_snapshot (station TEXT NOT NULL, seq INTEGER NOT NULL,
           payload TEXT NOT NULL, PRIMARY KEY (station, seq)) WITHOUT ROWID''',
        '''CREATE TABLE fast_meta (key TEXT PRIMARY KEY, value TEXT NOT NULL) WITHOUT ROWID''',
        '''CREATE TABLE fast_lineage (child TEXT PRIMARY KEY, parent TEXT NOT NULL) WITHOUT ROWID''',
        'CREATE INDEX fast_lineage_parent ON fast_lineage(parent)',
        '''CREATE TABLE fast_install (child TEXT PRIMARY KEY, host TEXT NOT NULL) WITHOUT ROWID''',
        'CREATE INDEX fast_install_host ON fast_install(host)',
        '''CREATE TABLE fast_promise (item TEXT PRIMARY KEY,
           owner_kind TEXT NOT NULL, owner_id TEXT NOT NULL) WITHOUT ROWID''',
    ),
)


class Store:
    def __init__(self, path):
        self.db = sqlite3.connect(path, timeout=15, isolation_level=None)
        self.db.row_factory = sqlite3.Row
        self.db.execute('PRAGMA foreign_keys=ON')
        try:
            self.db.execute('BEGIN IMMEDIATE')
            version = self.db.execute('PRAGMA user_version').fetchone()[0]
            require(version <= len(MIGRATIONS), 'database schema is newer than this application')
            for number, migration in enumerate(MIGRATIONS[version:], version + 1):
                for sql in migration:
                    self.db.execute(sql)
                self.db.execute(f'PRAGMA user_version={number}')
            self.db.commit()
        except BaseException:
            self.db.close()
            raise

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.db.close()

    def execute(self, action, request, arguments, handler):
        text(request)
        payload = encode(arguments)
        self.db.execute('BEGIN IMMEDIATE')
        try:
            previous = self.db.execute('SELECT * FROM journal WHERE request=?', (request,)).fetchone()
            if previous:
                require((previous['action'], previous['arguments']) == (action, payload),
                        'request ID already used with different input')
                result = json.loads(previous['result'])
            else:
                recorded = datetime.now(timezone.utc).isoformat(timespec='microseconds')
                seq = self.db.execute('INSERT INTO journal VALUES (NULL,?,?,?,?,?)',
                                      (request, action, payload, recorded, 'null')).lastrowid
                result = handler(View(self.db, seq), **arguments)
                self.db.execute('UPDATE journal SET result=? WHERE seq=?', (encode(result), seq))
            self.db.commit()
            return result
        except BaseException:
            self.db.rollback()
            raise

    def view(self, known=None):
        if known is None:
            seq = self.db.execute('SELECT coalesce(max(seq),0) FROM journal').fetchone()[0]
        elif type(known) is int:
            require(known >= 0, 'negative journal sequence')
            seq = self.db.execute('SELECT coalesce(max(seq),0) FROM journal WHERE seq<=?',
                                  (known,)).fetchone()[0]
        else:
            text(known)
            if len(known) == 10:
                cutoff = day(known) + 'T23:59:59.999999+00:00'
            else:
                instant = datetime.fromisoformat(known)
                require(instant.tzinfo is not None, 'timestamp must include timezone')
                cutoff = instant.astimezone(timezone.utc).isoformat(timespec='microseconds')
            seq = self.db.execute('SELECT coalesce(max(seq),0) FROM journal WHERE recorded<=?',
                                  (cutoff,)).fetchone()[0]
        return View(self.db, seq)


class View:
    def __init__(self, db, seq):
        self.db, self.seq = db, seq

    def get(self, kind, key, default=None):
        row = self.db.execute('''SELECT data FROM revisions WHERE kind=? AND id=? AND seq<=?
                                ORDER BY seq DESC LIMIT 1''', (kind, text(key), self.seq)).fetchone()
        return json.loads(row[0]) if row else default

    def need(self, kind, key):
        value = self.get(kind, key)
        require(value is not None, f'unknown {kind}: {key}')
        return value

    def all(self, kind):
        rows = self.db.execute('''SELECT r.data FROM revisions r JOIN
            (SELECT id,max(seq) AS seq FROM revisions WHERE kind=? AND seq<=? GROUP BY id) latest
            ON r.id=latest.id AND r.seq=latest.seq WHERE r.kind=? ORDER BY r.id''', (kind,self.seq,kind))
        return [json.loads(row[0]) for row in rows]

    def save(self, kind, value):
        self.db.execute('INSERT OR REPLACE INTO revisions VALUES (?,?,?,?)',
                        (kind, text(value['id']), self.seq, encode(value)))
        return value

    def new(self, kind, key, **fields):
        require(self.get(kind, key) is None, f'{kind} ID already exists: {key}')
        return self.save(kind, dict(id=key, **fields))

    def history(self, kind, key):
        self.need(kind, key)
        rows = self.db.execute('''SELECT j.* FROM journal j JOIN revisions r ON j.seq=r.seq
            WHERE r.kind=? AND r.id=? AND j.seq<=? ORDER BY j.seq''', (kind,key,self.seq))
        return [dict(row) | {'arguments': json.loads(row['arguments']),
                             'result': json.loads(row['result'])} for row in rows]
