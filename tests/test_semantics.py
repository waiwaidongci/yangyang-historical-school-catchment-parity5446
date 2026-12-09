import unittest

from service.domain import semantics


def unit(identity, **changes):
    raw = {'scope': 'ward', 'street': 'Basin Street', 'first': 2, 'last': 9, 'parity': 'both',
           'school': 'central', 'register': 'boundary folio 7', 'from': '1967-09-01', 'until': '1968-09-01'}
    return dict(semantics.clean(raw | changes), id=identity)


class CatchmentTests(unittest.TestCase):
    def test_adjacent_even_and_odd_assignment_is_not_overlap(self):
        rows = [unit('bounds', kind='bounds'), unit('even', parity='even'), unit('odd', parity='odd', school='other')]
        checked, issues = semantics.diagnose(rows)
        self.assertEqual(checked, 8 * 366)
        self.assertEqual(issues, [])

    def test_unassigned_segment_returns_only_its_own_parity(self):
        rows = [unit('bounds', kind='bounds'), unit('even', parity='even')]
        _, issues = semantics.diagnose(rows)
        self.assertEqual((issues[0]['first'], issues[0]['last'], issues[0]['parity']), (3, 9, 'odd'))

    def test_two_distinct_schools_do_overlap_for_shared_numbers(self):
        rows = [unit('bounds', kind='bounds'), unit('assigned'), unit('duplicate', parity='even', school='second')]
        _, issues = semantics.diagnose(rows)
        self.assertEqual(issues[0]['suspected_cause'], 'overlapping_school_assignments')
        self.assertEqual(issues[0]['schools'], ['central', 'second'])

    def test_assignment_outside_declared_bounds_never_confirms(self):
        rows = [unit('assigned')]
        query = semantics.query({'scope': 'ward', 'street': 'Basin Street', 'number': 4, 'day': '1967-09-02'})
        self.assertEqual(semantics.search(rows, query)['outcome'], 'outside_declared_address_bounds')
        self.assertEqual(semantics.diagnose(rows)[1][0]['suspected_cause'], 'assignment_outside_register_bounds')

    def test_end_of_school_year_is_exclusive(self):
        query = semantics.query({'scope': 'ward', 'street': 'Basin Street', 'number': 4, 'day': '1968-09-01'})
        self.assertFalse(semantics.search([unit('bounds', kind='bounds'), unit('assignment')], query)['matches'])

    def test_parity_can_rule_out_singleton_source_ranges(self):
        with self.assertRaisesRegex(ValueError, 'only house'):
            unit('bad-entry', first=3, last=3, parity='even')
