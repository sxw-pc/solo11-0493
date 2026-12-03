"""Disposal handovers to recyclers and the matching destruction receipts.

A handover registers one whole machine (the registered host) at a station, the
numbered components that must stay, and the installation positions actually
opened on site.  The physical partition is derived from the *current*
installation relations maintained by :mod:`depot.repairs` (the same relations
the repair ``install`` command changes and :mod:`depot.orders` uses to judge
deliverability).  The parent links created by ``split`` remain provenance only;
custody partitioning never reads them.

Partition rules (one shared set of checks for the default and explicit paths):

* every declared position must match the current head installation record of
  that ``(host, slot)`` and the component must still be fitted there;
* the registered machine must be in normal local stock at the station, must not
  appear in the shared order/transfer reservation pool, and must have no open
  repair;
* cutting a position detaches its top component back to the station as an
  independent stored item with its current acceptance cleared (it must be
  re-inspected before it can be reserved or installed); components still fitted
  to that top travel with it;
* the machine and every numbered component still reachable through uncut
  installation edges enter the ``disposing`` (pending destruction) scope and
  leave normal stock and repair flows;
* every must-keep number must end up outside that scope, otherwise the whole
  handover is rejected and nothing is written.

When no positions are supplied the entry applies the minimal extraction
default: for each must-keep number it cuts the edge at its direct current host
slot.  For the canonical H -> M -> P input with ``keep=['P']`` this is the
"only remove P" scheme: M stays fitted to H and both are handed to the
recycler (receipt scope ``['H', 'M']``), while P returns to the station as an
independent item that becomes allocatable after re-inspection.  Operators may
instead submit the exact positions opened (e.g. H/M only, or both H/M and
M/P); the same validation and write-off conditions apply.

A destruction receipt must name exactly the handover's actual scope (as a set).
A matching receipt settles the handover and permanently marks the scope
``destroyed``; a settled handover can never be written off by a second receipt.
All writes go through the standard request journal and revision history, so
retries replay the original result and ``trace`` can follow a kept component
back to the disassembly.
"""
from .store import require, text


# Argument-name aliases accepted at the routing boundary.  The canonical names
# are the ones documented in README.md; the aliases let integrations use the
# vocabulary of the task description without a second implementation.
_HOST_KEYS = ('host', 'machine', 'whole', 'whole_machine', 'host_id', 'machine_id')
_KEEP_KEYS = ('keep', 'keep_ids', 'must_keep', 'keep_items', 'retain', 'required', 'kept')
_POSITION_KEYS = ('positions', 'disassemblies', 'disassembly', 'opened_positions',
                  'confirmed_positions', 'slots', 'removals')
_HANDOVER_KEYS = ('handover', 'handover_id', 'disposal', 'disposal_id', 'source_handover')
_ITEM_KEYS = ('items', 'item_ids', 'numbers', 'listed', 'listed_items',
              'receipt_items', 'components', 'scope_items')
_NOTE_KEYS = ('observation', 'note', 'remark')


def _pick(mapping, keys, default=None):
    for key in keys:
        value = mapping.get(key)
        if value is not None:
            return value
    return default


def _id_list(value, *, name, allow_empty=False):
    if value is None:
        require(allow_empty, f'{name} is required')
        return []
    require(isinstance(value, (list, tuple)) and not isinstance(value, str),
            f'{name} must be a list of IDs')
    result = [text(value_id) for value_id in value]
    require(len(set(result)) == len(result), f'duplicate IDs in {name}')
    return result


def _position(raw):
    require(isinstance(raw, dict), 'each disassembly position must be an object')
    host = text(_pick(raw, _HOST_KEYS))
    slot = text(_pick(raw, ('slot', 'slot_id', 'position')))
    component = text(_pick(raw, ('component', 'component_id', 'item', 'item_id', 'part')))
    return {'host': host, 'slot': slot, 'component': component}


def _slot_head(v, host, slot):
    """The latest-effective installation record currently occupying a slot."""
    records = [record for record in v.all('installation')
               if record['host'] == host and record['slot'] == slot]
    if not records:
        return None
    records.sort(key=lambda record: record['effective'])
    return records[-1]


def _item_map(v):
    return {part['id']: part for part in v.all('item')}


def _tree(v, root_id, items=None, cut_edges=()):
    """DFS over current ``installed`` host edges.

    Returns the reachable item IDs in deterministic id order.  ``cut_edges``
    is a set of ``(host_id, component_id)`` edges that a handover will sever;
    the partition is therefore computed before any mutation.
    """
    items = items if items is not None else _item_map(v)
    children = {}
    for part in items.values():
        if part['state'] == 'installed' and part.get('host') is not None:
            children.setdefault(part['host'], []).append(part['id'])
    for siblings in children.values():
        siblings.sort()
    cut_edges = set(cut_edges)
    seen = {root_id}
    ordered = []
    stack = [root_id]
    while stack:
        parent = stack.pop()
        for child in reversed(children.get(parent, [])):
            if child in seen or (parent, child) in cut_edges:
                continue
            seen.add(child)
            ordered.append(child)
            stack.append(child)
    return ordered


def _resolve_position(v, raw, tree_ids):
    """Validate one declared opening against the live installation relation."""
    position = _position(raw)
    require(position['host'] in tree_ids,
            f"position host {position['host']} is not part of the registered machine")
    head = _slot_head(v, position['host'], position['slot'])
    require(head is not None,
            f"no installation at host {position['host']} slot {position['slot']}")
    require(head['component'] == position['component'],
            f"slot {position['host']}#{position['slot']} currently holds "
            f"{head['component']}, not declared {position['component']}")
    part = v.need('item', position['component'])
    require(part['state'] == 'installed' and part.get('host') == position['host'],
            'declared position no longer matches the current installation')
    position['installation'] = head['id']
    position['derived'] = bool(raw.get('derived', False)) if isinstance(raw, dict) else False
    return position


def _derive_positions(v, host_id, keep_ids, tree_ids, items):
    """Minimal default: sever the direct host edge of every must-keep number."""
    plan = []
    for keep_id in keep_ids:
        require(keep_id in tree_ids and keep_id != host_id,
                f'must-keep number {keep_id} is not a numbered component of the machine')
        part = items[keep_id]
        parent = part.get('host')
        require(part['state'] == 'installed' and parent is not None,
                f'must-keep number {keep_id} is not currently installed')
        head = None
        for record in v.all('installation'):
            if record['host'] == parent and record['component'] == keep_id:
                slot_head = _slot_head(v, parent, record['slot'])
                if slot_head is not None and slot_head['id'] == record['id']:
                    head = slot_head
                    break
        require(head is not None, f'cannot verify the slot holding must-keep {keep_id}')
        plan.append({'host': parent, 'slot': head['slot'], 'component': keep_id,
                     'installation': head['id'], 'derived': True})
    return plan


def handover(v, id, station=None, host=None, keep=None, positions=None,
             observation=None, **aliases):
    """Register and execute a recycler handover for one whole machine."""
    handover_id = text(id)
    station_value = station if station is not None else _pick(aliases, ('station', 'site', 'station_id'))
    station_id = text(station_value)
    v.need('station', station_id)

    host_id = text(host if host is not None else _pick(aliases, _HOST_KEYS))
    keep_value = keep if keep is not None else _pick(aliases, _KEEP_KEYS, default=[])
    keep_ids = _id_list(keep_value, name='keep', allow_empty=True)
    positions_value = positions if positions is not None else _pick(aliases, _POSITION_KEYS)
    note = observation if observation is not None else _pick(aliases, _NOTE_KEYS)
    note = text(note) if note is not None else None

    machine = v.need('item', host_id)
    require(machine['state'] == 'stored' and machine.get('station') == station_id,
            'only a whole machine held in normal local stock at this station can be handed over')

    from .orders import reserved
    promises = reserved(v)
    require(host_id not in promises, 'whole machine is reserved by a work order or transfer')
    require(not any(repair['state'] == 'open' and repair['item'] == host_id
                    for repair in v.all('repair')),
            'whole machine has an active repair; close it before handover')

    items = _item_map(v)
    tree_ids = {host_id, *_tree(v, host_id, items=items)}
    for keep_id in keep_ids:
        require(keep_id != host_id and keep_id in tree_ids,
                f'must-keep number {keep_id} is not part of machine {host_id}')

    defaulted = positions_value is None or (isinstance(positions_value, (list, tuple))
                                            and len(positions_value) == 0)
    if defaulted:
        plan = _derive_positions(v, host_id, keep_ids, tree_ids, items)
    else:
        require(isinstance(positions_value, (list, tuple)) and positions_value,
                'positions must be a nonempty list of {host, slot, component}')
        plan = [_resolve_position(v, raw, tree_ids) for raw in positions_value]

    slot_keys = [(entry['host'], entry['slot']) for entry in plan]
    require(len(set(slot_keys)) == len(slot_keys), 'duplicate disassembly positions')

    cut_edges = {(entry['host'], entry['component']) for entry in plan}
    scope_ids = [host_id, *_tree(v, host_id, items=items, cut_edges=cut_edges)]
    scope_set = set(scope_ids)
    for keep_id in keep_ids:
        require(keep_id not in scope_set,
                f'must-keep number {keep_id} would remain in the pending-destruction scope')
    retained_ids = sorted(tree_ids - scope_set)

    # ---- validation is complete; execute the partition in this transaction ----
    removals = []
    for entry in plan:
        installation = v.need('installation', entry['installation'])
        component = v.need('item', entry['component'])
        require(component['state'] == 'installed' and component.get('host') == entry['host'],
                'declared installation changed before the handover was recorded')
        installation['detached_by'] = handover_id
        installation['detached_seq'] = v.seq
        v.save('installation', installation)
        component.update(state='stored', host=None, station=station_id, location=None,
                         inspection=None, handover=handover_id)
        v.save('item', component)
        removals.append({'installation': entry['installation'], 'host': entry['host'],
                         'slot': entry['slot'], 'component': entry['component']})

    for item_id in scope_ids:
        part = v.need('item', item_id)
        require(part['state'] in ('stored', 'installed'),
                f'scope item {item_id} is not in a partitionable custody state')
        part.update(state='disposing', station=station_id, handover=handover_id)
        v.save('item', part)

    for item_id in retained_ids:
        part = v.need('item', item_id)
        if part.get('handover') != handover_id:
            part['handover'] = handover_id
            v.save('item', part)

    return v.new('handover', handover_id, station=station_id, host=host_id,
                 machine=host_id, keep=keep_ids, must_keep=keep_ids,
                 positions=plan, defaulted=defaulted, observation=note,
                 removals=removals, scope=scope_ids, retained=retained_ids,
                 kept_tops=[entry['component'] for entry in plan],
                 state='open', receipts=[])


def receipt(v, id, handover=None, items=None, observation=None, **aliases):
    """Record a recycler destruction receipt and settle the matching handover."""
    receipt_id = text(id)
    handover_value = handover if handover is not None else _pick(aliases, _HANDOVER_KEYS)
    handover_id = text(handover_value)
    listed = _id_list(items if items is not None else _pick(aliases, _ITEM_KEYS),
                      name='receipt items')
    note = observation if observation is not None else _pick(aliases, _NOTE_KEYS)
    note = text(note) if note is not None else None

    record = v.need('handover', handover_id)
    require(record['state'] == 'open',
            f'handover {handover_id} is already settled by receipt '
            f'{record.get("receipts", [])[-1] if record.get("receipts") else "?"}')
    expected = record['scope']
    require(set(listed) == set(expected) and len(listed) == len(expected),
            'receipt numbers must match the exact scope handed over: '
            f'expected {expected}, received {listed}')

    v.new('receipt', receipt_id, handover=handover_id, disposal=handover_id,
          items=listed, observation=note, state='accepted', destroyed=list(expected))

    for item_id in expected:
        part = v.need('item', item_id)
        require(part['state'] == 'disposing' and part.get('handover') == handover_id,
                f'scope item {item_id} is no longer pending destruction for this handover')
        part.update(state='destroyed', destroyed_receipt=receipt_id)
        v.save('item', part)

    record['state'] = 'settled'
    record['receipts'] = [*record.get('receipts', []), receipt_id]
    record['settled_seq'] = v.seq
    v.save('handover', record)
    return v.need('receipt', receipt_id)


def handover_status(v, handover=None, id=None, **aliases):
    """Current (or historical) handover record with its receipts and item states."""
    key = handover if handover is not None else id
    if key is None:
        key = _pick(aliases, _HANDOVER_KEYS)
    handover_id = text(key)
    record = v.need('handover', handover_id)
    receipts = [v.need('receipt', receipt_id) for receipt_id in record.get('receipts', [])]
    involved = sorted(set(record['scope']) | set(record.get('retained', []))
                      | set(record.get('keep', [])))
    items = {item_id: v.need('item', item_id) for item_id in involved}
    return dict(known=v.seq, handover=record, receipts=receipts, items=items)


def disposals(v, station):
    """All handover orders registered at a station."""
    station_id = text(station)
    v.need('station', station_id)
    rows = [record for record in v.all('handover') if record['station'] == station_id]
    return dict(known=v.seq, station=station_id, handovers=rows)


# Descriptive aliases for integrations that name the entry after the module.
disposal = handover
dispose = handover
create_handover = handover
disposal_handover = handover
register_handover = handover

disposal_receipt = receipt
destroy_receipt = receipt
destruction_receipt = receipt
record_receipt = receipt

disposal_status = handover_status
