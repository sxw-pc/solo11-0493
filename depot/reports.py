"""Staff views over a single journal cutoff."""
from .intake import accepted, holds
from .orders import available, reserved
from .repairs import installed_components, physical_host
from . import relay as relays
from .store import require


def inventory(v, station):
    v.need('station', station)
    promises = reserved(v)
    free = {row['id'] for row in available(v, station)}
    return dict(known=v.seq, station=station, physical=[
        part | dict(promise=promises.get(part['id']), available=part['id'] in free)
        for part in v.all('item') if part['station'] == station
        and part['state'] in ('stored', 'repair', 'disputed')],
        staged=[part for part in v.all('item') if part['station'] == station and part['state'] == 'loaded'],
        installed=[part | dict(custody_host=host['id']) for part in v.all('item')
                   if part['state'] == 'installed' and (host := physical_host(v, part))['station'] == station
                   and host['state'] in ('stored', 'repair', 'disputed', 'loaded')])


def work_status(v, order):
    record = v.need('order', order)
    deliveries = [d for d in v.all('delivery') if d['order'] == order]
    return dict(order=record, promises={key: line['item'] for key, line in record['lines'].items()
                                        if line['state'] == 'reserved'}, deliveries=deliveries,
                outstanding=[d for d in deliveries if d['state'] == 'loaned'],
                available=available(v, record['station']))


def transfer_status(v, transfer):
    record = v.need('transfer', transfer)
    steps = {'requested': 'load_or_cancel', 'loaded': 'dispatch', 'in_transit': 'sign_or_report_difference',
             'disputed': 'reconcile', 'lost': 'complete', 'cancelled': 'complete'}
    return record | dict(next_actions={
        key: ('complete' if accepted(v, v.need('item', key)) and
              all(accepted(v, child) for child in installed_components(v, key)) else 'review_quality')
        if line['state'] == 'received' else steps[line['state']]
        for key, line in record['lines'].items()})


def relay_status(v, relay):
    record = v.need('relay', relay)
    part = v.need('item', record['item'])
    stop = relays.active_stop(record)
    if stop is not None:
        action = 'relay_reinspect'
    elif record['state'] == 'delivered':
        action = 'complete'
    elif record['state'] == 'lost':
        action = 'complete'
    elif record['current'] is None:
        action = 'order_next_leg'
    else:
        legs = [leg for leg in record['legs'] if leg['transfer'] == record['current']]
        state = legs[0]['state'] if legs else None
        action = {'ordered': 'load_or_cancel', 'loaded': 'dispatch',
                  'in_transit': 'sign_or_report_difference', 'disputed': 'reconcile',
                  'cancelled': 'order_next_leg', 'signed': 'order_next_leg',
                  'lost': 'complete'}.get(state, 'none')
    receipts = [dict(leg=leg['transfer'], station=leg.get('receipt_station'),
                     acceptance=leg.get('acceptance'), sign_seq=leg.get('sign_seq'))
                for leg in record['legs'] if leg['state'] == 'signed']
    dispatches = [dict(leg=leg['transfer'], station=v.need('transfer', leg['transfer'])['origin'],
                       dispatch_seq=leg.get('dispatch_seq'))
                  for leg in record['legs'] if leg.get('dispatch_seq') is not None]
    cancelled = [dict(leg=leg['transfer'], station=v.need('transfer', leg['transfer'])['origin'],
                      from_station=leg['from'], to_station=leg['to'], cancel_seq=leg.get('cancel_seq'))
                 for leg in record['legs'] if leg['state'] == 'cancelled']
    return record | dict(position=relays.position(record),
                         next_station=relays.next_station(record),
                         promised=relays.promised(v, record, record['item']),
                         physically_held=bool(part['station']),
                         stopped=stop,
                         next_action=action,
                         receipts=receipts, dispatches=dispatches, cancelled=cancelled)


def shift(v, station):
    v.need('station', station)
    quality = []
    for part in v.all('item'):
        host = physical_host(v, part)
        if host['station'] != station or host['state'] not in ('stored', 'repair', 'loaded', 'disputed'):
            continue
        cases = holds(v, part)
        if cases or not accepted(v, part):
            quality.append(dict(item=part['id'], incidents=cases, inspection=part['inspection']))
    differences = [d for d in v.all('difference') if d['station'] == station and d['state'] == 'open']
    recalls = [r for r in v.all('recall') if r['station'] == station and r['state'] == 'open']
    incoming = [transfer_status(v, t['id']) for t in v.all('transfer') if t['destination'] == station
                and any(line['state'] in ('loaded', 'in_transit', 'disputed') for line in t['lines'].values())]
    relays = [relay_status(v, r['id']) for r in v.all('relay')
              if r['state'] == 'open' and r['item'] in
              {part['id'] for part in v.all('item') if part['station'] == station}]
    missing = [d for d in v.all('delivery') if d['station'] == station and d['state'] == 'loaned'
               and d.get('reported_missing_at')]
    return dict(station=station, known=v.seq, quality=quality, differences=differences, recalls=recalls,
                incoming=incoming, relays=relays, missing=missing)


def trace(v, kind, id):
    fields = {'source': 'source', 'parent': 'item', 'item': 'item', 'component': 'item', 'host': 'item',
              'returned_item': 'item', 'split_inspection': 'inspection', 'inspection': 'inspection',
              'incident': 'incident', 'delivery': 'delivery', 'order': 'order', 'repair': 'repair',
              'transfer': 'transfer', 'installation': 'installation', 'previous': 'installation',
              'review': 'review', 'approval': 'substitute', 'difference': 'difference',
              'supersedes': 'inspection', 'acceptance': 'inspection', 'relay': 'relay',
              'stop': 'inspection'}
    kinds = {'station', 'source', 'item', 'inspection', 'incident', 'review', 'recall', 'order',
             'delivery', 'substitute', 'transfer', 'difference', 'repair', 'installation', 'warranty',
             'relay'}
    require(kind in kinds, 'unknown record kind')
    pending = [(kind, id)]
    seen = set()
    records = []
    while pending:
        record_kind, key = pending.pop(0)
        if (record_kind, key) in seen:
            continue
        seen.add((record_kind, key))
        record = v.need(record_kind, key)
        records.append(dict(kind=record_kind, record=record, history=v.history(record_kind, key)))
        links = [(target, record[field]) for field, target in fields.items()
                 if isinstance(record.get(field), str) and not (field == 'component' and record_kind != 'installation')]
        if record_kind == 'item':
            links += [('incident', incident) for incident in holds(v, record)]
            links += [('installation', install['id']) for install in v.all('installation')
                      if key in (install['host'], install['component'])]
        if record_kind == 'incident':
            links += [('item', target) for target in record['targets']]
            links += [('review', review['id']) for review in record['reviews'].values()]
        if record_kind == 'repair':
            links += [('installation', install) for install in record['installations']]
        if record_kind == 'transfer':
            links += [('item', item) for item in record['lines']]
            links += [(target, line[field]) for line in record['lines'].values()
                      for field, target in fields.items() if isinstance(line.get(field), str)]
        if record_kind == 'relay':
            links += [('item', record['item'])]
            links += [('transfer', leg['transfer']) for leg in record['legs']]
            links += [('inspection', stop['inspection']) for stop in record.get('stops', [])]
            links += [('inspection', stop['reinspection']) for stop in record.get('stops', [])
                      if stop.get('reinspection')]
        if record_kind == 'order':
            links += [('delivery', d['id']) for d in v.all('delivery') if d['order'] == key]
            links += [('item', line['item']) for line in record['lines'].values() if line['item']]
        pending.extend(links)
    return dict(known=v.seq, records=records)
