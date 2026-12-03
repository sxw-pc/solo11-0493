"""Relay waybills: one physical item carried over several transfer legs.

A relay registers the complete routes it may use and the stations allowed to
perform a relay re-inspection. Individual legs are still ordinary transfer
records handled by :mod:`depot.transfers`; a leg is bound to the relay through
the optional ``relay`` argument of the transfer command.

Only the item itself is promised by a relay. The promise survives a leg's
receipt at an intermediate station -- and also survives cancellation of a
not-yet-loaded next leg -- until the final leg is actually signed for.
"""
from .store import ids, require, text

DIRECT_WORDS = ('current', 'direct', 'now', 'same_shift', 'current_shift')
WAIT_WORDS = ('next', 'next_shift', 'later', 'wait')


def _one(value, label='item'):
    if isinstance(value, list):
        require(len(value) == 1, f'{label} requires exactly one ID')
        value = value[0]
    return text(value)


def _direct(spec):
    for key in ('direct', 'current', 'same_shift', 'immediate'):
        if key in spec:
            return bool(spec[key])
    vehicle = spec.get('vehicle', spec.get('departure', spec.get('schedule')))
    if isinstance(vehicle, str):
        word = vehicle.strip().lower().replace('-', '_').replace(' ', '_')
        if word in DIRECT_WORDS:
            return True
        if word in WAIT_WORDS:
            return False
    if isinstance(spec.get('wait'), bool):
        return not spec['wait']
    return False


def _stations(spec, origin, destination):
    for key in ('stations', 'path', 'stops', 'via'):
        raw = spec.get(key)
        if raw is not None:
            break
    else:
        raw = spec if isinstance(spec, list) else None
    require(isinstance(raw, list) and raw, 'route stations required')
    stations = [text(value) for value in raw]
    require(len(stations) >= 2, 'a route needs an origin and a destination')
    require(len(set(stations)) == len(stations), 'duplicate station in route')
    require(stations[0] == origin and stations[-1] == destination, 'route endpoints must match waybill')
    return stations


def _normalize_routes(routes, origin, destination):
    if isinstance(routes, dict) and 'routes' in routes:
        routes = routes['routes']
    rows = []
    if isinstance(routes, dict):
        require(bool(routes), 'routes required')
        for key, spec in routes.items():
            if isinstance(spec, list):
                spec = {'stations': spec}
            require(isinstance(spec, dict), 'invalid route')
            rows.append((text(key), spec))
    elif isinstance(routes, list):
        require(bool(routes), 'routes required')
        for spec in routes:
            if isinstance(spec, list):
                spec = {'stations': spec}
            require(isinstance(spec, dict), 'invalid route')
            key = spec.get('id')
            rows.append((None if key is None else text(key), spec))
    else:
        raise ValueError('invalid routes')
    result = {}
    for key, spec in rows:
        stations = _stations(spec, origin, destination)
        key = key or '>'.join(stations)
        require(key not in result, 'duplicate route')
        result[key] = dict(stations=stations, direct=_direct(spec))
    return result


def _coverage(route, reinspect):
    middle = route['stations'][1:-1]
    return all(station in reinspect for station in middle)


def _recommend(routes, reinspect, requested):
    options = [dict(id=key, stations=spec['stations'], direct=spec['direct'],
                    reinspection_coverage=_coverage(spec, reinspect))
               for key, spec in routes.items()]
    if requested is not None:
        require(requested in routes, 'unknown route')
        return requested, dict(route=requested, reason='requested', considered=options)
    # Prefer a route whose intermediate stations are all authorized for relay
    # reinspection, so a withdrawal can still be cleared en route; otherwise
    # prefer the current direct vehicle.
    chosen = sorted(options, key=lambda row: (not row['reinspection_coverage'], not row['direct'],
                                              row['id']))[0]
    if chosen['reinspection_coverage'] and chosen['direct']:
        reason = 'current_direct_with_reinspection'
    elif chosen['reinspection_coverage']:
        reason = 'reinspection_coverage'
    elif chosen['direct']:
        reason = 'current_direct'
    else:
        reason = 'first_available'
    return chosen['id'], dict(route=chosen['id'], reason=reason, considered=options,
                              direct=chosen['direct'],
                              reinspection_coverage=chosen['reinspection_coverage'])


def position(record):
    signed = [leg for leg in record['legs'] if leg['state'] == 'signed' and leg.get('sign_seq')]
    if not signed:
        return record['origin']
    return max(signed, key=lambda leg: leg['sign_seq'])['to']


def next_station(record):
    route = record['routes'][record['route']]
    here = position(record)
    if here == record['destination']:
        return None
    require(here in route['stations'], 'relay is off its registered route')
    index = route['stations'].index(here)
    require(index + 1 < len(route['stations']), 'relay route has no continuation')
    return route['stations'][index + 1]


def _leg(record, transfer):
    for leg in record['legs']:
        if leg['transfer'] == transfer:
            return leg
    require(False, 'transfer is not a leg of this relay')
    return None


def bound(v, transfer):
    """The relay a transfer serves, if any."""
    for record in v.all('relay'):
        if any(leg['transfer'] == transfer for leg in record['legs']):
            return record
    return None


def promised(v, record, item):
    require(record['item'] == item, 'not this relay item')
    part = v.get('item', item)
    if part is None or record['state'] in ('delivered', 'lost'):
        return False
    return part['state'] not in ('lost', 'split')


def promised_items(v):
    """Item -> relay ID for waybills that still own an item."""
    result = {}
    for record in v.all('relay'):
        if promised(v, record, record['item']):
            result.setdefault(record['item'], record['id'])
    return result


def active_stop(record):
    stops = record.get('stops') or []
    if not stops:
        return None
    stop = stops[-1]
    return None if stop.get('resumed_seq') is not None else stop


def stop_active(record):
    return active_stop(record) is not None


def _chain_holds(v, item, inspection):
    """Whether the item's current inspection chain still reaches ``inspection``."""
    part = v.get('item', item)
    current = part.get('inspection') if part else None
    seen = set()
    while current is not None and current not in seen:
        if current == inspection:
            return True
        seen.add(current)
        record = v.get('inspection', current)
        current = record.get('supersedes') if record else None
    return False


def _claimable(v, record, item, origin, first):
    from .orders import reserved, usable
    part = v.need('item', item)
    owner = reserved(v).get(item)
    require(owner is None or owner == record['id'], 'item is already promised')
    if first:
        require(usable(v, part, origin), 'item unavailable for a relay leg')
    else:
        require(part['state'] == 'stored' and part['station'] == origin, 'item not held at relay position')
    for other in v.all('relay'):
        if other['id'] != record['id'] and other['item'] == item and promised(v, other, item):
            require(False, 'item is already promised')


def begin_leg(v, transfer, relay_id, origin, destination, item):
    """Validate and register a new transfer leg for an open waybill."""
    record = v.need('relay', relay_id)
    require(record['state'] == 'open', 'relay is closed')
    require(record['current'] is None, 'relay already has an ordered leg')
    key = _one(item)
    require(key == record['item'], 'relay carries a different item')
    here = position(record)
    require(origin == here, 'wrong relay leg origin')
    expected = next_station(record)
    require(expected is not None and destination == expected, 'wrong relay leg destination')
    first = not any(leg['state'] == 'signed' for leg in record['legs'])
    _claimable(v, record, key, origin, first)
    leg = dict(transfer=transfer, route=record['route'], **{'from': origin, 'to': destination},
               state='ordered', order_seq=v.seq)
    record['legs'].append(leg)
    record['current'] = transfer
    v.save('relay', record)
    return record


def check_load(v, record, transfer):
    require(record['state'] == 'open' and record['current'] == transfer, 'relay leg is not current')
    leg = _leg(record, transfer)
    require(leg['state'] == 'ordered', 'relay leg is not waiting to load')
    require(not stop_active(record), 'relay is stopped pending authorized reinspection')
    require(position(record) == leg['from'], 'relay position does not match the leg')
    return leg


def loaded(v, record, transfer):
    _leg(record, transfer).update(state='loaded', load_seq=v.seq)
    return v.save('relay', record)


def check_dispatch(v, record, transfer):
    require(record['state'] == 'open' and record['current'] == transfer, 'relay leg is not current')
    leg = _leg(record, transfer)
    require(leg['state'] == 'loaded', 'relay leg is not loaded')
    return leg


def dispatched(v, record, transfer):
    _leg(record, transfer).update(state='in_transit', dispatch_seq=v.seq)
    return v.save('relay', record)


def check_sign(v, record, transfer, station):
    require(record['state'] == 'open' and record['current'] == transfer, 'relay leg is not current')
    leg = _leg(record, transfer)
    require(leg['state'] in ('in_transit', 'disputed'), 'relay leg is not in transit')
    require(leg.get('dispatch_seq') is not None, 'relay leg was never dispatched')
    require(position(record) == leg['from'] and station == leg['to'], 'relay receipt is off route')
    require(station == next_station(record), 'relay receipt is not the next scheduled station')
    return leg


def signed(v, record, transfer, station, acceptance, allocatable):
    """Advance the waybill after an actual line receipt."""
    leg = check_sign(v, record, transfer, station)
    leg.update(state='signed', sign_seq=v.seq, receipt_station=station, acceptance=acceptance,
               allocatable_on_receipt=allocatable)
    record['current'] = None
    inspection = v.get('inspection', acceptance) if acceptance else None
    if station == record['destination']:
        record['state'] = 'delivered'
        record['delivered_seq'] = v.seq
    elif inspection is not None and inspection['outcome'] == 'withdrawn':
        record.setdefault('stops', []).append(dict(inspection=acceptance, leg=transfer,
                                                   seq=v.seq, resumed_seq=None))
    return v.save('relay', record)


def check_cancel(v, record, transfer):
    require(record['state'] == 'open' and record['current'] == transfer, 'relay leg is not current')
    leg = _leg(record, transfer)
    require(leg['state'] == 'ordered', 'relay leg is no longer waiting to load')
    return leg


def cancelled(v, record, transfer):
    leg = check_cancel(v, record, transfer)
    leg.update(state='cancelled', cancel_seq=v.seq)
    record['current'] = None
    return v.save('relay', record)


def received_difference(v, record, transfer, outcome, part, allocatable=False):
    """A difference on a relay leg succeeds only as an actual receipt."""
    leg = _leg(record, transfer)
    require(leg['state'] in ('in_transit', 'disputed'), 'relay leg cannot be reconciled here')
    if outcome == 'received':
        require(part['state'] == 'stored' and leg['to'] == part['station'], 'relay receipt is off route')
        leg.update(state='signed', sign_seq=v.seq, receipt_station=part['station'],
                   acceptance=part['inspection'], allocatable_on_receipt=allocatable)
        record['current'] = None
        if part['station'] == record['destination']:
            record['state'] = 'delivered'
            record['delivered_seq'] = v.seq
        else:
            inspection = v.get('inspection', part['inspection']) if part['inspection'] else None
            if inspection is not None and inspection['outcome'] == 'withdrawn':
                record.setdefault('stops', []).append(dict(inspection=part['inspection'],
                                                           leg=transfer, seq=v.seq, resumed_seq=None))
    else:
        leg.update(state='lost', lost_seq=v.seq)
        record['state'] = 'lost'
        record['current'] = None
    return v.save('relay', record)


def disputed(v, record, transfer, difference):
    leg = _leg(record, transfer)
    require(leg['state'] == 'in_transit', 'relay leg is not in transit')
    leg.update(state='disputed', difference=difference)
    return v.save('relay', record)


def relay(v, id, item, origin, destination, routes=None, reinspect=None, route=None,
          paths=None, authorized=None, line=None):
    if routes is None:
        routes = paths
    require(routes is not None, 'routes required')
    if reinspect is None:
        reinspect = authorized
    if route is None:
        route = line
    v.need('station', origin)
    v.need('station', destination)
    require(origin != destination, 'relay requires different stations')
    key = _one(item)
    v.need('item', key)
    if reinspect is None or reinspect == []:
        reinspect = []
    else:
        reinspect = ids(reinspect)
    for station in reinspect:
        v.need('station', station)
    routes = _normalize_routes(routes, origin, destination)
    chosen, recommendation = _recommend(routes, reinspect, route)
    for spec in routes.values():
        spec['reinspection_coverage'] = _coverage(spec, reinspect)
    record = dict(item=key, origin=origin, destination=destination, routes=routes,
                  reinspect=reinspect, route=chosen, recommendation=recommendation,
                  state='open', legs=[], current=None, stops=[])
    from .orders import reserved, usable
    part = v.need('item', key)
    require(reserved(v).get(key) is None, 'item is already promised')
    for other in v.all('relay'):
        require(other['item'] != key or not promised(v, other, key), 'item is already carried by a relay')
    require(usable(v, part, origin), 'item unavailable for a relay waybill')
    return v.new('relay', id, **record)


relay_waybill = relay


def relay_reinspect(v, id, station, item, observation, relay=None, outcome='pass', waybill=None):
    relay = relay or waybill
    require(relay is not None, 'relay required')
    record = v.need('relay', relay)
    key = _one(item)
    require(record['state'] == 'open' and key == record['item'], 'wrong relay item')
    require(station in record['reinspect'], 'station is not authorized for relay reinspection')
    v.need('station', station)
    part = v.need('item', key)
    require(part['state'] == 'stored' and part['station'] == station, 'reinspection requires physical custody')
    stop = active_stop(record)
    require(stop is not None, 'relay is not stopped for reinspection')
    require(_chain_holds(v, key, stop['inspection']), 'reinspection does not continue the withdrawal')
    require(outcome in ('pass', 'fail'), 'invalid reinspection outcome')
    record_inspection = v.new('inspection', id, item=key, outcome=outcome, observation=text(observation),
                              supersedes=part['inspection'], relay=relay, stop=stop['inspection'])
    part['inspection'] = id
    v.save('item', part)
    if outcome == 'pass':
        stop['resumed_seq'] = v.seq
        stop['reinspection'] = id
    return v.save('relay', record)
