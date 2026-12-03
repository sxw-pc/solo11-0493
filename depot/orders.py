"""Work orders, reservations, issue and returns."""
from .intake import accepted
from .service_life import evaluate_issue
from .store import ids, require, text


def reserved(v):
    result = {line['item']: order['id'] for order in v.all('order') for line in order['lines'].values()
              if line['state'] == 'reserved'}
    result.update({item: transfer['id'] for transfer in v.all('transfer')
                   for item, line in transfer['lines'].items() if line['state'] == 'requested'})
    return result


def usable(v, part, station):
    from .repairs import installed_components
    return (part['state'] == 'stored' and part['station'] == station and accepted(v, part)
            and all(accepted(v, child) for child in installed_components(v, part['id'])))


def available(v, station):
    v.need('station', station)
    promises = reserved(v)
    return [part for part in v.all('item') if part['id'] not in promises and usable(v, part, station)]


def compatible(v, item, line):
    return (v.need('source', item['source'])['model'] == line['model']
            and item['component'] == line['component'] and item['pair'] == line['pair'])


def order(v, id, station, lines):
    v.need('station', station)
    require(isinstance(lines, dict) and lines, 'order lines required')
    result = {}
    for key, spec in lines.items():
        text(key)
        require(isinstance(spec, dict) and {'model', 'component', 'mode'} <= spec.keys()
                and spec.keys() <= {'model', 'component', 'mode', 'pair', 'hours',
                                    'certification'}, 'invalid line')
        require(spec['mode'] in ('loan', 'consume'), 'invalid issue mode')
        pair = spec.get('pair')
        hours = spec.get('hours')
        if hours is not None:
            require(spec['mode'] == 'consume', 'running hours require a consumable line')
            require(isinstance(hours, int) and not isinstance(hours, bool) and hours > 0,
                    'hours must be a positive integer')
        certification = spec.get('certification', 'segment')
        require(certification in ('segment', 'joint'), 'invalid certification mode')
        result[key] = dict(model=text(spec['model']), component=text(spec['component']),
                           mode=spec['mode'], pair=None if pair is None else text(pair),
                           state='pending', item=None, hours=hours,
                           certification=certification)
    return v.new('order', id, station=station, state='open', lines=result)


def reserve(v, order, assignments):
    work = v.need('order', order)
    require(work['state'] in ('open', 'confirmed'), 'order is closed')
    require(isinstance(assignments, dict) and assignments, 'assignments required')
    ids(list(assignments.values()))
    promises = reserved(v)
    for key, item in assignments.items():
        line = work['lines'].get(key)
        require(line and line['state'] == 'pending', 'line cannot be reserved')
        part = v.need('item', item)
        require(item not in promises and usable(v, part, work['station']), 'item unavailable')
        require(compatible(v, part, line), 'incompatible item')
        line.update(state='reserved', item=item)
    return v.save('order', work)


def confirm(v, order):
    work = v.need('order', order)
    require(work['state'] == 'open', 'order cannot be confirmed')
    work['state'] = 'confirmed'
    return v.save('order', work)


def cancel(v, order, lines):
    work = v.need('order', order)
    require(work['state'] != 'closed', 'order is closed')
    for key in ids(lines):
        line = work['lines'].get(key)
        require(line and line['state'] in ('pending', 'reserved'), 'line cannot be cancelled')
        line['state'] = 'cancelled'
    return v.save('order', work)


def issue(v, order, station, lines):
    work = v.need('order', order)
    require(work['state'] == 'confirmed' and work['station'] == station, 'issue requires confirmed local order')
    issued, refused = {}, {}
    for key in ids(lines):
        line = work['lines'].get(key)
        require(line is not None, 'unknown order line')
        if line['state'] != 'reserved':
            refused[key] = line['state']
            continue
        part = v.need('item', line['item'])
        if not usable(v, part, station):
            refused[key] = 'unavailable'
            continue
        if line.get('hours') is not None:
            evidence = evaluate_issue(v, part['id'], line['hours'], line.get('certification', 'segment'))
            if not evidence['allowed']:
                refused[key] = dict(reason='service_life', evidence=evidence)
                continue
            if not evidence['components']:
                evidence = None
        else:
            evidence = None
        state = 'loaned' if line['mode'] == 'loan' else 'consumed'
        delivery = v.new('delivery', f'{v.seq}:{key}', order=order, line=key, item=part['id'],
                         station=station, state=state, service_life=evidence)
        line.update(state=state, delivery=delivery['id'])
        part.update(state=state, location=None)
        v.save('item', part)
        issued[key] = delivery
    v.save('order', work)
    return dict(issued=issued, refused=refused)


def approve_substitute(v, id, order, line, item, reason):
    work = v.need('order', order)
    spec = work['lines'].get(line)
    require(spec and spec['state'] == 'loaned', 'line has no outstanding loan')
    part = v.need('item', item)
    require(item != spec['item'] and compatible(v, part, spec), 'invalid substitute')
    return v.new('substitute', id, order=order, line=line, item=item, reason=text(reason), used=False)


def return_items(v, order, station, location, received, missing=None):
    v.need('station', station)
    text(location)
    work = v.need('order', order)
    require(work['state'] == 'confirmed', 'order must be confirmed')
    require(isinstance(received, dict), 'received must be an object')
    missing = [] if missing is None or missing == [] else ids(missing)
    require((received or missing) and not set(received).intersection(missing), 'invalid return lines')
    for key in [*received, *missing]:
        require(work['lines'].get(key, {}).get('state') == 'loaned', 'line has no outstanding loan')
    for key in missing:
        line = work['lines'][key]
        delivery = v.need('delivery', line['delivery'])
        delivery['reported_missing_at'] = station
        v.save('delivery', delivery)
    for key, details in received.items():
        require(isinstance(details, dict) and 'disposition' in details
                and details.keys() <= {'disposition', 'approval'}, 'invalid return detail')
        disposition = details['disposition']
        require(disposition in ('stored', 'repair'), 'invalid return disposition')
        line = work['lines'][key]
        delivery = v.need('delivery', line['delivery'])
        part = v.need('item', line['item'])
        approval = details.get('approval')
        if approval is not None:
            record = v.need('substitute', approval)
            require((record['order'], record['line'], record['used']) == (order, key, False), 'wrong approval')
            substitute = v.need('item', record['item'])
            require(substitute['state'] == 'stored' and substitute['station'] == station
                    and substitute['id'] not in reserved(v), 'substitute unavailable locally')
            part.update(state='replaced_debt')
            v.save('item', part)
            part = substitute
            record['used'] = True
            v.save('substitute', record)
        else:
            require(part['state'] == 'loaned', 'original item not outstanding')
            for recall in v.all('recall'):
                if recall['delivery'] == delivery['id'] and recall['state'] == 'open':
                    recall.update(station=station)
                    v.save('recall', recall)
        part.update(state=disposition, station=station, location=location, inspection=None)
        v.save('item', part)
        line['state'] = 'returned'
        delivery.update(state='returned_replacement' if approval else 'returned', return_station=station,
                        returned_item=part['id'], disposition=disposition, approval=approval)
        v.save('delivery', delivery)
    return v.save('order', work)


def close(v, order):
    work = v.need('order', order)
    require(work['state'] == 'confirmed' and all(line['state'] in ('returned', 'consumed', 'cancelled')
            for line in work['lines'].values()), 'unfulfilled lines or outstanding loans')
    work['state'] = 'closed'
    return v.save('order', work)
