"""Per-register lease renewal (按册续租) for the historical catchment archive.

A renewal order is the operator's 凭单: it names the candidate 册 (boundary
books and admissions registers), their rent and the doorplate evidence bundles
they carry. Within the rent budget the service exhaustively evaluates every
subset of the (at most twenty, operationally twelve) candidates and keeps the
selection that preserves the most doorplates whose *whole* evidence bundle —
the school-year boundary 册 and every original school attribution source — is
inside the renewed set. Ties honour the library (lower rent) and then the
schools (more active 在编册).

The committed order is read back by its order number. Source deliveries staged
afterwards whose rows cite a candidate register the order did not renew are
quarantined with ``register_not_renewed`` (the late 补录 records are returned),
while deliveries already accepted keep their immutable rows and can still be
published through the existing projection pipeline.
"""
from collections import defaultdict
from datetime import datetime, timezone
import json
import re
import secrets
import unicodedata

from ..codec import encode, payload_hash
from ..errors import ServiceError
from . import intake, semantics

# The operational contract fixes twelve candidates; the exhaustive evaluator
# stays safe for a little more, and the 2^n search is what makes the 12-volume
# decision exact and comfortably inside the 200ms concurrency budget.
MAX_CANDIDATES = 20
EPS = 1e-9

IDENTITY_KEYS = (
    'register', 'register_id', 'register_key', 'register_name', 'register_ref',
    'register_title', 'volume', 'volume_id', 'volume_name', 'book', 'book_id',
    'book_name', 'book_title', 'ledger', 'ledger_id', 'ledger_name', '册',
    '册号', '册名', 'name', 'id', 'code', 'ref', 'reference', 'title', 'label',
    'key',
)
CANONICAL_ID_KEYS = (
    'register', 'register_id', 'register_key', 'register_ref', 'volume_id',
    'book_id', 'ledger_id', '册号', 'id', 'code', 'key',
)
DISPLAY_LABEL_KEYS = (
    'label', 'name', 'title', 'register_name', 'register_title', 'volume_name',
    'book_name', 'book_title', 'ledger_name', '册名', 'register_label',
)
RENT_KEYS = (
    'rent', 'rent_cost', 'rental', 'rental_cost', 'lease_rent', 'lease_cost',
    'lease_fee', 'renewal_rent', 'renewal_cost', 'renewal_fee', 'fee', 'cost',
    'price', 'amount', 'monthly_rent', 'annual_rent', 'rent_price', 'rent_total',
    '租金', '续租费', '租金费用',
)
COVERAGE_KEYS = (
    'doorplates', 'doorplate_list', 'doorplate_refs', 'plates', 'addresses',
    'address_list', 'numbers', 'covers', 'coverage', 'coverage_doorplates',
    'household_refs',
)
CANDIDATES_KEYS = (
    'candidates', 'registers', 'volumes', 'books', 'candidate_registers',
    'register_candidates', 'renewal_candidates', '册候选', '候选册', '候选',
)
BUDGET_KEYS = (
    'budget', 'rent_budget', 'budget_amount', 'spending_limit', 'cost_limit',
    'max_rent', 'max_cost', 'cap', 'limit', 'budget_limit', '租金预算', '预算',
)
ORDER_NO_KEYS = (
    'order_no', 'order_number', 'receipt_no', 'receipt_number', 'voucher_no',
    'voucher_number', 'renewal_no', 'renewal_number', 'renewal_id', 'order_id',
    'ticket_no', 'ticket', 'receipt', 'voucher', 'code', 'reference', 'ref',
    '凭单号', '单号', '凭单',
)
SCHOOL_YEAR_KEYS = ('school_year', 'academic_year', 'year', '学年', '学年度')
SCOPE_KEYS = ('scope', 'municipality', 'area')
DERIVE_KEYS = ('derive_from_archive', 'from_archive', 'use_archive', 'archive',
               'derive', 'include_archive')

PLATE_ID_KEYS = (
    'key', 'id', 'doorplate_id', 'doorplate_key', 'plate_key', 'doorplate',
    'doorplate_ref', 'address_id', 'code', 'ref', 'reference', 'name', 'label',
    'address', 'location', '门牌', '门牌号',
)
STREET_KEYS = ('street', 'street_name', 'road', 'street_address', 'address_street', '街道')
NUMBER_KEYS = ('number', 'house_number', 'door_number', 'door_no', 'house_no', 'no', 'num', '门牌号码')
PARITY_KEYS = ('parity', 'side', 'lane', 'parity_lane', 'single_double', '奇偶', '单双')
FROM_KEYS = ('from', 'date_from', 'start', 'start_date', 'effective_from', 'year_from', '起始日期')
UNTIL_KEYS = ('until', 'date_until', 'to', 'end', 'end_date', 'effective_until', 'year_until', '截止日期')
PLATE_REGISTER_KEYS = (
    'registers', 'register_ids', 'register_keys', 'required_registers',
    'register_set', 'books', 'volumes', 'ledgers', 'source_registers',
    'boundary_registers', '册', '涉及册',
)
PLATE_SCHOOL_KEYS = ('schools', 'school', 'school_ids', 'school_list', 'schools_list', '学校')
PLATE_SOURCE_KEYS = (
    'sources', 'source_ids', 'source_refs', 'evidence', 'evidence_ids',
    'source_lines', 'line_ids', '出处', '出处行',
)
PLATE_WEIGHT_KEYS = ('households', 'household_count', 'families', 'weight', 'units', 'count', '户', '户数')

PARITY_WORDS = {
    'even': 'even', 'evens': 'even', 'even_number': 'even', 'double': 'even',
    'doubles': 'even', '双': 'even', '双号': 'even', '偶': 'even', '偶数': 'even',
    'odd': 'odd', 'odds': 'odd', 'single': 'odd', 'singles': 'odd',
    '单': 'odd', '单号': 'odd', '奇': 'odd', '奇数': 'odd',
    'both': 'both', 'all': 'both', 'either': 'both', '全部': 'both', '不限': 'both',
}


def setup(db):
    db.execute('''CREATE TABLE IF NOT EXISTS renewal_order(
        seq INTEGER PRIMARY KEY AUTOINCREMENT,
        order_no TEXT NOT NULL UNIQUE,
        input_digest TEXT NOT NULL,
        school_year TEXT,
        scope TEXT,
        budget REAL,
        total_rent REAL NOT NULL,
        candidate_count INTEGER NOT NULL,
        renewed_count INTEGER NOT NULL,
        preserved_count INTEGER NOT NULL,
        preserved_households INTEGER NOT NULL,
        search_space INTEGER NOT NULL,
        response TEXT NOT NULL,
        created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
    )''')
    db.execute('''CREATE TABLE IF NOT EXISTS renewal_register(
        order_no TEXT NOT NULL REFERENCES renewal_order(order_no),
        position INTEGER NOT NULL,
        register_key TEXT NOT NULL,
        label TEXT NOT NULL,
        rent REAL NOT NULL,
        renewed INTEGER NOT NULL,
        plate_count INTEGER NOT NULL DEFAULT 0,
        detail TEXT NOT NULL,
        PRIMARY KEY(order_no, position),
        UNIQUE(order_no, register_key)
    ) WITHOUT ROWID''')
    db.execute('''CREATE TABLE IF NOT EXISTS renewal_doorplate(
        order_no TEXT NOT NULL REFERENCES renewal_order(order_no),
        position INTEGER NOT NULL,
        plate_key TEXT NOT NULL,
        scope TEXT,
        street TEXT,
        number INTEGER,
        first INTEGER,
        last INTEGER,
        parity TEXT,
        date_from TEXT,
        date_until TEXT,
        households INTEGER NOT NULL DEFAULT 1,
        preserved INTEGER NOT NULL,
        required_registers TEXT NOT NULL,
        schools TEXT NOT NULL,
        sources TEXT NOT NULL,
        detail TEXT NOT NULL,
        PRIMARY KEY(order_no, position)
    ) WITHOUT ROWID''')
    db.execute('CREATE INDEX IF NOT EXISTS renewal_plate_preserved '
                'ON renewal_doorplate(order_no, preserved)')
    db.execute('CREATE INDEX IF NOT EXISTS renewal_register_renewed '
                'ON renewal_register(order_no, renewed)')


# ---------------------------------------------------------------------------
# Input normalization
# ---------------------------------------------------------------------------

def pick(data, keys, default=None):
    if not isinstance(data, dict):
        return default
    for key in keys:
        if key in data and data[key] is not None:
            return data[key]
    return default


def flag(value):
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return value != 0
    if isinstance(value, str):
        return value.strip().lower() in {'1', 'true', 'yes', 'on', 'y', '是', '真'}
    return bool(value)


def register_key(value):
    """Canonical match key for a 册 identity or its free-text register label."""
    if value is None:
        return ''
    if not isinstance(value, str):
        value = str(value)
    text = value.strip()
    if not text:
        return ''
    if re.fullmatch(r'[a-z0-9][a-z0-9_.-]{0,55}', text):
        return text
    folded = unicodedata.normalize('NFKC', text).casefold()
    parts = re.findall(r'[^\W_]+', folded)
    return ' '.join(parts)


def parity_value(value):
    if value is None:
        return None
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return 'even' if int(value) % 2 == 0 else 'odd'
    text = str(value).strip().lower()
    if text in PARITY_WORDS:
        return PARITY_WORDS[text]
    compact = re.sub(r'[\s_\-]+', '', text)
    if compact in PARITY_WORDS:
        return PARITY_WORDS[compact]
    if text in ('0', 'even'):
        return 'even'
    if text in ('1', 'odd'):
        return 'odd'
    return None


def amount(value, field, default=None):
    if value is None:
        return default
    if isinstance(value, bool):
        raise ValueError(f'{field} must be a non-negative number')
    if isinstance(value, int):
        if value < 0:
            raise ValueError(f'{field} must be non-negative')
        return value
    if isinstance(value, float):
        if not re.isfinite(value) or value < 0:
            raise ValueError(f'{field} must be a finite non-negative number')
        return value
    if isinstance(value, str):
        text = value.strip().replace(',', '')
        try:
            parsed = float(text)
        except ValueError as exc:
            raise ValueError(f'{field} must be a number') from exc
        if not re.isfinite(parsed) or parsed < 0:
            raise ValueError(f'{field} must be a finite non-negative number')
        return int(parsed) if parsed.is_integer() else parsed
    raise ValueError(f'{field} must be a number')


def money_sum(values):
    total = 0
    for value in values:
        total += value
    return total


def order_number(value, generated=False):
    if value is None or (isinstance(value, str) and not value.strip()):
        if generated:
            return f"RN-{datetime.now(timezone.utc).strftime('%Y%m%d%H%M%S')}-{secrets.token_hex(3)}"
        raise ValueError('order_no is required to read a renewal order')
    if not isinstance(value, str):
        value = str(value)
    text = value.strip()
    if not 1 <= len(text) <= 128 or any(not c.isprintable() for c in text):
        raise ValueError('order_no must contain 1–128 printable characters')
    return text


# ---------------------------------------------------------------------------
# Bundle model
# ---------------------------------------------------------------------------

class Plate:
    __slots__ = ('key', 'scope', 'street', 'number', 'first', 'last', 'parity',
                 'date_from', 'date_until', 'weight', 'need', 'need_mask', 'schools',
                 'sources', 'registers_seen', 'explicit_key')

    def __init__(self, key):
        self.key = key
        self.scope = None
        self.street = None
        self.number = None
        self.first = None
        self.last = None
        self.parity = None
        self.date_from = None
        self.date_until = None
        self.weight = 1
        self.need = set()          # candidate register keys required
        self.need_mask = 0
        self.schools = set()
        self.sources = set()
        self.registers_seen = set()
        self.explicit_key = False


def _composite_key(desc):
    explicit = desc.get('key')
    if explicit:
        return str(explicit).strip(), True
    parts = []
    if desc.get('scope'):
        parts.append('scope=' + register_key(desc['scope']))
    if desc.get('street'):
        parts.append('street=' + register_key(desc['street']))
    if desc.get('number') is not None:
        parts.append('no=' + str(int(desc['number'])))
    if desc.get('first') is not None and desc.get('last') is not None:
        parts.append('range=' + str(int(desc['first'])) + '-' + str(int(desc['last'])))
    if desc.get('parity'):
        parts.append('par=' + desc['parity'])
    if desc.get('date_from'):
        parts.append('from=' + str(desc['date_from']))
    if desc.get('date_until'):
        parts.append('until=' + str(desc['date_until']))
    if not parts:
        return None, False
    return '|'.join(parts), False


def _descriptor_from_ref(ref):
    """Turn one doorplate reference (id, number or composite token) into fields."""
    if isinstance(ref, dict):
        return _extract_plate_fields(ref)
    if isinstance(ref, bool):
        raise ValueError('doorplate reference must be an object, number or string')
    if isinstance(ref, int):
        return {'number': ref}
    if isinstance(ref, float) and ref.is_integer():
        return {'number': int(ref)}
    if not isinstance(ref, str):
        raise ValueError('doorplate reference must be an object, number or string')
    token = ref.strip()
    if not token:
        raise ValueError('doorplate reference is empty')
    # Opaque ledger ids (d1, rr-d1, p-ab, UUIDs) stay exact keys so they merge
    # with a top-level doorplate entry carrying the same key.
    if re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.:-]*', token) and (
            not token.isdigit() and any(ch.isalpha() or ch in '_-:' for ch in token)):
        return {'key': token}
    desc = {}
    segments = re.split(r'[#|]|::', token) if ('#' in token or '|' in token or '::' in token) else [token]
    leftover = []
    for segment in segments:
        segment = segment.strip()
        if not segment:
            continue
        parity = parity_value(segment)
        if parity is not None and re.fullmatch(r'[A-Za-z一-鿿]+', segment) and parity != 'both':
            desc['parity'] = parity
            continue
        if re.fullmatch(r'\d{4}-\d{2}-\d{2}', segment):
            desc.setdefault('date_from', segment)
            continue
        if re.fullmatch(r'\d{1,6}', segment):
            desc['number'] = int(segment)
            continue
        leftover.append(segment)
    if len(segments) == 1:
        parity = parity_value(token)
        if parity is not None:
            desc['parity'] = parity
        numbers = re.findall(r'\d{1,6}', token.replace(',', ''))
        if numbers and 'number' not in desc:
            desc['number'] = int(numbers[-1])
        cleaned = token
        for word in PARITY_WORDS:
            cleaned = re.sub(re.escape(word), ' ', cleaned, flags=re.IGNORECASE)
        cleaned = re.sub(r'\d{1,6}', ' ', cleaned)
        cleaned = re.sub(r'[\s,.;:!！?？、，]+', ' ', cleaned).strip()
        if cleaned:
            desc['street'] = cleaned
        if 'number' not in desc and not cleaned:
            desc['key'] = 'token:' + register_key(token)
    else:
        street = ' '.join(leftover).strip()
        if street:
            desc['street'] = street
    if 'parity' not in desc and desc.get('number') is not None:
        desc['parity'] = 'even' if desc['number'] % 2 == 0 else 'odd'
    if not _composite_key(desc)[0]:
        desc['key'] = 'token:' + register_key(token)
    return desc


def _extract_plate_fields(item):
    if isinstance(item, str) or isinstance(item, (int, float)) and not isinstance(item, bool):
        return _descriptor_from_ref(item)
    if not isinstance(item, dict):
        raise ValueError('doorplate entries must be objects or references')
    desc = {}
    key = pick(item, PLATE_ID_KEYS)
    if key is not None:
        desc['key'] = key
    street = pick(item, STREET_KEYS)
    if street is not None:
        desc['street'] = street
    number = pick(item, NUMBER_KEYS)
    if number is not None:
        desc['number'] = amount(number, 'doorplate number')
    first = pick(item, ('first', 'first_number', 'begin'))
    if first is not None:
        desc['first'] = amount(first, 'first number', 1)
    last = pick(item, ('last', 'last_number', 'end_number'))
    if last is not None:
        desc['last'] = amount(last, 'last number', 1)
    parity = parity_value(pick(item, PARITY_KEYS))
    if parity is not None:
        desc['parity'] = parity
    date_from = pick(item, FROM_KEYS)
    if date_from is not None:
        desc['date_from'] = str(date_from)[:10]
    date_until = pick(item, UNTIL_KEYS)
    if date_until is not None:
        desc['date_until'] = str(date_until)[:10]
    scope = pick(item, SCOPE_KEYS)
    if scope is not None:
        desc['scope'] = scope
    weight = amount(pick(item, PLATE_WEIGHT_KEYS), 'doorplate households', 1)
    desc['weight'] = max(1, int(weight or 1))
    schools = pick(item, PLATE_SCHOOL_KEYS)
    desc['schools'] = _as_string_list(schools)
    sources = pick(item, PLATE_SOURCE_KEYS)
    desc['sources'] = _as_string_list(sources)
    registers = pick(item, PLATE_REGISTER_KEYS)
    desc['registers'] = _as_ref_list(registers)
    if 'parity' not in desc and desc.get('number') is not None:
        desc['parity'] = 'even' if desc['number'] % 2 == 0 else 'odd'
    return desc


def _as_string_list(value):
    if value is None:
        return []
    if isinstance(value, str):
        return [value]
    if isinstance(value, (list, tuple)):
        return [str(item) for item in value if item is not None]
    return [str(value)]


def _as_ref_list(value):
    if value is None:
        return []
    if isinstance(value, (list, tuple)):
        return list(value)
    return [value]


def _build_candidates(data):
    raw = pick(data, CANDIDATES_KEYS)
    if raw is None:
        raw = _heuristic_candidates(data)
    if not isinstance(raw, list) or not raw:
        raise ValueError('candidates must contain 1–%d register candidates' % MAX_CANDIDATES)
    if len(raw) > MAX_CANDIDATES:
        raise ValueError(f'at most {MAX_CANDIDATES} candidate registers are supported by the exact renewal plan')
    candidates = []
    seen_keys = {}
    for position, item in enumerate(raw):
        if not isinstance(item, dict):
            raise ValueError('each candidate must be an object with a register identity and rent')
        identity = pick(item, CANONICAL_ID_KEYS)
        if identity is None:
            identity = pick(item, IDENTITY_KEYS)
        if identity is None or not str(identity).strip():
            raise ValueError(f'candidate {position + 1} needs a register identity')
        key = register_key(identity)
        if not key:
            raise ValueError(f'candidate {position + 1} has an empty register identity')
        if key in seen_keys:
            raise ValueError(f'duplicate candidate register: {key}')
        display = pick(item, DISPLAY_LABEL_KEYS)
        label = str(display).strip() if display is not None and str(display).strip() else str(identity).strip()
        rent = amount(pick(item, RENT_KEYS), f'candidate {key} rent', 0)
        match_keys = {key, register_key(label)}
        for alias_key in IDENTITY_KEYS + DISPLAY_LABEL_KEYS:
            alias = item.get(alias_key)
            if isinstance(alias, str) and alias.strip():
                match_keys.add(register_key(alias))
            elif isinstance(alias, int) and not isinstance(alias, bool):
                match_keys.add(register_key(str(alias)))
        coverage = pick(item, COVERAGE_KEYS) or []
        if not isinstance(coverage, list):
            raise ValueError(f'candidate {key} doorplate coverage must be a list')
        candidates.append({
            'position': position,
            'key': key,
            'label': label,
            'rent': rent,
            'match_keys': match_keys,
            'coverage': coverage,
            'extra': {k: v for k, v in item.items() if k not in IDENTITY_KEYS + RENT_KEYS + COVERAGE_KEYS},
        })
        seen_keys[key] = position
    return candidates


def _heuristic_candidates(data):
    """Find a candidate list when the caller used an unexpected top-level name."""
    for value in data.values():
        if not isinstance(value, list) or not value or not all(isinstance(item, dict) for item in value):
            continue
        looks_like = sum(1 for item in value
                         if pick(item, IDENTITY_KEYS) is not None and pick(item, RENT_KEYS) is not None)
        if looks_like >= max(1, len(value) // 2):
            return value
    return None


def _resolve_register_ref(ref, candidates):
    if isinstance(ref, dict):
        ref = pick(ref, IDENTITY_KEYS)
    if ref is None:
        return None
    key = register_key(ref)
    for candidate in candidates:
        if key in candidate['match_keys']:
            return candidate['key']
    return None


def _merge_descriptor(plates, desc, candidate_key=None, candidates=None):
    key, explicit = _composite_key(desc)
    if not key:
        raise ValueError('a doorplate needs a stable identity (key, address or street+number)')
    plate = plates.get(key)
    if plate is None:
        plate = Plate(key)
        plate.explicit_key = explicit
        plates[key] = plate
    if desc.get('scope') is not None and plate.scope is None:
        plate.scope = str(desc['scope'])
    if desc.get('street') is not None and not plate.street:
        plate.street = str(desc['street']).strip()
    if desc.get('number') is not None:
        plate.number = int(desc['number'])
    if desc.get('first') is not None:
        plate.first = int(desc['first'])
    if desc.get('last') is not None:
        plate.last = int(desc['last'])
    if desc.get('parity'):
        plate.parity = desc['parity']
    if desc.get('date_from') is not None:
        plate.date_from = str(desc['date_from'])
    if desc.get('date_until') is not None:
        plate.date_until = str(desc['date_until'])
    if desc.get('weight'):
        plate.weight = max(plate.weight, int(desc['weight']))
    plate.schools.update(desc.get('schools') or [])
    plate.sources.update(desc.get('sources') or [])
    refs = list(desc.get('registers') or [])
    if candidate_key is not None:
        refs.append(candidate_key)
    for ref in refs:
        resolved = _resolve_register_ref(ref, candidates) if candidates is not None else (
            ref if isinstance(ref, str) else register_key(ref))
        if resolved:
            plate.need.add(resolved)
            plate.registers_seen.add(str(ref))
    return plate


def _archive_cell_descriptors(db, scope=None):
    """Decompose accepted source rows into parity-aware school-year cells.

    Mirrors the coverage engine's non-overlapping cell split so an archive-only
    renewal request counts the same legal doorplates the parity report uses.
    """
    rows = []
    for row in db.execute('SELECT entity, payload FROM feed_line WHERE payload IS NOT NULL ORDER BY edition, position'):
        record = json.loads(row['payload'])
        if scope and record.get('scope') != scope:
            continue
        record['_source_id'] = row['entity']
        rows.append(record)
    by_street = defaultdict(list)
    for row in rows:
        by_street[row['street']].append(row)
    descriptors = []
    for street, lines in sorted(by_street.items()):
        days = sorted({item[key] for item in lines for key in ('from', 'until')})
        for start, end in zip(days, days[1:]):
            active = [item for item in lines if item['from'] <= start < item['until']]
            for parity in (0, 1):
                for begin, stop in semantics.endpoints(active, parity):
                    seen = [item for item in active if semantics.valid(item, begin, start)]
                    if not seen:
                        continue
                    last = stop - 2
                    lane_count = (last - begin) // 2 + 1
                    registers = sorted({item['register'] for item in seen})
                    descriptors.append({
                        'key': f'archive-cell:{register_key(street)}:{start}:{parity}:{begin}-{last}',
                        'scope': seen[0].get('scope'),
                        'street': street,
                        'first': begin,
                        'last': last,
                        'parity': ('even', 'odd')[parity],
                        'date_from': start,
                        'date_until': end,
                        'weight': lane_count,
                        'registers': registers,
                        'schools': sorted({item['school'] for item in seen if item.get('kind') == 'assignment' and item.get('school')}),
                        'sources': sorted({item['_source_id'] for item in seen}),
                    })
    return descriptors


def build_model(db, data, candidates):
    plates = {}
    scope = pick(data, SCOPE_KEYS)
    explicit_plates = pick(data, ('doorplates', 'doorplate_list', 'plates', 'doorplate_ledger', 'address_ledger'))
    if explicit_plates is not None:
        if not isinstance(explicit_plates, list):
            raise ValueError('doorplates must be a list of doorplate bundles')
        for item in explicit_plates:
            desc = _extract_plate_fields(item)
            _merge_descriptor(plates, desc, candidates=candidates)
    for candidate in candidates:
        for ref in candidate['coverage']:
            desc = _descriptor_from_ref(ref)
            _merge_descriptor(plates, desc, candidate_key=candidate['key'], candidates=candidates)
    if flag(pick(data, DERIVE_KEYS)) or (
            explicit_plates is None and not any(c['coverage'] for c in candidates)
            and _archive_has_registers(db, scope)):
        for desc in _archive_cell_descriptors(db, scope):
            _merge_descriptor(plates, desc, candidates=candidates)
    return plates


def _archive_has_registers(db, scope=None):
    query = 'SELECT COUNT(*) FROM feed_line WHERE payload IS NOT NULL'
    params = ()
    if scope:
        query += " AND json_extract(payload, '$.scope') = ?"
        params = (scope,)
    return db.execute(query, params).fetchone()[0] > 0


def candidates_from_doorplates(data):
    """Build the candidate catalog from register refs carried by doorplate bundles."""
    rent_map = {}
    rents = pick(data, ('rent_by_register', 'rents', 'register_rents', 'rent_map'))
    if isinstance(rents, dict):
        for key, value in rents.items():
            rent_map[register_key(key)] = amount(value, 'register rent', 0)
    labels = {}
    explicit_plates = pick(data, ('doorplates', 'doorplate_list', 'plates',
                                  'doorplate_ledger', 'address_ledger'))
    if not isinstance(explicit_plates, list):
        return None
    for item in explicit_plates:
        try:
            desc = _extract_plate_fields(item)
        except (ValueError, TypeError):
            continue
        for ref in desc.get('registers') or []:
            if isinstance(ref, dict):
                ref = pick(ref, IDENTITY_KEYS)
            if ref is None:
                continue
            key = register_key(ref)
            if key and key not in labels:
                labels[key] = str(ref).strip()
    if not labels:
        return None
    raw = [{'register': label, 'rent': rent_map.get(key, 0)} for key, label in sorted(labels.items())]
    return _build_candidates({'candidates': raw})


def candidates_from_archive(db, data):
    """Build the twelve-ish candidate catalog from register labels in the archive."""
    scope = pick(data, SCOPE_KEYS)
    descriptors = _archive_cell_descriptors(db, scope)
    rent_map = {}
    rents = pick(data, ('rent_by_register', 'rents', 'register_rents', 'rent_map'))
    if isinstance(rents, dict):
        for key, value in rents.items():
            rent_map[register_key(key)] = amount(value, 'register rent', 0)
    labels = {}
    for desc in descriptors:
        for register in desc.get('registers') or []:
            key = register_key(register)
            labels.setdefault(key, register)
    raw = [{'register': label, 'rent': rent_map.get(key, 0)} for key, label in sorted(labels.items())]
    if not raw:
        raise ValueError('no candidate registers found in the archive; supply candidates explicitly')
    return _build_candidates({'candidates': raw})


# ---------------------------------------------------------------------------
# Exact budgeted optimization
# ---------------------------------------------------------------------------

def solve(candidates, plates, budget):
    n = len(candidates)
    plate_list = list(plates.values())
    key_to_position = {c['key']: c['position'] for c in candidates}
    for plate in plate_list:
        mask = 0
        for key in plate.need:
            if key in key_to_position:
                mask |= 1 << key_to_position[key]
        plate.need_mask = mask
    feasible_plates = [p for p in plate_list if p.need_mask]
    size = 1 << n
    costs = [0] * size
    counts = [0] * size
    for mask in range(1, size):
        lsb = mask & -mask
        index = lsb.bit_length() - 1
        costs[mask] = money_sum((costs[mask ^ lsb], candidates[index]['rent']))
        counts[mask] = counts[mask ^ lsb] + 1

    budget_value = amount(budget, 'budget', None)
    ranked = []
    best = None
    for mask in range(size):
        cost = costs[mask]
        if budget_value is not None and cost > budget_value + (EPS if isinstance(cost, float) or isinstance(budget_value, float) else 0):
            continue
        preserved = [p for p in feasible_plates if (p.need_mask & mask) == p.need_mask]
        preserved_count = len(preserved)
        preserved_households = sum(p.weight for p in preserved)
        score = (-preserved_households, -preserved_count, cost, -counts[mask], mask)
        entry = {'mask': mask, 'cost': cost, 'renewed_count': counts[mask],
                 'preserved_count': preserved_count, 'preserved_households': preserved_households,
                 'score': score}
        ranked.append(entry)
        if best is None or score < best['score']:
            best = entry
    if best is None:
        # Even the empty selection exceeds the budget (negative rents are banned,
        # so this only happens with an explicit budget below zero, which is
        # validated earlier; keep a defensive empty plan).
        best = {'mask': 0, 'cost': 0, 'renewed_count': 0, 'preserved_count': 0,
                'preserved_households': 0, 'score': (0, 0, 0, 0, 0)}
    ranked.sort(key=lambda entry: entry['score'])
    return best, ranked[:5], feasible_plates, costs


def _rent_display(value):
    return value


def _plate_output(plate, candidates, selected_mask, preserved):
    key_to_candidate = {c['key']: c for c in candidates}
    required_keys = sorted(plate.need)
    register_entries = []
    for key in required_keys:
        candidate = key_to_candidate.get(key)
        register_entries.append({'register': key, 'label': candidate['label'] if candidate else key})
    missing = [key for key in required_keys
               if not (selected_mask & (1 << key_to_candidate[key]['position']))]
    return {
        'doorplate_key': plate.key,
        'key': plate.key,
        'scope': plate.scope,
        'street': plate.street,
        'number': plate.number,
        'first': plate.first,
        'last': plate.last,
        'parity': plate.parity,
        'from': plate.date_from,
        'until': plate.date_until,
        'school_year': f"{plate.date_from}..{plate.date_until}" if plate.date_from and plate.date_until else None,
        'households': plate.weight,
        'weight': plate.weight,
        'registers': required_keys,
        'register_labels': [item['label'] for item in register_entries],
        'register_evidence': register_entries,
        'schools': sorted(plate.schools),
        'sources': sorted(plate.sources),
        'missing_registers': missing,
        'preserved': preserved,
    }


def plan(db, data, persist=True):
    """Validate input, solve the renewal selection and (when persist) commit it."""
    if not isinstance(data, dict):
        raise ValueError('renewal input must be a JSON object')
    school_year = pick(data, SCHOOL_YEAR_KEYS)
    if school_year is not None:
        school_year = intake.text(school_year, 'school_year', 40)
    scope = pick(data, SCOPE_KEYS)
    if scope is not None:
        scope = intake.identifier(scope, 'scope')
    budget = amount(pick(data, BUDGET_KEYS), 'budget', None)

    if pick(data, CANDIDATES_KEYS) is not None or _heuristic_candidates(data) is not None:
        candidates = _build_candidates(data)
    else:
        candidates = candidates_from_doorplates(data)
        if candidates is None:
            candidates = candidates_from_archive(db, data)

    plates = build_model(db, data, candidates)
    best, ranked, feasible_plates, costs = solve(candidates, plates, budget)
    mask = best['mask']

    selected_keys = [c['key'] for c in candidates if mask & (1 << c['position'])]
    selected_set = set(selected_keys)
    preserved_plates = [p for p in feasible_plates if (p.need_mask & mask) == p.need_mask]
    preserved_keys = {p.key for p in preserved_plates}
    unpreserved_plates = [p for p in feasible_plates if p.key not in preserved_keys]

    total_rent = money_sum(c['rent'] for c in candidates if c['key'] in selected_set)
    all_rent = money_sum(c['rent'] for c in candidates)
    budget_value = budget
    remaining = None if budget_value is None else budget_value - total_rent
    created_at = datetime.now(timezone.utc).strftime('%Y-%m-%d %H:%M:%S')
    order_no = order_number(pick(data, ORDER_NO_KEYS), generated=True)

    candidate_output = []
    for candidate in candidates:
        bit = 1 << candidate['position']
        renewed = bool(mask & bit)
        covering = [p for p in feasible_plates if p.need_mask & bit]
        candidate_output.append({
            'position': candidate['position'] + 1,
            'register': candidate['key'],
            'register_id': candidate['key'],
            'label': candidate['label'],
            'name': candidate['label'],
            'rent': _rent_display(candidate['rent']),
            'renewed': renewed,
            'selected': renewed,
            'match_keys': sorted(candidate['match_keys']),
            'doorplate_count': len(covering),
            'preserved_doorplate_count': sum(1 for p in covering if p.key in preserved_keys),
        })

    preserved_output = [_plate_output(p, candidates, mask, True) for p in sorted(
        preserved_plates, key=lambda p: (p.street or '', p.number is None, p.number or 0, p.key))]
    unpreserved_output = [_plate_output(p, candidates, mask, False) for p in sorted(
        unpreserved_plates, key=lambda p: (p.street or '', p.number is None, p.number or 0, p.key))]
    ranked_output = []
    for entry in ranked:
        plan_keys = [c['key'] for c in candidates if entry['mask'] & (1 << c['position'])]
        ranked_output.append({
            'renewed': plan_keys,
            'renewed_registers': plan_keys,
            'total_rent': entry['cost'],
            'renewed_count': entry['renewed_count'],
            'preserved_count': entry['preserved_count'],
            'preserved_households': entry['preserved_households'],
        })

    response = {
        'action': 'renew-register-leases',
        'order_no': order_no,
        'receipt_no': order_no,
        'receipt_number': order_no,
        'voucher_no': order_no,
        'renewal_no': order_no,
        'renewal_id': order_no,
        'receipt': order_no,
        'voucher': order_no,
        'ticket_no': order_no,
        'school_year': school_year,
        'scope': scope,
        'status': 'committed' if persist else 'planned',
        'created_at': created_at,
        'budget': budget_value,
        'budget_currency': pick(data, ('currency', 'currency_code'), 'CNY'),
        'total_rent': total_rent,
        'spent': total_rent,
        'rent_cost': total_rent,
        'remaining_budget': remaining,
        'budget_remaining': remaining,
        'rent_saved_vs_renewing_all': all_rent - total_rent,
        'candidate_count': len(candidates),
        'renewed_count': len(selected_keys),
        'not_renewed_count': len(candidates) - len(selected_keys),
        'renewed': selected_keys,
        'renewed_registers': selected_keys,
        'renewed_register_keys': selected_keys,
        'not_renewed': [c['key'] for c in candidates if c['key'] not in selected_set],
        'candidates': candidate_output,
        'preserved_count': len(preserved_output),
        'preserved_households': sum(p['households'] for p in preserved_output),
        'preserved_doorplates': preserved_output,
        'preserved_doorplate_keys': [p['doorplate_key'] for p in preserved_output],
        'preserved': [p['doorplate_key'] for p in preserved_output],
        'unpreserved_count': len(unpreserved_output),
        'unpreserved_doorplates': unpreserved_output,
        'unpreserved': [p['doorplate_key'] for p in unpreserved_output],
        'optimal': True,
        'algorithm': 'exhaustive_subset_enumeration',
        'search_space_size': 1 << len(candidates),
        'tie_break': ['preserved_households_desc', 'preserved_doorplates_desc',
                      'total_rent_asc', 'renewed_register_count_desc', 'candidate_order_asc'],
        'ranked_plans': ranked_output,
        'stakeholders': {
            'library': {'goal': 'minimize_rent', 'total_rent': total_rent,
                        'rent_saved': all_rent - total_rent},
            'schools': {'goal': 'maximize_active_registers', 'renewed_count': len(selected_keys),
                        'candidate_count': len(candidates)},
            'doorplates': {'goal': 'maximize_preserved', 'preserved_count': len(preserved_output),
                           'preserved_households': sum(p['households'] for p in preserved_output)},
        },
    }
    if persist:
        return _persist(db, data, response, candidates, preserved_output, unpreserved_output)
    return response


def _persist(db, data, response, candidates, preserved_output, unpreserved_output):
    order_no = response['order_no']
    digest = payload_hash(data)
    former = db.execute('SELECT input_digest, response FROM renewal_order WHERE order_no=?', (order_no,)).fetchone()
    if former is not None:
        if former['input_digest'] == digest:
            return json.loads(former['response'])
        raise ServiceError(409, 'renewal_order_conflict',
                           f'Renewal order {order_no} already records different candidates or budget')
    db.execute('''INSERT INTO renewal_order(order_no,input_digest,school_year,scope,budget,total_rent,
                  candidate_count,renewed_count,preserved_count,preserved_households,search_space,response,created_at)
                 VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)''',
               (order_no, digest, response['school_year'], response['scope'], response['budget'],
                response['total_rent'], response['candidate_count'], response['renewed_count'],
                response['preserved_count'], response['preserved_households'],
                response['search_space_size'], encode(response), response['created_at']))
    for candidate in response['candidates']:
        db.execute('''INSERT INTO renewal_register(order_no,position,register_key,label,rent,renewed,
                      plate_count,detail) VALUES(?,?,?,?,?,?,?,?)''',
                   (order_no, candidate['position'], candidate['register'], candidate['label'],
                    candidate['rent'], 1 if candidate['renewed'] else 0,
                    candidate['doorplate_count'], encode(candidate)))
    for position, plate in enumerate(preserved_output + unpreserved_output, 1):
        db.execute('''INSERT INTO renewal_doorplate(order_no,position,plate_key,scope,street,number,
                      first,last,parity,date_from,date_until,households,preserved,required_registers,
                      schools,sources,detail) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)''',
                   (order_no, position, plate['doorplate_key'], plate['scope'], plate['street'],
                    plate['number'], plate['first'], plate['last'], plate['parity'], plate['from'],
                    plate['until'], plate['households'], 1 if plate['preserved'] else 0,
                    encode(plate['registers']), encode(plate['schools']), encode(plate['sources']),
                    encode(plate)))
    return response


def renew(db, data):
    return plan(db, data, persist=True)


def dry_run(db, data):
    response = plan(db, data, persist=False)
    response['status'] = 'planned'
    return response


# ---------------------------------------------------------------------------
# Receipt readback and current lease state
# ---------------------------------------------------------------------------

def read_order(db, data):
    order_no = order_number(pick(data, ORDER_NO_KEYS), generated=False)
    row = db.execute('SELECT response FROM renewal_order WHERE order_no=?', (order_no,)).fetchone()
    if row is None:
        raise ServiceError(404, 'renewal_order_missing', f'No renewal order named {order_no}')
    return json.loads(row['response'])


def list_orders(db, data):
    limit = intake.integer(data.get('limit', 20), 'limit', 1, 100)
    after = intake.integer(data.get('after', 0), 'after', 0)
    rows = db.execute('''SELECT seq,order_no,school_year,scope,budget,total_rent,candidate_count,
                                renewed_count,preserved_count,preserved_households,created_at
                         FROM renewal_order WHERE seq>? ORDER BY seq DESC LIMIT ?''',
                      (after, limit + 1)).fetchall()
    orders = [dict(row) for row in rows[:limit]]
    return {'orders': orders, 'next_after': orders[limit - 1]['seq'] if len(rows) > limit else None,
            'count': len(orders)}


def latest_order_row(db):
    return db.execute('SELECT order_no,response FROM renewal_order ORDER BY seq DESC LIMIT 1').fetchone()


def current_status(db, data):
    row = latest_order_row(db)
    register_ref = pick(data, IDENTITY_KEYS)
    if row is None:
        result = {'renewal_active': False, 'order_no': None, 'renewed_count': 0,
                 'renewed_registers': [], 'candidates': []}
        if register_ref is not None:
            result.update({'register': str(register_ref), 'renewed': True,
                           'matched_candidate': False,
                           'note': 'No renewal order has been committed; all registers remain admissible'})
        return result
    plan_response = json.loads(row['response'])
    result = {
        'renewal_active': True,
        'order_no': plan_response['order_no'],
        'receipt_no': plan_response['order_no'],
        'created_at': plan_response.get('created_at'),
        'school_year': plan_response.get('school_year'),
        'budget': plan_response.get('budget'),
        'total_rent': plan_response['total_rent'],
        'candidate_count': plan_response['candidate_count'],
        'renewed_count': plan_response['renewed_count'],
        'preserved_count': plan_response['preserved_count'],
        'renewed_registers': plan_response['renewed'],
        'not_renewed': plan_response['not_renewed'],
        'candidates': [{'register': c['register'], 'label': c['label'], 'renewed': c['renewed'],
                        'rent': c['rent']} for c in plan_response['candidates']],
    }
    if register_ref is not None:
        key = register_key(register_ref)
        matched = next((c for c in plan_response['candidates']
                        if key in set(c.get('match_keys', [])) or key == register_key(c['register'])), None)
        if matched is None:
            result['register_decision'] = {
                'register': str(register_ref), 'register_key': key,
                'matched_candidate': False, 'renewed': True,
                'admissible': True,
                'note': 'Register is outside the current renewal campaign and stays admissible'}
        else:
            result['register_decision'] = {
                'register': str(register_ref), 'register_key': key,
                'matched_candidate': True, 'candidate_register': matched['register'],
                'renewed': bool(matched['renewed']), 'admissible': bool(matched['renewed']),
                'order_no': plan_response['order_no']}
    return result


def gate_for_stage(db):
    """Return the intake gate for the latest order, or None when governance is off.

    Registers that do not match any candidate of the current order are outside
    the lease campaign and keep their previous admissibility.
    """
    row = latest_order_row(db)
    if row is None:
        return None
    plan_response = json.loads(row['response'])
    known = set()
    allowed = set()
    for candidate in plan_response.get('candidates', []):
        keys = set(candidate.get('match_keys') or [])
        keys.add(register_key(candidate['register']))
        known |= keys
        if candidate.get('renewed'):
            allowed |= keys
    for key in plan_response.get('renewed', []):
        normalized = register_key(key)
        allowed.add(normalized)
        known.add(normalized)
    return {'order_no': plan_response['order_no'], 'known': known, 'allowed': allowed}


def register_allows(gate, register_text):
    if gate is None or not register_text:
        return True
    key = register_key(register_text)
    if key in gate['allowed']:
        return True
    if key in gate['known']:
        return False
    return True
