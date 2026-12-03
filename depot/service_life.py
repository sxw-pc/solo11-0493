"""Service-life accounting for life-limited, directly installed components.

Usage follows the physical item number across every installation tenure, while
issue decisions look at the components currently fitted to the reserved unit.
Hosts register closed service periods (whole days, half-open ranges) and meter
vouchers that state cumulative integer running hours over a day range. A set of
vouchers is valid only when one daily usage value per host-day (0..24 hours)
can explain every voucher at once.
"""
from datetime import date, timedelta

from .store import Rule, day, require, text

DAY = timedelta(days=1)
MAX_DAILY_HOURS = 24


def _hours(value, name):
    require(isinstance(value, int) and not isinstance(value, bool) and value > 0,
            f'{name} must be a positive integer of hours')
    return value


def life_limit_of(v, item):
    matches = [record for record in v.all('life_limit') if record['item'] == item]
    return matches[0] if matches else None


def register_life_limit(v, id, item, hours):
    part = v.need('item', item)
    require(part['state'] not in ('consumed', 'lost', 'split'), 'item is past service')
    require(life_limit_of(v, item) is None, 'service life already registered for item')
    return v.new('life_limit', id, item=item, cap=_hours(hours, 'hours'))


def periods_of(v, host):
    periods = [record for record in v.all('service_period') if record['host'] == host]
    return sorted(periods, key=lambda record: (record['start'], record['end']))


def register_service_period(v, id, host, start, end):
    v.need('item', host)
    start, end = day(start), day(end)
    require(start < end, 'service period must span at least one day')
    for record in periods_of(v, host):
        require(start >= record['end'] or end <= record['start'],
                'service periods for one host must not overlap')
    return v.new('service_period', id, host=host, start=start, end=end)


def valid_readings(v, host):
    records = [record for record in v.all('meter_reading') if record['host'] == host]
    superseded = {record['supersedes'] for record in records if record['supersedes']}
    return [record for record in records if record['id'] not in superseded]


def _iter_days(start, end):
    current = date.fromisoformat(start)
    finish = date.fromisoformat(end)
    while current < finish:
        yield current.isoformat()
        current += DAY


def register_meter_reading(v, id, host, start, end, hours, supersedes=None):
    v.need('item', host)
    start, end = day(start), day(end)
    require(start < end, 'reading must span at least one day')
    covered = list(_iter_days(start, end))
    periods = periods_of(v, host)
    require(any(record['start'] <= start and end <= record['end'] for record in periods),
            'reading range must fall inside a registered service period')
    require(isinstance(hours, int) and not isinstance(hours, bool)
            and 0 <= hours <= MAX_DAILY_HOURS * len(covered),
            'hours must be an integer between 0 and 24 per covered day')
    candidate = dict(id=text(id), host=host, start=start, end=end, hours=hours,
                     supersedes=supersedes)
    require(v.get('meter_reading', id) is None, 'reading ID already exists')
    if supersedes is not None:
        previous = v.need('meter_reading', supersedes)
        require(previous['host'] == host, 'superseded reading belongs to another host')
        active = {record['id'] for record in valid_readings(v, host)}
        require(supersedes in active, 'superseded reading is no longer valid')
        candidate['supersedes'] = text(supersedes)
    trial = [record for record in valid_readings(v, host) if record['id'] != supersedes]
    trial.append(candidate)
    model = HostUsage.build(periods, trial)
    require(model.feasible, 'vouchers cannot be explained by one set of daily usages')
    return v.new('meter_reading', id, host=host, start=start, end=end, hours=hours,
                 supersedes=candidate['supersedes'])


class _DSU:
    """Weighted union-find over prefix-sum nodes: value[x] = value[root] + delta[x]."""

    def __init__(self, size):
        self.parent = list(range(size))
        self.delta = [0] * size

    def find(self, x):
        if self.parent[x] == x:
            return x, 0
        root, offset = self.find(self.parent[x])
        offset += self.delta[x]
        self.parent[x], self.delta[x] = root, offset
        return root, offset

    def relate(self, a, b, difference):
        """Record value[b] - value[a] = difference. Returns False on contradiction."""
        root_a, delta_a = self.find(a)
        root_b, delta_b = self.find(b)
        if root_a == root_b:
            return delta_b - delta_a == difference
        # value[root_b] = value[root_a] + difference + delta_a - delta_b
        self.parent[root_b] = root_a
        self.delta[root_b] = difference + delta_a - delta_b
        return True


class HostUsage:
    """Constraint system for one host: voucher equalities and 0..24 daily bounds.

    Prefix-sum nodes are the sorted boundary dates (service days plus every
    voucher start/end). A day edge joins each boundary date to the next day;
    when a voucher boundary skips calendar days, the edge is unconstrained
    outside registered periods and carries no 0..24 bound.
    """

    def __init__(self, host, days, readings, closes=None):
        self.host = host
        self.days = sorted(set(days))
        self.readings = readings
        day_set = set(self.days)
        self.boundaries = sorted({*day_set, *(record['start'] for record in readings),
                                  *(record['end'] for record in readings),
                                  *(closes or ())})
        position = {each: index for index, each in enumerate(self.boundaries)}
        size = len(self.boundaries)
        dsu = _DSU(size)
        self.feasible = True
        for record in readings:
            if record['start'] not in position or record['end'] not in position:
                self.feasible = False
                break
            if not dsu.relate(position[record['start']], position[record['end']],
                              record['hours']):
                self.feasible = False
                break
        if self.feasible:
            for index, each in enumerate(self.boundaries[:-1]):
                next_day = (date.fromisoformat(each) + DAY).isoformat()
                if next_day != self.boundaries[index + 1] or each not in day_set:
                    continue
                root_a, delta_a = dsu.find(index)
                root_b, delta_b = dsu.find(index + 1)
                if root_a == root_b and not (0 <= delta_b - delta_a <= MAX_DAILY_HOURS):
                    self.feasible = False
                    break
        if self.feasible and not self._quotient_feasible(dsu):
            self.feasible = False
        self.dsu = dsu

    def _quotient_edges(self, dsu):
        """Difference constraints on prefix-sum equality classes.

        A day edge between classes ra, rb with intra-class delta d gives
        -d <= Y_rb - Y_ra <= 24-d, encoded as shortest-path edges rb->ra (d)
        and ra->rb (24-d).
        """
        edges = []
        for node_a, node_b in self._day_edges():
            root_a, delta_a = dsu.find(node_a)
            root_b, delta_b = dsu.find(node_b)
            if root_a != root_b:
                daily_delta = delta_b - delta_a
                edges.append((root_a, root_b, MAX_DAILY_HOURS - daily_delta))
                edges.append((root_b, root_a, daily_delta))
        return edges

    def _quotient_feasible(self, dsu):
        """Bellman-Ford from a super-source: feasible iff no negative cycle."""
        roots = list({dsu.find(node)[0] for node in range(len(self.boundaries))})
        edges = self._quotient_edges(dsu)
        distance = {root: 0 for root in roots}
        for _ in range(len(roots) - 1):
            changed = False
            for u, target, cost in edges:
                if distance[u] + cost < distance[target]:
                    distance[target] = distance[u] + cost
                    changed = True
            if not changed:
                return True
        for u, target, cost in edges:
            if distance[u] + cost < distance[target]:
                return False
        return True

    @staticmethod
    def build(periods, readings):
        days, closes = [], []
        for record in periods:
            days.extend(_iter_days(record['start'], record['end']))
            closes.append(record['end'])
        return HostUsage(periods[0]['host'] if periods else None,
                         sorted(set(days)), readings, closes)

    @staticmethod
    def for_host(v, host):
        return HostUsage.build(periods_of(v, host), valid_readings(v, host))

    def _day_edges(self):
        """(node_a, node_b, delta sign) for calendar-day edges among boundaries."""
        position = {each: index for index, each in enumerate(self.boundaries)}
        result = []
        day_set = set(self.days)
        for index, each in enumerate(self.boundaries[:-1]):
            next_day = (date.fromisoformat(each) + DAY).isoformat()
            if next_day == self.boundaries[index + 1] and each in day_set:
                result.append((index, index + 1))
        return result

    def _flow_cost(self, demand):
        """Dual min-cost flow over equality classes of the prefix-sum variables.

        For each calendar-day edge with fixed intra-class delta d, the forward
        edge costs 24-d and the reverse edge d, both unlimited. Negative costs
        can occur, so Bellman-Ford shortest paths are used.
        """
        roots = {self.dsu.find(node)[0] for node in range(len(self.boundaries))}
        demand = {root: amount for root, amount in demand.items() if amount}
        edges = self._quotient_edges(self.dsu)
        total = 0
        inf = 10 ** 12
        while any(amount < 0 for amount in demand.values()):
            source = next(root for root, amount in demand.items() if amount < 0)
            distance = {source: 0}
            for sweep in range(len(roots)):
                changed = False
                for u, target, cost in edges:
                    if u in distance and distance[u] + cost < distance.get(target, inf):
                        distance[target] = distance[u] + cost
                        changed = True
                if not changed:
                    break
                if sweep == len(roots) - 1:
                    raise Rule('service-life constraints contain a negative cycle')
            targets = [root for root, amount in demand.items() if amount > 0]
            if not targets or any(root not in distance for root in targets):
                raise Rule('service-life constraints cannot balance usage extremes')
            target = min(targets, key=lambda root: distance[root])
            moved = min(-demand[source], demand[target])
            total += moved * distance[target]
            demand[source] += moved
            demand[target] -= moved
            if demand[source] == 0:
                del demand[source]
            if target in demand and demand[target] == 0:
                del demand[target]
        return total

    def bounds(self, selected):
        """Return (minimum, maximum) feasible total hours over the selected days."""
        selected = sorted(set(selected))
        if not selected:
            return 0, 0
        position = {each: index for index, each in enumerate(self.boundaries)}
        constant, coefficients = 0, {}
        for each in selected:
            next_day = (date.fromisoformat(each) + DAY).isoformat()
            require(each in position and next_day in position,
                    'selected day lacks a registered service period')
            root_lo, delta_lo = self.dsu.find(position[each])
            root_hi, delta_hi = self.dsu.find(position[next_day])
            constant += delta_hi - delta_lo
            coefficients[root_hi] = coefficients.get(root_hi, 0) + 1
            coefficients[root_lo] = coefficients.get(root_lo, 0) - 1
        maximum = constant + self._flow_cost(dict(coefficients))
        minimum = constant - self._flow_cost({root: -amount for root, amount
                                               in coefficients.items()})
        return minimum, maximum


def _tenure_days(v, record):
    """Service days inside registered periods that belong to one installation."""
    following = [other['effective'] for other in v.all('installation')
                 if other['host'] == record['host'] and other['slot'] == record['slot']
                 and other['effective'] > record['effective']]
    finish = min(following) if following else None
    days = []
    for period in periods_of(v, record['host']):
        start = max(period['start'], record['effective'])
        end = period['end'] if finish is None else min(period['end'], finish)
        if start < end:
            days.extend(_iter_days(start, end))
    return sorted(set(days))


def _segments(v, item):
    records = sorted((record for record in v.all('installation')
                      if record['component'] == item), key=lambda record: record['effective'])
    segments = []
    for record in records:
        days = _tenure_days(v, record)
        if not days:
            continue
        segments.append(dict(installation=record['id'], host=record['host'], slot=record['slot'],
                             effective=record['effective'], days=days))
    return segments


def assess_component(v, item):
    """Provable usage of one life-limited item across every installation tenure."""
    limit = life_limit_of(v, item)
    require(limit is not None, 'item has no registered service life')
    segments = _segments(v, item)
    models = {}
    joint_min = joint_max = segment_max = 0
    by_host = {}
    for segment in segments:
        host = segment['host']
        if host not in models:
            models[host] = HostUsage.for_host(v, host)
            by_host[host] = []
        by_host[host].extend(segment['days'])
    for segment in segments:
        model = models[segment['host']]
        low, high = model.bounds(segment['days'])
        segment['min_hours'], segment['max_hours'] = low, high
        segment_max += high
        span = set(segment['days'])
        segment['vouchers'] = [record['id'] for record in valid_readings(v, segment['host'])
                               if any(day in span for day
                                      in _iter_days(record['start'], record['end']))]
        segment['proof_missing'] = not any(
            set(_iter_days(record['start'], record['end'])) <= span
            for record in valid_readings(v, segment['host']))
    for host, host_days in by_host.items():
        low, high = models[host].bounds(host_days)
        joint_min += low
        joint_max += high
    vouchers = []
    for host in models:
        vouchers.extend(dict(id=record['id'], start=record['start'], end=record['end'],
                             hours=record['hours'], supersedes=record['supersedes'])
                        for record in valid_readings(v, host))
    return dict(item=item, cap=limit['cap'], segments=segments,
                joint_min=joint_min, joint_max=joint_max, segment_max=segment_max,
                segment_remaining=limit['cap'] - segment_max,
                joint_remaining=limit['cap'] - joint_max, vouchers=vouchers)


def fitted_life_components(v, machine):
    """Life-limited components fitted directly onto the machine."""
    from .repairs import installed_components
    direct = {part['id'] for part in v.all('item')
              if part['state'] == 'installed' and part['host'] == machine}
    return [part['id'] for part in installed_components(v, machine)
            if part['id'] in direct and life_limit_of(v, part['id'])]


def evaluate_issue(v, machine, requested, certification):
    """Certify a consume line against the components currently fitted."""
    require(certification in ('segment', 'joint'), 'invalid certification mode')
    components = [assess_component(v, item) for item in fitted_life_components(v, machine)]
    allowed = True
    for assessment in components:
        used = assessment['joint_max'] if certification == 'joint' else assessment['segment_max']
        remaining = assessment['cap'] - used
        assessment['certified_used'] = used
        assessment['remaining'] = remaining
        assessment['accepted'] = remaining >= requested
        allowed = allowed and assessment['accepted']
    return dict(machine=machine, requested_hours=requested, certification=certification,
                allowed=allowed, components=components)


def service_life(v, host):
    v.need('item', host)
    return dict(host=host, known=v.seq,
                periods=[dict(id=record['id'], start=record['start'], end=record['end'])
                         for record in periods_of(v, host)],
                readings=sorted((dict(id=record['id'], start=record['start'], end=record['end'],
                                      hours=record['hours'], supersedes=record['supersedes'])
                                 for record in valid_readings(v, host)), key=lambda record: record['id']),
                components=sorted((assess_component(v, item)
                                   for item in fitted_life_components(v, host)),
                                  key=lambda record: record['item']))
