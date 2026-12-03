"""Step-signed physical module swaps between two host pumps.

An exchange is opened against the *physical* state at one station. Opening
commits the station to a concrete feasible plan of signed steps; nothing moves
until each step is signed on the bench.  Every step leaves the station with a
pump still able to stand duty, and the issue gate replays the remaining plan
against the physical state that would remain after each delivery.
"""
from datetime import date, timedelta

from .intake import accepted
from .orders import reserved, usable
from .repairs import installed_components
from .store import Rule, day, ids, require, text

BEGIN, REMOVE, INSPECT, INSTALL, FINISH = 'begin', 'remove', 'inspect', 'install', 'finish'
TEMP, TRAYS = 'temp', 'trays'


# --------------------------------------------------------------------------- #
# Physical-state helpers (also reused by the issue gate)
# --------------------------------------------------------------------------- #

def open_exchanges(v):
    return [exchange for exchange in v.all('exchange') if exchange['state'] == 'open']


def exchange_for_station(v, station):
    matches = [exchange for exchange in open_exchanges(v) if exchange['station'] == station]
    return matches[0] if matches else None


def exchange_claims(v):
    """Items an open exchange has custody claims over: hosts, modules, temps."""
    result = {}
    for exchange in open_exchanges(v):
        for host in exchange['hosts']:
            result[host['host']] = exchange['id']
        for step in exchange['plan']:
            for field in ('component', 'temp'):
                key = step.get(field)
                if key:
                    result.setdefault(key, exchange['id'])
    return result


def controlled(v, item):
    return item in exchange_claims(v)


def slot_latest(v, host, slot):
    records = [r for r in v.all('installation') if r['host'] == host and r['slot'] == slot]
    records.sort(key=lambda r: r['effective'])
    return records[-1] if records else None


def slot_component(v, host, slot):
    """Component currently fitted in a slot, or None when the slot is empty."""
    record = slot_latest(v, host, slot)
    if record is None:
        return None
    part = v.need('item', record['component'])
    if part['state'] == 'installed' and part['host'] == host:
        return record['component']
    return None


def on_duty(v, part, required_slots=()):
    """A pump stands duty when it is healthy, locally held and fully fitted."""
    if not usable(v, part, part['station']):
        return False
    if part['state'] != 'stored':
        return False
    existing = {r['slot'] for r in v.all('installation') if r['host'] == part['id']}
    for slot in required_slots:
        if slot in existing and slot_component(v, part['id'], slot) is None:
            return False
    return True


def duty_pumps(v, station, required_slots=()):
    return [part for part in v.all('item')
            if part['state'] == 'stored' and part['station'] == station
            and on_duty(v, part, required_slots)]


def _simulate(exchange, step_count, loaned):
    """Replay the committed plan against an abstract bench model.

    Returns the model after the signed prefix and the remaining steps.  Raises
    Rule when the signed prefix no longer matches physical feasibility or any
    point of the plan leaves the station without a duty pump.
    """
    hosts = exchange['hosts']
    host_ids = [h['host'] for h in hosts]
    required = tuple(h['slot'] for h in hosts)
    step_ids = exchange['steps']
    plan = exchange['plan']

    # Fitted modules per slot, loose modules and temps, tray occupancy.
    fitted = {h['host']: {h['slot']: h['module']} for h in hosts}
    loose, where, tray_use = set(), {}, {}
    repair_hosts, passed_hosts = set(), set()
    inspected = set()
    # Temporary parts begin in their declared storage location.
    temp_storage = {spare['item']: spare['location'] for spare in exchange['spares']}

    aux = set(exchange.get('auxiliary', ())) - set(loaned)
    for host in host_ids:
        aux.discard(host)

    def duty_count():
        # Mirror the physical rule: a pump under repair cannot stand duty unless
        # it has already been released. A host with an open (empty) slot is also
        # excluded because it is not fully fitted.
        healthy = set(passed_hosts)
        for h in host_ids:
            if h not in repair_hosts and all(fitted[h].values()):
                healthy.add(h)
        return len(healthy | aux)

    require(duty_count() >= 1, 'no pump can stand duty')

    def need_duty_after():
        require(duty_count() >= 1, 'no pump would remain on duty')

    index = 0
    while index < step_count:
        step = plan[index]
        kind = step['kind']
        if kind == BEGIN:
            # Idempotent: a host may keep one continuous repair across the swap.
            repair_hosts.add(step['host'])
        elif kind == REMOVE:
            host, slot = step['host'], step['slot']
            require(host in repair_hosts, f'{host} must be under repair before its slot is opened')
            module = fitted[host].get(slot)
            require(module is not None, f'slot {slot} on {host} is already empty')
            fitted[host][slot] = None
            if step.get(TEMP) and step['component'] == step[TEMP]:
                # Withdrawing the fitted temporary part: it returns to storage.
                temp = step[TEMP]
                require(temp not in temp_storage, f'{temp} is unexpectedly already in storage')
                where[temp] = step['location']
            else:
                loose.add(module)
                if step.get(TEMP):
                    temp = step[TEMP]
                    # First removal: the temp stays untouched in its storage place.
                    require(temp in temp_storage, f'{temp} left its declared storage location')
                if step.get(TRAYS):
                    for tray in step[TRAYS]:
                        require(tray not in tray_use, f'tray {tray} is already occupied')
                        tray_use[tray] = module
                elif module not in where:
                    where[module] = step['location']
        elif kind == INSPECT:
            module = step['component']
            require(module in loose or module in where, f'{module} is not loose on the bench')
            inspected.add(module)
        elif kind == INSTALL:
            host, slot, module = step['host'], step['slot'], step['component']
            require(host in repair_hosts, f'{host} must be under repair to receive a module')
            require(fitted[host].get(slot) is None, f'slot {slot} on {host} is already occupied')
            if step.get(TEMP):
                temp = step[TEMP]
                if temp in where:
                    # Refit after withdrawal: the temp waits in its storage place.
                    require(where.get(temp) == step['location'],
                            f'{temp} is not staged in its storage place for this slot')
                    where.pop(temp, None)
                else:
                    # First fit: the temp is taken from its declared storage place.
                    require(temp_storage.get(temp) == step['location'],
                            f'{temp} is not held in its declared storage location')
                    temp_storage.pop(temp, None)
            else:
                require(module in loose and module in inspected,
                        f'{module} must be loose and re-inspected before installation')
                loose.discard(module)
                where.pop(module, None)
                for tray, occupant in tuple(tray_use.items()):
                    if occupant == module:
                        del tray_use[tray]
            fitted[host][slot] = module
        elif kind == FINISH:
            host = step['host']
            require(host in repair_hosts and all(fitted[host].values()),
                    f'{host} cannot be released with an empty slot')
            repair_hosts.discard(host)
            passed_hosts.add(host)
        need_duty_after()
        index += 1

    return dict(fitted=fitted, loose=loose, where=where, tray_use=tray_use,
                temp_storage=temp_storage, repair_hosts=repair_hosts,
                passed_hosts=passed_hosts, inspected=inspected,
                remaining=plan[index:], required=required, host_ids=host_ids,
                step_ids=step_ids)


def _goal_met(model, exchange, loaned):
    if model['repair_hosts']:
        return False
    for host in exchange['hosts']:
        if model['fitted'][host['host']].get(host['slot']) != host['target']:
            return False
    if model['loose']:
        return False
    if model['tray_use']:
        return False
    for step in exchange['plan']:
        temp = step.get('temp')
        if temp and temp in loaned:
            return False
    return True


def issue_allowed(v, exchange, loaned):
    """Gate for one delivery: duty cover plus a finishable remaining plan."""
    try:
        model = _simulate(exchange, exchange['progress'], set(loaned))
    except Rule:
        return False
    if not model['remaining']:
        return _goal_met(model, exchange, set(loaned))
    required = model['required']
    if not duty_pumps(v, exchange['station'], required):
        return False
    state = (tuple(sorted((host, slot, comp) for host, slots in model['fitted'].items()
                          for slot, comp in slots.items())),
             tuple(sorted(model['loose'])),
             tuple(sorted(model['where'].items())),
             tuple(sorted(model['tray_use'].items())),
             tuple(sorted(model['temp_storage'].items())),
             tuple(sorted(model['repair_hosts'])),
             tuple(sorted(model['inspected'])),
             tuple(sorted(set(exchange.get('auxiliary', ())) - set(loaned))),
             len(model['remaining']))
    return _can_finish(exchange, model, loaned, set(), state)


def delivery_gate(v, exchange, item):
    """Decide whether issuing one reserved item keeps the station safe.

    Returns ``(ok, reason)``; the check looks at the station exactly as it will
    be once this item has physically left, so later lines in one issue call see
    the deliveries already made on earlier lines.
    """
    required_slots = tuple(h['slot'] for h in exchange['hosts'])
    loaned = loaned_auxiliaries(v, exchange)
    exiting = {item} if item in exchange['auxiliary'] else set()
    if not [p for p in duty_pumps(v, exchange['station'], required_slots)
            if p['id'] not in exiting]:
        return False, 'no_duty_cover'
    if not issue_allowed(v, exchange, loaned | exiting):
        return False, 'exchange_unfinishable'
    return True, None


def loaned_auxiliaries(v, exchange):
    """Auxiliary duty pumps no longer physically available at the station."""
    loaned = set()
    for key in exchange.get('auxiliary', ()):
        part = v.get('item', key)
        if part is None or part['state'] in ('loaned', 'consumed') \
                or part['station'] != exchange['station']:
            loaned.add(key)
    return loaned


def _can_finish(exchange, model, loaned, seen, state):
    if state in seen:
        return False
    seen.add(state)
    if not model['remaining']:
        return _goal_met(model, exchange, loaned)
    step = model['remaining'][0]
    kind = step['kind']
    # Copy every mutable structure: nested dicts are shared across recursion otherwise.
    fitted = {host: dict(slots) for host, slots in model['fitted'].items()}
    loose, where = set(model['loose']), dict(model['where'])
    tray_use, temp_storage = dict(model['tray_use']), dict(model['temp_storage'])
    repair_hosts, inspected = set(model['repair_hosts']), set(model['inspected'])
    host_ids, required = model['host_ids'], model['required']

    def duty_count(passed):
        # Same physical rule as the bench simulation: unrepaired/fully-fitted
        # hosts and released hosts can stand duty; open repairs cannot.
        healthy = set(passed)
        for h in host_ids:
            if h not in repair_hosts and all(fitted[h].values()):
                healthy.add(h)
        return len(healthy | (set(exchange.get('auxiliary', ())) - set(loaned)))

    if kind == BEGIN:
        # Idempotent: the host's single repair may span the whole swap.
        repair_hosts.add(step['host'])
        if duty_count(set(model['passed_hosts'])) < 1:
            return False
    elif kind == REMOVE:
        host, slot = step['host'], step['slot']
        if host not in repair_hosts:
            return False
        module = fitted[host].get(slot)
        if module is None:
            return False
        fitted[host][slot] = None
        if step.get(TEMP) and step['component'] == step[TEMP]:
            # Withdrawing the fitted temporary part: it returns to storage,
            # never joins the loose pool of swap modules.
            temp = step[TEMP]
            if temp in temp_storage:
                return False
            where[temp] = step['location']
        else:
            loose.add(module)
            if step.get(TEMP):
                temp = step[TEMP]
                # First removal: the temp stays untouched in its storage place.
                if temp not in temp_storage:
                    return False
            if step.get(TRAYS):
                for tray in step[TRAYS]:
                    if tray in tray_use:
                        return False
                    tray_use[tray] = module
            elif module not in where:
                where[module] = step['location']
    elif kind == INSPECT:
        module = step['component']
        if module not in loose and module not in where:
            return False
        inspected.add(module)
    elif kind == INSTALL:
        host, slot, module = step['host'], step['slot'], step['component']
        if host not in repair_hosts or fitted[host].get(slot) is not None:
            return False
        if step.get(TEMP):
            temp = step[TEMP]
            if temp in where:
                # Refitting after withdrawal: the temp waits in its storage place.
                if where.get(temp) != step['location']:
                    return False
                where.pop(temp, None)
            else:
                # First fit: the temp is taken from its declared storage location.
                if temp_storage.get(temp) != step['location']:
                    return False
                temp_storage.pop(temp, None)
        else:
            if module not in loose or module not in inspected:
                return False
            loose.discard(module)
            where.pop(module, None)
            for tray, occupant in tuple(tray_use.items()):
                if occupant == module:
                    del tray_use[tray]
        fitted[host][slot] = module
    elif kind == FINISH:
        host = step['host']
        if host not in repair_hosts or not all(fitted[host].values()):
            return False
        repair_hosts.discard(host)
        passed = set(model['passed_hosts']) | {host}
    else:
        return False
    if kind != BEGIN and duty_count(passed if kind == FINISH else set(model['passed_hosts'])) < 1:
        return False

    next_model = dict(model, fitted=fitted, loose=loose, where=where, tray_use=tray_use,
                      temp_storage=temp_storage, repair_hosts=repair_hosts,
                      inspected=inspected,
                      passed_hosts=passed if kind == FINISH else model['passed_hosts'],
                      remaining=model['remaining'][1:])
    next_state = (tuple(sorted((host, slot, comp) for host, slots in fitted.items()
                               for slot, comp in slots.items())),
                  tuple(sorted(loose)), tuple(sorted(where.items())),
                  tuple(sorted(tray_use.items())), tuple(sorted(temp_storage.items())),
                  tuple(sorted(repair_hosts)), tuple(sorted(inspected)),
                  tuple(sorted(set(exchange.get('auxiliary', ())) - set(loaned))),
                  len(next_model['remaining']))
    return _can_finish(exchange, next_model, loaned, seen, next_state)


# --------------------------------------------------------------------------- #
# Plan construction
# --------------------------------------------------------------------------- #

def _effective(start, offset):
    return (date.fromisoformat(start) + timedelta(days=offset)).isoformat()


def _build_plan(hosts, spares, trays, start):
    a, b = hosts
    plan, step_ids = [], []

    def add(step):
        step_ids.append(f'{len(step_ids) + 1}:{step["kind"]}')
        plan.append(step | dict(effective=_effective(start, len(plan))))

    if not spares:
        # Direct swap: the spare whole-unit pump keeps duty while both hosts
        # pass through the bench in turn.
        add(dict(kind=BEGIN, host=b['host']))
        add(dict(kind=REMOVE, host=b['host'], slot=b['slot'], component=b['module'],
                 location=trays[0], trays=[trays[0]]))
        add(dict(kind=INSPECT, component=b['module']))
        add(dict(kind=BEGIN, host=a['host']))
        add(dict(kind=REMOVE, host=a['host'], slot=a['slot'], component=a['module'],
                 location=trays[1], trays=[trays[1]]))
        add(dict(kind=INSPECT, component=a['module']))
        add(dict(kind=INSTALL, host=a['host'], slot=a['slot'], component=b['module']))
        add(dict(kind=FINISH, host=a['host']))
        # B never left its single repair; it now receives A's module.
        add(dict(kind=INSTALL, host=b['host'], slot=b['slot'], component=a['module']))
        add(dict(kind=FINISH, host=b['host']))
    else:
        # Temporary-part organisation: B is made healthy with a local spare
        # before A enters the bench, so B can relieve the auxiliary pump.
        spare = spares[0]
        temp = spare['item']
        spare_location = spare['location']
        add(dict(kind=BEGIN, host=b['host']))
        add(dict(kind=REMOVE, host=b['host'], slot=b['slot'], component=b['module'],
                 location=trays[0], trays=[trays[0]], temp=temp))
        add(dict(kind=INSPECT, component=b['module']))
        add(dict(kind=INSTALL, host=b['host'], slot=b['slot'], component=temp,
                 temp=temp, location=spare_location))
        add(dict(kind=FINISH, host=b['host']))
        add(dict(kind=BEGIN, host=a['host']))
        add(dict(kind=REMOVE, host=a['host'], slot=a['slot'], component=a['module'],
                 location=trays[1], trays=[trays[1]]))
        add(dict(kind=INSPECT, component=a['module']))
        add(dict(kind=INSTALL, host=a['host'], slot=a['slot'], component=b['module']))
        add(dict(kind=FINISH, host=a['host']))
        add(dict(kind=BEGIN, host=b['host']))
        add(dict(kind=REMOVE, host=b['host'], slot=b['slot'], component=temp,
                 location=spare_location, temp=temp))
        add(dict(kind=INSTALL, host=b['host'], slot=b['slot'], component=a['module']))
        add(dict(kind=FINISH, host=b['host']))
    return plan, step_ids


# --------------------------------------------------------------------------- #
# Public write commands
# --------------------------------------------------------------------------- #

def open_exchange(v, id, station, hosts, trays, duty, start, spares=None, observation=None):
    v.need('station', station)
    require(exchange_for_station(v, station) is None, 'an exchange is already open at this station')
    require(isinstance(hosts, list) and len(hosts) == 2, 'two host pumps are required')
    claims = reserved(v)
    prepared = []
    for spec in hosts:
        require(isinstance(spec, dict) and {'host', 'slot', 'component', 'target'} <= spec.keys()
                and spec.keys() <= {'host', 'slot', 'component', 'target'}, 'invalid host entry')
        host = v.need('item', text(spec['host']))
        slot = text(spec['slot'])
        module = text(spec['component'])
        target = text(spec['target'])
        require(host['state'] == 'stored' and host['station'] == station
                and host['id'] not in claims, 'host must be unreserved local custody')
        require(not any(r['state'] == 'open' and r['item'] == host['id'] for r in v.all('repair')),
                'host already has an open repair')
        fitted = slot_component(v, host['id'], slot)
        require(fitted == module, f'{module} is not currently fitted in {slot} on {host["id"]}')
        part = v.need('item', module)
        require(part['state'] == 'installed' and part['host'] == host['id'],
                'module is not installed in its host')
        require(part['owner'] == host['owner'], 'recovered material must have the same owner')
        other = next((s for s in hosts if s is not spec), None)
        require(other is not None and text(other['component']) == target,
                'target must be the other host module')
        prepared.append(dict(host=host['id'], slot=slot, module=module, target=target,
                             component=part['component'], owner=part['owner']))
    require(prepared[0]['component'] == prepared[1]['component'], 'slots require matching module types')
    a, b = prepared

    spares = [] if spares is None else spares
    require(isinstance(spares, list) and len(spares) <= 1, 'invalid temporary parts')
    prepared_spares = []
    for spec in spares:
        require(isinstance(spec, dict) and {'item', 'slot'} <= spec.keys()
                and spec.keys() <= {'item', 'slot'}, 'invalid temporary part entry')
        temp = v.need('item', text(spec['item']))
        require(temp['state'] == 'stored' and temp['station'] == station
                and temp['id'] not in claims and usable(v, temp, station),
                'temporary part must be accepted, unreserved local stock')
        slot = text(spec['slot'])
        require(slot == b['slot'] and temp['component'] == b['component'],
                'temporary part type does not fit the declared slot')
        prepared_spares.append(dict(item=temp['id'], slot=slot, location=temp['location']))
    spares = prepared_spares

    trays = ids(trays)
    require(len(set(trays)) >= 2, 'two distinct numbered trays are required')
    duty = ids(duty)
    require(duty, 'at least one emergency duty pump is required')
    required = (a['slot'], b['slot'])
    for key in duty:
        pump = v.need('item', key)
        require(on_duty(v, pump, required), f'{key} cannot stand duty')
        require(key not in (a['host'], b['host']), 'a swap host cannot be the emergency duty pump')

    plan, step_ids = _build_plan(prepared, spares, trays, day(start))
    exchange = v.new('exchange', id, station=station, hosts=prepared, trays=trays, duty=duty,
                     spares=spares, plan=plan, steps=step_ids, progress=0, state='open',
                     start=day(start), auxiliary=sorted(duty),
                     observation=None if observation is None else text(observation))
    # Rehearse the full plan from the physical initial state before committing.
    _simulate(exchange, 0, set())
    if not issue_allowed(v, exchange, set()):
        raise Rule('no feasible arrangement finishes this exchange while keeping duty cover')
    return exchange


def exchange_step(v, id, step=None, effective=None, observation=None, inspection=None):
    exchange = v.need('exchange', id)
    require(exchange['state'] == 'open', 'exchange is closed')
    index = exchange['progress']
    if step is None:
        step = exchange['steps'][index]
    else:
        require(step in exchange['steps'], 'unknown exchange step')
        signed = exchange['steps'][:index]
        require(step not in signed, 'step already signed')
        require(step == exchange['steps'][index], 'steps must be signed in order')
    spec = exchange['plan'][index]
    station = exchange['station']
    claims = exchange_claims(v)
    signed_records = []

    if spec['kind'] == BEGIN:
        host = v.need('item', spec['host'])
        open_work = next((r for r in v.all('repair')
                          if r['state'] == 'open' and r['item'] == host['id']), None)
        if open_work is not None:
            # Idempotent begin: the host's continuous repair already covers it.
            require(open_work.get('exchange') == id, 'host has an unrelated open repair')
            require(host['state'] == 'repair' and host['station'] == station,
                    'host left local repair custody')
        else:
            require(host['state'] == 'stored' and host['station'] == station,
                    'host left local unreserved custody')
            work = v.new('repair', f'{id}:{step}:repair', item=host['id'], station=station,
                         responsible=station, observation=f'exchange {id} step {step}', state='open',
                         installations=[], exchange=id)
            host.update(state='repair', inspection=None)
            v.save('item', host)
            signed_records.append(work)

    elif spec['kind'] == REMOVE:
        host = v.need('item', spec['host'])
        require(host['state'] == 'repair' and host['station'] == station, 'host is not under local repair')
        module_id = slot_component(v, host['id'], spec['slot'])
        require(module_id == spec['component'], 'physical slot no longer holds the planned module')
        record = slot_latest(v, host['id'], spec['slot'])
        module = v.need('item', module_id)
        location = spec['location']
        withdrawing_temp = bool(spec.get(TEMP)) and spec['component'] == spec[TEMP]
        if withdrawing_temp:
            # The fitted temporary part itself comes off and returns to storage.
            require(module_id == spec[TEMP], 'planned temporary part mismatch')
            module.update(state='repair', host=None, station=station,
                          location=location, inspection=None)
            v.save('item', module)
        else:
            if spec.get(TRAYS):
                for tray in spec[TRAYS]:
                    require(tray in exchange['trays'], 'tray is not part of this exchange')
                    occupant = next((p for p in v.all('item')
                                     if p['state'] == 'repair' and p['station'] == station
                                     and p['location'] == tray), None)
                    require(occupant is None, f'tray {tray} is already occupied')
            else:
                for part in v.all('item'):
                    require(not (part['state'] in ('stored', 'repair') and part['station'] == station
                                 and part['location'] == location and part['id'] != module_id),
                            f'location {location} is already occupied')
            module.update(state='repair', host=None, station=station,
                          location=location, inspection=None)
            v.save('item', module)
            if spec.get(TEMP):
                # First removal of the original module: the temp stays in place.
                temp = v.need('item', spec[TEMP])
                spare = next(s for s in exchange['spares'] if s['item'] == temp['id'])
                require(temp['id'] in claims and temp['state'] == 'stored'
                        and temp['station'] == station and usable(v, temp, station)
                        and temp['location'] == spare['location'],
                        'temporary part is no longer held in its declared storage location')
        record['removed_by'] = f'{id}:{step}'
        v.save('installation', record)
        signed_records.append(record)

    elif spec['kind'] == INSPECT:
        module = v.need('item', spec['component'])
        require(module['state'] == 'repair' and module['station'] == station
                and module['id'] in claims, 'module is not held loose at this station')
        for host in exchange['hosts']:
            require(slot_component(v, host['host'], host['slot']) != module['id'],
                    'module must be re-inspected before it is fitted')
        record = v.new('inspection', f'{id}:{step}:inspection', item=module['id'], outcome='pass',
                       observation=text(observation or f'exchange {id} re-inspection'),
                       supersedes=module['inspection'], exchange=id)
        module['inspection'] = record['id']
        v.save('item', module)
        signed_records.append(record)

    elif spec['kind'] == INSTALL:
        host = v.need('item', spec['host'])
        require(host['state'] == 'repair' and host['station'] == station, 'host is not under local repair')
        require(slot_component(v, host['id'], spec['slot']) is None, 'target slot is not empty')
        module = v.need('item', spec['component'])
        is_temp = bool(spec.get(TEMP))
        if is_temp:
            require(module['state'] == 'stored' and module['station'] == station
                    and module['location'] == spec['location'] and usable(v, module, station),
                    'temporary part is not staged and accepted')
            supply = 'stock'
        else:
            require(module['state'] == 'repair' and module['station'] == station
                    and module['id'] in claims, 'module is not in loose local custody')
            require(accepted(v, module), 'module needs a passing re-inspection first')
            require(module['owner'] == host['owner'], 'recovered material must have the same owner')
            supply = 'recovered'
        previous = slot_latest(v, host['id'], spec['slot'])
        effective = day(effective) if effective else spec['effective']
        if previous:
            require(effective > previous['effective'], 'installation dates must advance within slot')
        work = _open_repair(v, id, exchange, host['id'])
        record = v.new('installation', f'{id}:{step}:installation',
                       repair=work['id'], host=host['id'], slot=spec['slot'], component=module['id'],
                       source=module['source'], supply=supply, effective=effective,
                       responsible=station, previous=previous['id'] if previous else None,
                       exchange=id, temporary=is_temp)
        module.update(state='installed', host=host['id'], station=None, location=None)
        v.save('item', module)
        work['installations'].append(record['id'])
        v.save('repair', work)
        signed_records.append(record)

    else:  # FINISH
        host = v.need('item', spec['host'])
        require(host['state'] == 'repair' and host['station'] == station, 'host is not under local repair')
        require(all(slot_component(v, host['id'], h['slot']) is not None
                    for h in exchange['hosts'] if h['host'] == host['id']),
                'host has an empty exchange slot')
        release_id = inspection or f'{id}:{step}:release'
        require(host['inspection'] == release_id, 'finish requires the current release inspection id')
        release = v.need('inspection', release_id)
        require(release['outcome'] == 'pass' and accepted(v, host)
                and all(accepted(v, child) for child in installed_components(v, host['id'])),
                'release inspection is not accepted')
        work = _open_repair(v, id, exchange, host['id'])
        host['state'] = 'stored'
        require(usable(v, host, station), 'host has no accepted release inspection')
        work.update(state='finished', inspection=release_id)
        v.save('item', host)
        v.save('repair', work)
        signed_records.append(work)

    exchange['progress'] += 1
    v.save('exchange', exchange)
    # Rehearse the remainder with the real physical state; duty must survive.
    if exchange['progress'] < len(exchange['plan']):
        _simulate(exchange, exchange['progress'], loaned_auxiliaries(v, exchange))
        require(duty_pumps(v, station, tuple(h['slot'] for h in exchange['hosts'])),
                'no pump would remain on duty')
    else:
        _check_goal(v, exchange)
        exchange['state'] = 'finished'
        v.save('exchange', exchange)
    return dict(step=step, signed=[r['id'] for r in signed_records],
                progress=exchange['progress'], state=exchange['state'])


def _repair_for(v, id, exchange, host):
    # A host can begin a second repair after its first one was finished (the
    # temporary-part organisation). Use the most recent begin within the signed
    # prefix, which is the repair currently open for the host.
    match = None
    for step_id, spec in zip(exchange['steps'][:exchange['progress'] + 1],
                             exchange['plan'][:exchange['progress'] + 1]):
        if spec['kind'] == BEGIN and spec['host'] == host:
            match = f'{id}:{step_id}:repair'
    require(match is not None, 'no exchange repair found for host')
    return match


def _open_repair(v, id, exchange, host):
    return v.need('repair', _repair_for(v, id, exchange, host))


def _check_goal(v, exchange):
    for host in exchange['hosts']:
        require(slot_component(v, host['host'], host['slot']) == host['target'],
                'original modules must finish in each other\'s declared slots')
        pump = v.need('item', host['host'])
        require(pump['state'] == 'stored' and pump['station'] == exchange['station']
                and on_duty(v, pump, (host['slot'],)), 'host must pass its release inspection')
    for step in exchange['plan']:
        temp = step.get('temp')
        if temp and step['kind'] == REMOVE and step.get(TRAYS) is None:
            part = v.need('item', temp)
            require(part['state'] in ('stored', 'repair') and part['station'] == exchange['station']
                    and part['location'] == step['location'],
                    'temporary part must be withdrawn and remain at this station')
            require(slot_component(v, step['host'], step['slot']) != temp,
                    'temporary part must not remain fitted')
    for tray in exchange['trays']:
        occupant = next((p for p in v.all('item')
                         if p['state'] == 'repair' and p['station'] == exchange['station']
                         and p['location'] == tray), None)
        require(occupant is None, f'tray {tray} must be empty at completion')


# --------------------------------------------------------------------------- #
# Public query
# --------------------------------------------------------------------------- #

def exchange_status(v, id=None, station=None):
    if id is not None:
        exchange = v.need('exchange', id)
    else:
        text(station)
        exchange = exchange_for_station(v, station)
        require(exchange is not None, 'no open exchange at this station')
    station = exchange['station']
    required = tuple(h['slot'] for h in exchange['hosts'])
    hosts = []
    for host in exchange['hosts']:
        fitted = slot_component(v, host['host'], host['slot'])
        hosts.append(dict(host=host['host'], slot=host['slot'], planned_module=host['module'],
                          target_module=host['target'], fitted=fitted,
                          empty=fitted is None,
                          state=v.need('item', host['host'])['state'],
                          on_duty=on_duty(v, v.need('item', host['host']), required)))
    trays = []
    for tray in exchange['trays']:
        occupant = next((p['id'] for p in v.all('item')
                         if p['state'] == 'repair' and p['station'] == station
                         and p['location'] == tray), None)
        trays.append(dict(tray=tray, occupant=occupant))
    temps = []
    for spare in exchange['spares']:
        part = v.need('item', spare['item'])
        temps.append(dict(item=part['id'], state=part['state'], location=part['location'],
                          fitted=part['state'] == 'installed'))
    loaned = loaned_auxiliaries(v, exchange)
    duty = [dict(item=key, on_duty=key not in loaned
                 and on_duty(v, v.need('item', key), required)) for key in exchange['duty']]
    steps = [dict(step=step_id, kind=spec['kind'], signed=i < exchange['progress'],
                  detail={k: val for k, val in spec.items() if k not in ('kind', 'effective')},
                  effective=spec['effective'])
             for i, (step_id, spec) in enumerate(zip(exchange['steps'], exchange['plan']))]
    return dict(id=exchange['id'], station=station, state=exchange['state'],
                progress=exchange['progress'], hosts=hosts, trays=trays, temporary=temps,
                duty=duty, loaned_auxiliary=sorted(loaned), steps=steps,
                next_step=None if exchange['progress'] >= len(steps) else steps[exchange['progress']])
