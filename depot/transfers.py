"""Transfers with line-level receipts, shortages and disposition."""
from .intake import accepted
from .orders import reserved, usable
from .store import ids, require, text


def transfer(v, id, origin, destination, items):
    v.need('station', origin)
    v.need('station', destination)
    require(origin != destination, 'transfer requires different stations')
    promises = reserved(v)
    lines = {}
    for key in ids(items):
        require(key not in promises and usable(v, v.need('item', key), origin), 'item unavailable')
        lines[key] = dict(state='requested', request_seq=v.seq)
    return v.new('transfer', id, origin=origin, destination=destination, lines=lines)


def line_at(record, key, allowed):
    line = record['lines'].get(key)
    require(line and line['state'] in allowed, f'invalid transfer transition for {key}')
    return line


def load(v, transfer, station, items):
    record = v.need('transfer', transfer)
    require(record['origin'] == station, 'wrong loading station')
    for key in ids(items):
        line = line_at(record, key, ('requested',))
        part = v.need('item', key)
        require(usable(v, part, station), 'item unavailable for loading')
        line.update(state='loaded', load_seq=v.seq, origin_location=part['location'])
        part.update(state='loaded', location=None)
        v.save('item', part)
    return v.save('transfer', record)


def dispatch(v, transfer, station, items):
    record = v.need('transfer', transfer)
    require(record['origin'] == station, 'wrong dispatch station')
    for key in ids(items):
        line_at(record, key, ('loaded',)).update(state='in_transit', dispatch_seq=v.seq)
        part = v.need('item', key)
        part.update(state='in_transit', station=None)
        v.save('item', part)
    return v.save('transfer', record)


def withdraw_acceptance(v, id, transfer, station, item, observation):
    record = v.need('transfer', transfer)
    require(record['origin'] == station, 'wrong acceptance authority')
    line_at(record, item, ('loaded', 'in_transit', 'disputed'))
    part = v.need('item', item)
    inspection = v.new('inspection', id, item=item, outcome='withdrawn', observation=text(observation),
                       supersedes=part['inspection'], transfer=transfer)
    part['inspection'] = id
    v.save('item', part)
    return inspection


def sign(v, transfer, station, location, items):
    record = v.need('transfer', transfer)
    require(record['destination'] == station, 'wrong receiving station')
    text(location)
    for key in ids(items):
        line = line_at(record, key, ('in_transit', 'disputed'))
        part = v.need('item', key)
        part.update(state='stored', station=station, location=location)
        v.save('item', part)
        line.update(state='received', sign_seq=v.seq, location=location,
                    acceptance=part['inspection'], allocatable_on_receipt=usable(v, part, station))
        if line.get('difference'):
            diff = v.need('difference', line['difference'])
            diff.update(state='resolved', resolution='received', resolution_seq=v.seq)
            v.save('difference', diff)
    return v.save('transfer', record)


def difference(v, id, transfer, station, item, observation):
    record = v.need('transfer', transfer)
    require(record['destination'] == station, 'wrong reporting station')
    line = line_at(record, item, ('in_transit', 'received'))
    if line['state'] == 'received':
        part = v.need('item', item)
        require(part['state'] == 'stored' and part['station'] == station and item not in reserved(v),
                'received item is no longer freely held')
        part['state'] = 'disputed'
        v.save('item', part)
    diff = v.new('difference', id, transfer=transfer, item=item, station=station,
                 observation=text(observation), state='open', resolution=None,
                 physical_receipt=line['state'] == 'received')
    line.update(state='disputed', difference=id)
    v.save('transfer', record)
    return diff


def resolve_difference(v, id, station, outcome, observation, location=None):
    diff = v.need('difference', id)
    require(diff['state'] == 'open' and diff['station'] == station, 'not an open local difference')
    record = v.need('transfer', diff['transfer'])
    line = line_at(record, diff['item'], ('disputed',))
    part = v.need('item', diff['item'])
    require(outcome in ('received', 'lost'), 'invalid difference outcome')
    if outcome == 'received':
        part.update(state='stored', station=station, location=text(location))
        line.update(state='received', sign_seq=v.seq, location=location,
                    acceptance=part['inspection'], allocatable_on_receipt=usable(v, part, station))
    else:
        part.update(state='lost', station=None, location=None)
        line['state'] = 'lost'
    v.save('item', part)
    v.save('transfer', record)
    diff.update(state='resolved', resolution=outcome, resolution_seq=v.seq,
                resolution_observation=text(observation))
    return v.save('difference', diff)


def cancel_transfer(v, transfer, station, items):
    record = v.need('transfer', transfer)
    require(record['origin'] == station, 'wrong cancellation station')
    for key in ids(items):
        line_at(record, key, ('requested',)).update(state='cancelled')
    return v.save('transfer', record)
