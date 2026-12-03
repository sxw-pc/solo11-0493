"""Repair custody, component installations and effective warranty dates."""
from .store import day, require, text


def installed_components(v, item):
    """Find the currently installed descendants of an item."""
    result = []
    for part in v.all('item'):
        if part['state'] == 'installed' and part['host'] == item:
            result.append(part)
            result.extend(installed_components(v, part['id']))
    return result


def physical_host(v, part):
    while part['state'] == 'installed':
        part = v.need('item', part['host'])
    return part


def begin_repair(v, id, item, station, responsible, observation):
    from .orders import reserved
    v.need('station', responsible)
    part = v.need('item', item)
    require(part['state'] in ('stored', 'repair') and part['station'] == station
            and item not in reserved(v), 'repair requires unreserved local custody')
    require(not any(r['state'] == 'open' and r['item'] == item for r in v.all('repair')),
            'repair already open')
    part.update(state='repair', inspection=None)
    v.save('item', part)
    return v.new('repair', id, item=item, station=station, responsible=responsible,
                 observation=text(observation), state='open', installations=[])


def install(v, id, repair, slot, component, effective, supply):
    from .orders import reserved, usable
    work = v.need('repair', repair)
    require(work['state'] == 'open', 'repair is closed')
    slot = text(slot)
    effective = day(effective)
    host = v.need('item', work['item'])
    part = v.need('item', component)
    require(component != host['id'] and component not in reserved(v)
            and usable(v, part, work['station']), 'replacement unavailable')
    require(supply in ('recovered', 'stock'), 'invalid supply')
    if supply == 'recovered':
        require(part['owner'] == host['owner'], 'recovered material must have the same owner')
    previous = [r for r in v.all('installation') if r['host'] == host['id'] and r['slot'] == slot]
    previous.sort(key=lambda r: r['effective'])
    if previous:
        old = previous[-1]
        require(effective > old['effective'], 'installation dates must advance within slot')
        removed = v.need('item', old['component'])
        if removed['state'] == 'installed' and removed['host'] == host['id']:
            # Normal replacement: the incumbent comes back to local repair custody.
            removed.update(state='repair', host=None, station=work['station'],
                           location=host['location'], inspection=None)
            v.save('item', removed)
        else:
            # The slot was already opened by a disposal handover: the old numbered
            # component is a retained, independently custodied item (possibly already
            # re-inspected or fitted elsewhere).  The emptied slot must not take that
            # component through the replacement flow again; the old installation record
            # remains as the traceable proof of the original fitting.
            require(bool(old.get('detached_by'))
                    and removed['state'] in ('stored', 'repair')
                    and removed.get('host') is None,
                    'previous component mismatch')
    record = v.new('installation', id, repair=repair, host=host['id'], slot=slot, component=component,
                   source=part['source'], supply=supply, effective=effective, responsible=work['responsible'],
                   previous=previous[-1]['id'] if previous else None)
    part.update(state='installed', host=host['id'], station=None, location=None)
    v.save('item', part)
    work['installations'].append(id)
    v.save('repair', work)
    return record


def correct_installation(v, id, effective, responsible, reason):
    record = v.need('installation', id)
    v.need('station', responsible)
    effective = day(effective)
    for other in v.all('installation'):
        if other['id'] == id or (other['host'], other['slot']) != (record['host'], record['slot']):
            continue
        require((other['effective'] < record['effective'] and other['effective'] < effective)
                or (other['effective'] > record['effective'] and other['effective'] > effective),
                'effective date would reorder physical replacements')
    record.update(effective=effective, responsible=responsible, correction=text(reason))
    return v.save('installation', record)


def finish_repair(v, repair, inspection):
    from .orders import usable
    work = v.need('repair', repair)
    part = v.need('item', work['item'])
    require(work['state'] == 'open' and part['state'] == 'repair' and part['inspection'] == inspection,
            'repair requires current inspection')
    part['state'] = 'stored'
    require(usable(v, part, work['station']), 'repair has no accepted release inspection')
    work.update(state='finished', inspection=inspection)
    v.save('item', part)
    return v.save('repair', work)


def warranty(v, id, item, station, start, end, installation=None):
    v.need('item', item)
    v.need('station', station)
    require(day(start) <= day(end), 'invalid warranty interval')
    if installation is not None:
        record = v.need('installation', installation)
        require(item == record['component'] and end >= record['effective'], 'warranty installation mismatch')
    return v.new('warranty', id, item=item, station=station, start=start, end=end,
                 installation=installation, correction=None)


def correct_warranty(v, id, station, start, end, reason):
    record = v.need('warranty', id)
    v.need('station', station)
    require(day(start) <= day(end), 'invalid warranty interval')
    record.update(station=station, start=start, end=end, correction=text(reason))
    return v.save('warranty', record)


def responsibility(v, item, effective):
    v.need('item', item)
    effective = day(effective)
    slots = {}
    for record in v.all('installation'):
        key = (record['host'], record['slot'])
        if record['effective'] <= effective:
            if key not in slots or slots[key]['effective'] < record['effective']:
                slots[key] = record
    installations = {slot: record for (host, slot), record in slots.items() if host == item}
    fitted_to = [r for r in slots.values() if r['component'] == item]
    active = {record['id'] for record in [*installations.values(), *fitted_to]}
    covered_items = {item} | {record['component'] for record in installations.values()}
    warranties = [w for w in v.all('warranty') if w['start'] <= effective <= w['end']
                  and ((w['installation'] is None and w['item'] in covered_items)
                       or w['installation'] in active)]
    return dict(item=item, effective=effective, known=v.seq, installations=installations,
                fitted_to=fitted_to, warranties=warranties)
