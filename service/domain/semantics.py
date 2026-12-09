"""Reconstruct address catchments from date windows and parity-aware coverage lines."""
from collections import defaultdict
from datetime import date
import re
import unicodedata

INVARIANT = 'declared_street_bounds_have_one_school_per_address'
PARITIES = ('both', 'even', 'odd')


def address(value):
    from .intake import text
    folded = unicodedata.normalize('NFKC', text(value, 'street', 55)).casefold()
    parts = re.findall(r'[^\W_]+', folded)
    if not parts:
        raise ValueError('street must have a searchable name')
    return ' '.join(parts)


def scope(data):
    return data['scope']


def clean(row):
    from .intake import calendar, identifier, integer, text
    start = calendar(row.get('from'), 'from')
    end = calendar(row.get('until'), 'until')
    if end <= start:
        raise ValueError('school year window is empty or reversed')
    first = integer(row.get('first'), 'first number', 1, 100000)
    last = integer(row.get('last'), 'last number', first, 100000)
    parity = row.get('parity')
    if parity not in PARITIES:
        raise ValueError('parity must be both, even or odd')
    kind = row.get('kind', 'assignment')
    if kind not in ('bounds', 'assignment'):
        raise ValueError('kind must be bounds or assignment')
    school = None if kind == 'bounds' else identifier(row.get('school'), 'school')
    if parity != 'both' and first == last and first % 2 != (parity == 'odd'):
        raise ValueError('address range excludes its only house number')
    return {'scope': identifier(row.get('scope'), 'municipality'), 'street': address(row.get('street')),
            'first': first, 'last': last, 'from': start.isoformat(), 'until': end.isoformat(),
            'parity': parity, 'kind': kind, 'school': school, 'register': text(row.get('register'), 'register')}


def query(data):
    from .intake import calendar, identifier, integer
    return {'scope': identifier(data.get('scope'), 'municipality'), 'street': address(data.get('street')),
            'day': calendar(data.get('day'), 'day').isoformat(), 'number': integer(data.get('number'), 'number', 1, 100000)}


def valid(row, number, day):
    return row['from'] <= day < row['until'] and row['first'] <= number <= row['last'] and (
        row['parity'] == 'both' or (number % 2 == int(row['parity'] == 'odd')))


def search(rows, condition):
    statements = [row for row in rows if row['street'] == condition['street'] and valid(row, condition['number'], condition['day'])]
    matches = [row for row in statements if row['kind'] == 'assignment']
    bounds = [row['id'] for row in statements if row['kind'] == 'bounds']
    schools = {item['school'] for item in matches}
    if not bounds:
        outcome = 'outside_declared_address_bounds'
    elif not schools:
        outcome = 'declared_address_unassigned'
    elif len(schools) > 1:
        outcome = 'catchment_overlap'
    else:
        outcome = 'catchment_located'
    return {'outcome': outcome, 'matches': matches, 'street': condition['street'], 'number': condition['number'],
            'boundary_sources': bounds}


def endpoints(rows, parity):
    numbers = set()
    for row in rows:
        if row['parity'] != 'both' and parity != int(row['parity'] == 'odd'):
            continue
        first = row['first'] + (parity - row['first']) % 2
        last = row['last'] - (row['last'] - parity) % 2
        if first <= last:
            numbers.update((first, last + 2))
    ordered = sorted(numbers)
    return zip(ordered, ordered[1:])


def diagnose(rows):
    by_street = defaultdict(list)
    for row in rows:
        by_street[row['street']].append(row)
    problems = []
    checked = 0
    for street, lines in sorted(by_street.items()):
        days = sorted({row[key] for row in lines for key in ('from', 'until')})
        for start, end in zip(days, days[1:]):
            active = [row for row in lines if row['from'] <= start < row['until']]
            for parity in (0, 1):
                for begin, stop in endpoints(active, parity):
                    seen = [row for row in active if valid(row, begin, start)]
                    plan = [row['id'] for row in seen if row['kind'] == 'bounds']
                    assignments = [row for row in seen if row['kind'] == 'assignment']
                    expectations = len({row['school'] for row in assignments})
                    if plan:
                        duration_days = (date.fromisoformat(end) - date.fromisoformat(start)).days
                        checked += duration_days * ((stop - begin) // 2)
                    if (plan and expectations != 1) or (not plan and expectations):
                        issue = ('unassigned_address_range' if expectations == 0 else 'overlapping_school_assignments') if plan else 'assignment_outside_register_bounds'
                        problems.append({'location': f'{street}/{start}/{parity}/{begin}', 'street': street, 'from': start,
                                         'until': end, 'first': begin, 'last': stop - 2, 'parity': ['even', 'odd'][parity],
                                         'bounds': plan, 'schools': sorted({row['school'] for row in assignments}),
                                         'sources': [row['id'] for row in assignments], 'suspected_cause': issue})
    return checked, problems


def address_neighborhood(db, data):
    from .projection import generation, view
    criteria = query(data)
    current = generation(db, data.get('generation'))
    items = view(db, current, criteria['scope'])
    neighbors = []
    for number in range(max(1, criteria['number'] - 4), min(100000, criteria['number'] + 4) + 1):
        output = search(items, dict(criteria, number=number))
        neighbors.append({'number': number, 'outcome': output['outcome'],
                          'schools': sorted({row['school'] for row in output['matches']})})
    return {'generation': current, 'street': criteria['street'], 'neighbors': neighbors}


def boundary_register(db, data):
    from .projection import generation, view
    criteria = query(data)
    version = generation(db, data.get('generation'))
    rows = [row for row in view(db, version, criteria['scope']) if row['street'] == criteria['street']
            and row['from'] <= criteria['day'] < row['until']]
    coverage = []
    for parity in (0, 1):
        for lower, upper in endpoints(rows, parity):
            active = [row for row in rows if valid(row, lower, criteria['day'])]
            scope_sources = [row['id'] for row in active if row['kind'] == 'bounds']
            if scope_sources:
                districts = sorted({row['school'] for row in active if row['kind'] == 'assignment'})
                coverage.append({'first': lower, 'last': upper - 2, 'parity': ('even', 'odd')[parity],
                                 'schools': districts, 'boundaries': scope_sources})
    return {'generation': version, 'street': criteria['street'], 'day': criteria['day'], 'coverage': coverage}
