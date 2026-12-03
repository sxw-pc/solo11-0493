"""Blind stocktake submission, evidence scopes and issue holds."""
from .repairs import installed_components
from .store import View, ids, require, text

CUSTODY = ('stored', 'repair', 'disputed')


def id_list(values, label):
    require(isinstance(values, list), f'expected a list of {label}')
    result = [text(value) for value in values]
    require(len(set(result)) == len(result), f'duplicate {label}')
    return result


def scopes(rows):
    """Group observations whose evidence can borrow from each other."""
    root = {row['id']: row['id'] for row in rows}

    def find(key):
        while root[key] != key:
            root[key] = root[root[key]]
            key = root[key]
        return key

    seen = {}
    for row in rows:
        for number in row['candidates']:
            if number in seen:
                root[find(row['id'])] = find(seen[number])
            else:
                seen[number] = row['id']
        if row['parent'] is not None:
            root[find(row['id'])] = find(row['parent'])
    groups = {}
    for row in rows:
        groups.setdefault(find(row['id']), []).append(row)
    return list(groups.values())


def explanations(rows, allowed, host_of):
    """Enumerate every simultaneous explanation of one evidence scope."""
    children = {}
    for row in rows:
        children.setdefault(row['parent'], []).append(row['id'])
    order = sorted(rows, key=lambda row: (len(allowed[row['id']]), row['id']))
    assign, used, result = {}, set(), []

    def fits(row, number):
        parent = row['parent']
        if parent is not None and parent in assign and host_of.get(number) != assign[parent]:
            return False
        return all(host_of.get(assign[child]) == number
                   for child in children.get(row['id'], ()) if child in assign)

    def walk(index):
        if index == len(order):
            result.append(dict(assign))
            return
        row = order[index]
        for number in allowed[row['id']]:
            if number in used or not fits(row, number):
                continue
            assign[row['id']] = number
            used.add(number)
            walk(index + 1)
            used.discard(number)
            del assign[row['id']]

    walk(0)
    return result


def stocktake(v, id, station, known, hosts, parts, observations):
    v.need('station', station)
    require(type(known) is int and 0 <= known < v.seq, 'unknown ledger sequence')
    hosts = id_list(hosts, 'hosts')
    parts = id_list(parts, 'parts')
    require(hosts or parts, 'nothing to count')
    require(not set(hosts).intersection(parts), 'item listed as both host and part')
    past = View(v.db, known)
    expected = set()
    for key in [*hosts, *parts]:
        part = past.get('item', key)
        require(part is not None and part['state'] in CUSTODY and part['station'] == station,
                f'not in local custody at count time: {key}')
        expected.add(key)
    for host in hosts:
        expected.update(part['id'] for part in installed_components(past, host))
    host_of = {part['id']: part['host'] for part in past.all('item') if part['state'] == 'installed'}
    require(isinstance(observations, list), 'observations must be a list')
    rows = []
    for raw in observations:
        require(isinstance(raw, dict) and {'id', 'candidates'} <= raw.keys()
                and raw.keys() <= {'id', 'candidates', 'parent'}, 'invalid observation')
        candidates = ids(raw['candidates'])
        for number in candidates:
            require(past.get('item', number) is not None, f'unknown candidate: {number}')
        parent = raw.get('parent')
        rows.append(dict(id=text(raw['id']), candidates=sorted(candidates),
                         parent=None if parent is None else text(parent)))
    require(len({row['id'] for row in rows}) == len(rows), 'duplicate observation')
    by_id = {row['id']: row for row in rows}
    for row in rows:
        require(row['parent'] is None or row['parent'] in by_id, 'unknown parent observation')
    for row in rows:
        node, trail = row, set()
        while node is not None:
            require(node['id'] not in trail, 'observation parent cycle')
            trail.add(node['id'])
            node = by_id.get(node['parent'])
    allowed = {row['id']: sorted(set(row['candidates']) & expected) for row in rows}
    conclusions = {number: 'missed' for number in expected}
    settled = []
    for group in scopes(rows):
        numbers = set().union(*(set(allowed[row['id']]) for row in group))
        found = explanations(group, allowed, host_of)
        if found:
            covered = [set(explanation.values()) for explanation in found]
            for number in numbers:
                hits = sum(number in sighted for sighted in covered)
                conclusions[number] = ('sighted' if hits == len(covered)
                                       else 'ambiguous' if hits else 'missed')
            status = 'settled'
        else:
            for number in numbers:
                conclusions[number] = 'conflict'
            status = 'conflict'
        settled.append(dict(observations=sorted(row['id'] for row in group),
                            status=status, numbers=sorted(numbers)))
    settled.sort(key=lambda scope: scope['observations'][0])
    return v.new('stocktake', id, station=station, known=known, seq=v.seq,
                 hosts=hosts, parts=parts, expected=sorted(expected), observations=rows,
                 scopes=settled, conclusions=conclusions)


def stocktake_holds(v):
    """Numbers whose latest submitted count did not confirm them sighted."""
    latest = {}
    for batch in v.all('stocktake'):
        for number, conclusion in batch['conclusions'].items():
            if number not in latest or latest[number][0] < batch['seq']:
                latest[number] = (batch['seq'], conclusion)
    return {number for number, (_, conclusion) in latest.items() if conclusion != 'sighted'}


def stocktake_status(v, id):
    batch = v.need('stocktake', id)
    return batch | dict(held=sorted(number for number, conclusion in batch['conclusions'].items()
                                    if conclusion != 'sighted'))
