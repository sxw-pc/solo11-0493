"""Provenance, physical custody and quality evidence."""
from .store import ids, require, text


def station(v, id):
    return v.new('station', id)


def source(v, id, model, owner):
    return v.new('source', id, model=text(model), owner=text(owner))


def receive(v, id, source, batch, component, station, location, pair=None):
    v.need('source', source)
    v.need('station', station)
    return v.new('item', id, source=source, batch=text(batch), component=text(component),
                 pair=None if pair is None else text(pair), station=station, location=text(location),
                 state='stored', parent=None, split_inspection=None, inspection=None,
                 owner=v.need('source', source)['owner'])


def lineage(v, item):
    chain = [item]
    while chain[-1]['parent'] is not None:
        chain.append(v.need('item', chain[-1]['parent']))
    return chain


def applies(v, incident, item):
    return any(node['id'] in incident['targets'] for node in lineage(v, item))


def holds(v, item):
    return [q['id'] for q in v.all('incident') if applies(v, q, item)
            and q['reviews'].get(item['id'], {}).get('outcome') != 'clear']


def accepted(v, item):
    record = item['inspection']
    return (record is not None and v.need('inspection', record)['outcome'] == 'pass'
            and not holds(v, item))


def inspect(v, id, item, outcome, observation):
    part = v.need('item', item)
    require(part['state'] in ('stored', 'repair'), 'inspection requires local custody')
    require(outcome in ('pass', 'fail', 'withdrawn'), 'invalid inspection outcome')
    record = v.new('inspection', id, item=item, outcome=outcome, observation=text(observation),
                   supersedes=part['inspection'])
    part['inspection'] = id
    v.save('item', part)
    return record


def locate(v, item, station, location):
    from .exchange import controlled
    part = v.need('item', item)
    require(not controlled(v, item), 'custody of this item is governed by an open exchange')
    require(part['station'] == station and part['state'] in ('stored', 'repair'), 'item not in local custody')
    part['location'] = text(location)
    return v.save('item', part)


def split(v, item, inspection, children):
    part = v.need('item', item)
    require(part['state'] == 'stored' and part['inspection'] == inspection and accepted(v, part),
            'split requires current accepted inspection and local stock')
    from .orders import reserved
    require(item not in reserved(v), 'item is reserved')
    require(isinstance(children, list) and children, 'children required')
    result = []
    for child in children:
        require(isinstance(child, dict) and {'id', 'component'} <= child.keys()
                and child.keys() <= {'id', 'component', 'pair'}, 'invalid child')
        key = text(child['id'])
        pair = child.get('pair')
        data = part | dict(component=text(child['component']), pair=None if pair is None else text(pair),
                           parent=item, split_inspection=inspection, inspection=None)
        del data['id']
        result.append(v.new('item', key, **data))
    part['state'] = 'split'
    v.save('item', part)
    return result


def incident(v, id, batch, evidence, targets):
    targets = ids(targets)
    for key in targets:
        require(v.need('item', key)['batch'] == batch, 'target outside batch')
    record = v.new('incident', id, batch=batch, evidence=text(evidence), targets=targets, reviews={})
    from .repairs import installed_components
    for delivery in v.all('delivery'):
        if delivery['state'] not in ('loaned', 'consumed', 'returned_replacement'):
            continue
        part = v.need('item', delivery['item'])
        affected = [part] + installed_components(v, part['id'])
        for candidate in affected:
            if applies(v, record, candidate):
                v.new('recall', f'{v.seq}:{delivery["id"]}:{candidate["id"]}', incident=id,
                      item=candidate['id'], delivery=delivery['id'], order=delivery['order'],
                      station=delivery['station'], state='open', resolution=None)
    return record


def review(v, id, incident, item, observation, outcome):
    case = v.need('incident', incident)
    part = v.need('item', item)
    require(applies(v, case, part), 'item outside evidence scope')
    require(part['state'] in ('stored', 'repair', 'installed'), 'reinspection requires physical custody')
    if part['state'] == 'installed':
        from .repairs import physical_host
        require(physical_host(v, part)['state'] in ('stored', 'repair'), 'host is outside depot custody')
    require(outcome in ('clear', 'hold'), 'invalid review outcome')
    record = v.new('review', id, incident=incident, item=item, observation=text(observation), outcome=outcome)
    case['reviews'][item] = record
    v.save('incident', case)
    return record


def resolve_recall(v, id, station, resolution, review=None):
    recall = v.need('recall', id)
    require(recall['state'] == 'open' and recall['station'] == station, 'not an open recall at this station')
    if review is not None:
        record = v.need('review', review)
        case = v.need('incident', recall['incident'])
        require(record['incident'] == recall['incident'] and record['item'] == recall['item']
                and record['outcome'] == 'clear' and case['reviews'].get(recall['item']) == record,
                'recall requires current matching clearance')
    else:
        part = v.need('item', recall['item'])
        from .repairs import physical_host
        host = physical_host(v, part)
        require(host['state'] in ('stored', 'repair') and host['station'] == station,
                'recover item at the responsible station or supply matching clearance')
    recall.update(state='resolved', resolution=text(resolution), review=review)
    return v.save('recall', recall)
