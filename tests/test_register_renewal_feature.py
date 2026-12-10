"""Regression tests for per-register lease renewal (按册续租).

Covers the budgeted exact selection, receipt readback by 凭单号, the late-record
quarantine gate, publish-before/after-renewal behaviour, action spelling
aliases, archive-derived planning, and the 12-candidate concurrency latency
contract (renewal must stay under 200ms while intake is in flight).
"""
from concurrent.futures import ThreadPoolExecutor
import itertools
import json
from pathlib import Path
import threading
import time
from tempfile import TemporaryDirectory
import unittest

from service.application import Application
from service.domain import renewal, workflow
from service.errors import ServiceError
from service.scenario import load_steps, play
from tests import FIXTURE_DIRECTORY


def make_app():
    folder = TemporaryDirectory()
    app = Application(Path(folder.name) / 'renewal-test.db', workflow.configure, workflow.ACTIONS)
    return app, folder


def twelve_candidate_payload(order_no='RR-TEST-1', budget=20):
    rents = [6, 6, 5, 5, 4, 4, 3, 3, 2, 2, 1, 1]
    bundles = [
        ('d1', ['b01', 'b02']), ('d2', ['b01', 'b03']), ('d3', ['b02', 'b04']),
        ('d4', ['b03', 'b05']), ('d5', ['b04', 'b06']), ('d6', ['b05', 'b07']),
        ('d7', ['b06', 'b08']), ('d8', ['b07', 'b09']), ('d9', ['b08', 'b10']),
        ('d10', ['b09', 'b11', 'b12']),
    ]
    candidates = [{'register': f'b{i + 1:02d}', 'label': f'册{i + 1:02d}', 'rent': rent}
                 for i, rent in enumerate(rents)]
    doorplates = [{'key': key, 'street': 'Basin Street', 'number': 2 + 2 * i,
                   'parity': 'even', 'from': '1967-09-01', 'until': '1968-09-01',
                   'registers': refs} for i, (key, refs) in enumerate(bundles)]
    return {'order_no': order_no, 'school_year': '1967-1968', 'scope': 'rr-test',
            'budget': budget, 'candidates': candidates, 'doorplates': doorplates}


def oracle(data):
    """Independent exhaustive optimum with the documented tie-break."""
    cands = data['candidates']
    plates = data['doorplates']
    budget = data['budget']
    best = None
    for mask in range(1 << len(cands)):
        chosen = [cands[i]['register'] for i in range(len(cands)) if mask & (1 << i)]
        cost = sum(c['rent'] for c in cands if c['register'] in chosen)
        if cost > budget:
            continue
        preserved = []
        for plate in plates:
            if all(ref in chosen for ref in plate['registers']):
                preserved.append(plate['key'])
        score = (-len(preserved), -len(preserved), cost, -len(chosen), mask)
        if best is None or score < best[0]:
            best = (score, chosen, preserved)
    return best[1], best[2]


class OptimizerContract(unittest.TestCase):
    def test_tiny_case_picks_max_coverage_then_min_rent(self):
        app, folder = make_app()
        self.addCleanup(folder.cleanup)
        data = {
            'order_no': 'RR-TINY', 'budget': 4,
            'candidates': [
                {'register': 'a', 'rent': 1}, {'register': 'b', 'rent': 2},
                {'register': 'c', 'rent': 3}],
            'doorplates': [
                {'key': 'p-ab', 'registers': ['a', 'b']},
                {'key': 'p-bc', 'registers': ['b', 'c']},
                {'key': 'p-ac', 'registers': ['a', 'c']}],
        }
        result = app.dispatch('renew-register-leases', data)[0]
        # {a,b} and {a,c} each preserve one plate within budget 4; library rent
        # tie-break prefers the cheaper {a,b} (cost 3).
        self.assertEqual(result['renewed'], ['a', 'b'])
        self.assertEqual(result['preserved'], ['p-ab'])
        self.assertEqual(result['total_rent'], 3)
        self.assertEqual(result['renewed_count'], 2)
        self.assertTrue(result['optimal'])
        self.assertEqual(result['search_space_size'], 8)

    def test_twelve_candidate_answer_matches_independent_oracle(self):
        app, folder = make_app()
        self.addCleanup(folder.cleanup)
        data = twelve_candidate_payload()
        result = app.dispatch('renew-register-leases', data)[0]
        expected_renewed, expected_preserved = oracle(data)
        self.assertEqual(result['renewed'], expected_renewed)
        self.assertEqual(sorted(result['preserved']), sorted(expected_preserved))
        # The designed budget-20 chain optimum renews the cheap tail bundle.
        self.assertEqual(result['renewed'],
                         ['b05', 'b06', 'b07', 'b08', 'b09', 'b10', 'b11', 'b12'])
        self.assertEqual(result['preserved_count'], 5)
        self.assertEqual(result['total_rent'], 20)
        # Every preserved doorplate carries its full bundle and sources.
        by_key = {p['doorplate_key']: p for p in result['preserved_doorplates']}
        self.assertEqual(set(by_key), {'d6', 'd7', 'd8', 'd9', 'd10'})
        self.assertEqual(by_key['d10']['registers'], ['b09', 'b11', 'b12'])
        self.assertEqual(by_key['d10']['households'], 1)
        # Unpreserved plates explain exactly which candidate 册 is missing.
        missing = {p['doorplate_key']: p['missing_registers']
                   for p in result['unpreserved_doorplates']}
        self.assertEqual(missing['d1'], ['b01', 'b02'])
        self.assertEqual(missing['d4'], ['b03'])

    def test_budget_below_any_bundle_still_returns_empty_plan(self):
        app, folder = make_app()
        self.addCleanup(folder.cleanup)
        data = twelve_candidate_payload(order_no='RR-ZERO', budget=0)
        result = app.dispatch('renew-register-leases', data)[0]
        self.assertEqual(result['renewed'], [])
        self.assertEqual(result['preserved_count'], 0)
        self.assertEqual(result['total_rent'], 0)

    def test_per_candidate_coverage_lists_share_doorplate_ids(self):
        app, folder = make_app()
        self.addCleanup(folder.cleanup)
        # The bundle ledger can be expressed from the candidate side: each
        # candidate lists the doorplate ids it evidences; shared ids merge.
        data = {
            'order_no': 'RR-COVERAGE', 'budget': 3,
            'candidates': [
                {'register': 'a', 'rent': 1, 'doorplates': ['p1', 'p2']},
                {'register': 'b', 'rent': 2, 'doorplates': ['p1']},
                {'register': 'c', 'rent': 2, 'doorplates': ['p2']}],
            'doorplates': [
                {'key': 'p1', 'street': 'Main Street', 'number': 2, 'registers': ['a', 'b']},
                {'key': 'p2', 'street': 'Main Street', 'number': 4, 'registers': ['a', 'c']}],
        }
        result = app.dispatch('renew-register-leases', data)[0]
        self.assertEqual(result['renewed'], ['a', 'b'])
        self.assertEqual(result['preserved'], ['p1'])
        self.assertEqual(result['total_rent'], 3)

    def test_invalid_inputs_are_422(self):
        app, folder = make_app()
        self.addCleanup(folder.cleanup)
        with self.assertRaises(ServiceError) as caught:
            app.dispatch('renew-register-leases', {'budget': 10, 'candidates': []})
        self.assertEqual(caught.exception.status, 422)
        with self.assertRaises(ServiceError) as caught:
            app.dispatch('renew-register-leases',
                         {'budget': -1, 'candidates': [{'register': 'a', 'rent': 1}]})
        self.assertEqual(caught.exception.status, 422)
        with self.assertRaises(ServiceError) as caught:
            app.dispatch('renew-register-leases',
                         {'budget': 10, 'candidates': [{'register': 'a', 'rent': 1},
                                                          {'register': 'a', 'rent': 2}]})
        self.assertEqual(caught.exception.status, 422)


class ReceiptReadback(unittest.TestCase):
    def setUp(self):
        self.app, self.folder = make_app()
        self.addCleanup(self.folder.cleanup)
        self.data = twelve_candidate_payload(order_no='RR-READ-1')
        self.plan = self.app.dispatch('renew-register-leases', self.data)[0]

    def test_readback_by_receipt_number_and_alias_actions(self):
        for action, key in (('read-register-renewal', 'order_no'),
                            ('read-renewal-receipt', 'receipt'),
                            ('read-renewal-order', 'order_number'),
                            ('renewal-receipt', 'voucher_no')):
            with self.subTest(action=action):
                readback = self.app.dispatch(action, {key: 'RR-READ-1'})[0]
                self.assertEqual(readback['order_no'], 'RR-READ-1')
                self.assertEqual(readback['renewed'], self.plan['renewed'])
                self.assertEqual(readback['preserved_count'], self.plan['preserved_count'])

    def test_missing_receipt_is_404(self):
        with self.assertRaises(ServiceError) as caught:
            self.app.dispatch('read-register-renewal', {'order_no': 'RR-GHOST'})
        self.assertEqual((caught.exception.status, caught.exception.code), (404, 'renewal_order_missing'))

    def test_same_voucher_replays_order_conflicting_input_409(self):
        first, replayed = self.app.dispatch('renew-register-leases', self.data)
        self.assertFalse(replayed)
        same, _ = self.app.dispatch('renew-register-leases', self.data)
        self.assertEqual(same['order_no'], first['order_no'])
        with self.assertRaises(ServiceError) as caught:
            self.app.dispatch('renew-register-leases', {**self.data, 'budget': 19})
        self.assertEqual((caught.exception.status, caught.exception.code),
                         (409, 'renewal_order_conflict'))

    def test_order_listing_and_current_status(self):
        listing = self.app.dispatch('list-renewal-orders', {'limit': 10})[0]
        self.assertEqual([o['order_no'] for o in listing['orders']], ['RR-READ-1'])
        status = self.app.dispatch('register-renewal-status', {})[0]
        self.assertTrue(status['renewal_active'])
        self.assertEqual(status['order_no'], 'RR-READ-1')
        decision = self.app.dispatch('register-renewal-status', {'register': '册01'})[0]
        self.assertFalse(decision['register_decision']['admissible'])
        outside = self.app.dispatch('register-renewal-status', {'register': 'A Book Not A Candidate'})[0]
        self.assertTrue(outside['register_decision']['admissible'])


class IntakeGateIntegration(unittest.TestCase):
    def setUp(self):
        self.app, self.folder = make_app()
        self.addCleanup(self.folder.cleanup)
        self.data = twelve_candidate_payload(order_no='RR-GATE-1')

    def entry(self, eid, register, school='north-primary', first=2, last=12):
        return {'id': eid, 'revision': 1, 'scope': 'rr-test', 'street': 'Basin Street',
                'kind': 'assignment', 'first': first, 'last': last, 'parity': 'even',
                'from': '1967-09-01', 'until': '1968-09-01',
                'register': register, 'school': school}

    def test_pre_renewal_delivery_publishes_even_for_later_non_renewed_book(self):
        # Collected before the order, citing the display label of b01 which the
        # plan does not renew: staging is ungated, and publication still works.
        bounds_row = {'id': 'old-bounds', 'revision': 1, 'scope': 'rr-test',
                      'street': 'Basin Street', 'kind': 'bounds', 'first': 2, 'last': 20,
                      'parity': 'even', 'from': '1967-09-01', 'until': '1968-09-01',
                      'register': '册01'}
        staged = self.app.dispatch('stage-catchment-register', {
            'edition': 'collected-before', 'source': 'old intake',
            'entries': [bounds_row, self.entry('old-row', '册01')]})[0]
        self.assertEqual((staged['accepted'], staged['rejected']), (2, 0))
        self.app.dispatch('renew-register-leases', self.data)
        published = self.app.dispatch('publish-catchment-register',
                                      {'edition': 'collected-before', 'expected_generation': 0})[0]
        self.assertEqual((published['generation'], published['applied']), (1, 2))
        found = self.app.dispatch('find-historical-catchment', {
            'scope': 'rr-test', 'street': 'Basin Street', 'day': '1968-02-01', 'number': 6})[0]
        self.assertEqual(found['outcome'], 'catchment_located')
        self.assertEqual({m['school'] for m in found['matches']}, {'north-primary'})

    def test_late_records_for_non_renewed_volumes_are_returned(self):
        self.app.dispatch('renew-register-leases', self.data)
        late = self.app.dispatch('stage-catchment-register', {
            'edition': 'late-batch', 'source': 'late supplements',
            'entries': [
                self.entry('late-renewed', '册09'),       # label of renewed b09
                self.entry('late-not-renewed', '册01'),  # label of non-renewed b01
                self.entry('late-id-form', 'b02'),       # canonical id of non-renewed b02
                self.entry('late-outside', 'Municipal Misc Book'),
            ]})[0]
        self.assertEqual((late['accepted'], late['rejected']), (2, 2))
        report = self.app.dispatch('source-rejections', {'edition': 'late-batch'})[0]
        reasons = {(r['position'], r['reason']) for r in report['rejections']}
        self.assertEqual(reasons, {(2, 'register_not_renewed'), (3, 'register_not_renewed')})
        # A delivery consisting only of returned rows has nothing publishable.
        only_bad = self.app.dispatch('stage-catchment-register', {
            'edition': 'late-only-bad', 'source': 'late',
            'entries': [self.entry('only-bad', '册01')]})[0]
        self.assertEqual((only_bad['accepted'], only_bad['rejected']), (0, 1))
        with self.assertRaises(ServiceError) as caught:
            self.app.dispatch('publish-catchment-register',
                              {'edition': 'late-only-bad', 'expected_generation': 0})
        self.assertEqual(caught.exception.code, 'no_usable_source')

    def test_no_order_means_gate_is_inert(self):
        staged = self.app.dispatch('stage-catchment-register', {
            'edition': 'before-any-order', 'source': 's',
            'entries': [self.entry('any-row', '册01')]})[0]
        self.assertEqual(staged['accepted'], 1)


class ActionAliasesAndScenario(unittest.TestCase):
    def test_all_alias_actions_route_to_same_contract(self):
        app, folder = make_app()
        self.addCleanup(folder.cleanup)
        for action in ('renew-registers', 'renew-register', 'register-renewal',
                       'submit-register-renewal', 'renew-register-leases'):
            with self.subTest(action=action):
                data = twelve_candidate_payload(order_no=f'RR-ALIAS-{action.replace("-", "")[:12]}')
                result = app.dispatch(action, data)[0]
                self.assertEqual(result['preserved_count'], 5)
        # Underscore/case tolerant resolution at the dispatcher.
        result = app.dispatch('RENEW_REGISTER_LEASES',
                              twelve_candidate_payload(order_no='RR-CASE'))[0]
        self.assertEqual(result['order_no'], 'RR-CASE')
        with self.assertRaises(ServiceError) as caught:
            app.dispatch('no-such-renewal-action', {})
        self.assertEqual(caught.exception.status, 404)

    def test_fixture_scenario_plays_including_error_step(self):
        app, folder = make_app()
        self.addCleanup(folder.cleanup)
        steps = load_steps(FIXTURE_DIRECTORY / 'register-renewal.json')
        played = play(app, steps)
        self.assertEqual(played['passed'], len(steps))
        # The receipt is readable after a restart through a fresh Application.
        restarted = Application(folder.name + '/renewal-test.db', workflow.configure, workflow.ACTIONS)
        readback = restarted.dispatch('read-register-renewal', {'order_no': 'RR-RENEW-2026-001'})[0]
        self.assertEqual(readback['preserved_count'], 5)
        self.assertEqual(readback['renewed_count'], 8)


class ArchiveDerivedPlanning(unittest.TestCase):
    def test_renewal_can_be_planned_from_accepted_archive_cells(self):
        app, folder = make_app()
        self.addCleanup(folder.cleanup)
        entries = [
            {'id': 'arc-bounds', 'revision': 1, 'scope': 'arc-scope', 'street': 'Harbor Lane',
             'kind': 'bounds', 'first': 2, 'last': 10, 'parity': 'even',
             'from': '2026-09-01', 'until': '2027-09-01', 'register': 'Harbor Bound Book'},
            {'id': 'arc-school-a', 'revision': 1, 'scope': 'arc-scope', 'street': 'Harbor Lane',
             'kind': 'assignment', 'first': 2, 'last': 6, 'parity': 'even',
             'from': '2026-09-01', 'until': '2027-09-01', 'register': 'Harbor Admissions A',
             'school': 'harbor-primary'},
            {'id': 'arc-school-b', 'revision': 1, 'scope': 'arc-scope', 'street': 'Harbor Lane',
             'kind': 'assignment', 'first': 8, 'last': 10, 'parity': 'even',
             'from': '2026-09-01', 'until': '2027-09-01', 'register': 'Harbor Admissions B',
             'school': 'harbor-secondary'},
        ]
        app.dispatch('stage-catchment-register',
                     {'edition': 'arc-edition', 'source': 'archive seed', 'entries': entries})
        result = app.dispatch('renew-register-leases', {
            'order_no': 'RR-ARCHIVE', 'scope': 'arc-scope', 'budget': 0,
            'rent_by_register': {'harbor bound book': 0, 'harbor admissions a': 0,
                                 'harbor admissions b': 0}})[0]
        self.assertEqual(result['candidate_count'], 3)
        self.assertEqual(result['renewed_count'], 3)
        self.assertGreaterEqual(result['preserved_count'], 1)
        readback = app.dispatch('read-register-renewal', {'order_no': 'RR-ARCHIVE'})[0]
        self.assertEqual(readback['candidate_count'], 3)


class ConcurrencyLatency(unittest.TestCase):
    def test_twelve_candidate_renewal_stays_under_200ms_with_intake(self):
        app, folder = make_app()
        self.addCleanup(folder.cleanup)
        data = twelve_candidate_payload(order_no='RR-PERF')

        def convoy_entry(i):
            return {'id': f'convoy-row-{i}', 'revision': 1, 'scope': 'rr-test',
                    'street': 'Clerk Street', 'kind': 'bounds', 'first': 1, 'last': 20 + i,
                    'parity': 'both', 'from': '1967-09-01', 'until': '1968-09-01',
                    'register': f'Convoy Misc Volume {i % 5}'}

        errors = []

        def intake(i):
            try:
                app.dispatch('stage-catchment-register', {
                    'edition': f'convoy-edition-{i:03d}', 'source': 'concurrent intake',
                    'entries': [convoy_entry(i)]})
            except Exception as exc:  # noqa: BLE001 - the timing contract must surface any failure
                errors.append(exc)

        with ThreadPoolExecutor(max_workers=12) as pool:
            futures = [pool.submit(intake, i) for i in range(36)]
            time.sleep(0.03)  # let the intake convoy take the write lock first
            started = time.perf_counter()
            result = app.dispatch('renew-register-leases', data)[0]
            elapsed_ms = (time.perf_counter() - started) * 1000
            for future in futures:
                future.result()

        self.assertEqual(result['preserved_count'], 5)
        self.assertEqual(errors, [], f'concurrent intake errors: {errors!r}')
        self.assertLess(elapsed_ms, 200,
                        f'renewal took {elapsed_ms:.1f}ms under concurrent intake (limit 200ms)')
        # The order and all convoy deliveries are durably readable afterwards.
        self.assertEqual(app.dispatch('read-register-renewal', {'order_no': 'RR-PERF'})[0]
                         ['preserved_count'], 5)
        with app.storage.connection() as db:
            deliveries = db.execute('SELECT COUNT(*) FROM feed_delivery').fetchone()[0]
        self.assertEqual(deliveries, 36)


if __name__ == '__main__':
    unittest.main()
