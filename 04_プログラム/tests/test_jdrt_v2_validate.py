import unittest

from scripts.jdrt_v2_validate import (
    audit_arrival_decisions, audit_background, audit_exit_targets, audit_facilities, audit_fleet,
    audit_missed_decisions, audit_passengers, audit_recheck_path, audit_reservation_pairing, audit_type4,
    facility_peak_occupancy, indexed,
)


class V2AuditCounterexamples(unittest.TestCase):
    def test_type4_denominator_keeps_pre_start_and_rejects_dropped_people(self):
        realized = {p: dict(person_type='type4') for p in 'abc'}
        people = {'a': dict(person_type='type4', status='evacuated_before_start'),
                  'b': dict(person_type='type4', status='admitted'),
                  'c': dict(person_type='type4', status='undeparted')}
        summary = dict(type4_outcomes={'evacuated_before_start': 1, 'admitted': 1, 'left_behind': 1},
                       type4_denominator=3,
                       type4_success_reporting=dict(admitted_only=1, admitted_or_boundary_exit=1))
        self.assertTrue(audit_type4(people, realized, summary))
        # Item 5: the count without boundary exits must be reported alongside and agree.
        self.assertFalse(audit_type4(people, realized, dict(
            summary, type4_success_reporting=dict(admitted_only=1, admitted_or_boundary_exit=2))))
        self.assertFalse(audit_type4(people, realized, dict(summary, type4_denominator=2)))
        self.assertFalse(audit_type4({k: v for k, v in people.items() if k != 'a'}, realized, summary))

    def test_background_conservation_detects_a_lost_vehicle(self):
        vehicles = {'b1': dict(kind='background', status='arrived'), 'b2': dict(kind='background', status='travelling'),
                    'b3': dict(kind='background', status='stranded'), 'b4': dict(kind='background', status='stranded')}
        events = [dict(event='background_departure_requested', vehicle_id=v) for v in ('b1', 'b2', 'b3')]
        events += [dict(event='background_exited', vehicle_id='b1'), dict(event='actor_removed', actor_id='b3'),
                   dict(event='background_not_inserted', vehicle_id='b4')]
        recorded = dict(created=4, scaled=4)
        self.assertTrue(audit_background(vehicles, events, recorded))
        self.assertFalse(audit_background(vehicles, events[:-1], recorded))
        self.assertFalse(audit_background(vehicles, events, dict(created=5, scaled=5)))
        self.assertFalse(audit_background(dict(vehicles, b2=dict(kind='background', status='arrived')), events, recorded))

    def test_reservation_at_departure_is_rejected(self):
        decision = dict(event='facility_arrival_decision', time_sec=10, vehicle_id='car', route_index=3, route_length=5)
        reserve = dict(event='facility_reservation', time_sec=10, vehicle_id='car')
        self.assertTrue(audit_arrival_decisions([reserve, decision], {'car'}))
        self.assertFalse(audit_arrival_decisions([reserve, dict(decision, route_index=2)], {'car'}))
        self.assertFalse(audit_arrival_decisions([dict(reserve, time_sec=0), decision], {'car'}))
        check = dict(event='facility_arrival_check', time_sec=0, vehicle_id='car')
        self.assertTrue(audit_arrival_decisions([check, dict(reserve, time_sec=0)], {'car'}))
        self.assertTrue(audit_arrival_decisions([dict(reserve, vehicle_id='walker')], {'car'}))

    def test_exit_targets_and_fleet_composition(self):
        events = [dict(event='terminal_reassigned', terminal_id='exit_ok', reason='private_capacity_overflow')]
        table = {'exit_ok': 'E', 'exit_w': 'W'}
        self.assertTrue(audit_exit_targets(events, {'exit_ok'}, table))
        self.assertFalse(audit_exit_targets(events, {'exit_other'}, table))
        self.assertFalse(audit_exit_targets([dict(events[0], reason='made_up')], {'exit_ok'}, table))
        k3 = dict(event='terminal_reassigned', terminal_id='exit_ok', reason='directional_exit', direction='E')
        self.assertTrue(audit_exit_targets([k3], {'exit_ok'}, table))
        self.assertFalse(audit_exit_targets([dict(k3, direction='W')], {'exit_ok'}, table))
        fallback = dict(k3, reason='directional_fallback_nearest', direction='N')
        self.assertTrue(audit_exit_targets([fallback], {'exit_ok'}, table))
        # A fallback that lands in the drawn direction means a directional exit was open.
        self.assertFalse(audit_exit_targets([dict(fallback, direction='E')], {'exit_ok'}, table))
        self.assertFalse(audit_exit_targets([dict(fallback, direction=None)], {'exit_ok'}, table))
        composition = dict(classes={'wagon': {'seating_capacity': 9}, 'sedan': {'seating_capacity': 4}},
                           mix={'3': {'wagon': 1, 'sedan': 2}}, capacity_includes_driver=None)
        vehicles = {'d0': dict(kind='drt', vehicle_class='wagon', passenger_capacity='3'),
                    'd1': dict(kind='drt', vehicle_class='sedan', passenger_capacity='3'),
                    'd2': dict(kind='drt', vehicle_class='sedan', passenger_capacity='3')}
        setting = dict(fleet=3, pool=3)
        self.assertTrue(audit_fleet(vehicles, setting, composition))
        self.assertFalse(audit_fleet(dict(vehicles, d2=dict(vehicles['d0'])), setting, composition))
        self.assertFalse(audit_fleet(vehicles, dict(setting, pool=1), composition))
        self.assertFalse(audit_fleet({}, setting, composition))


class ArrivalBranchCounterexamples(unittest.TestCase):
    def test_one_missed_arrival_decision_fails(self):
        missed = dict(event='facility_arrival_check', time_sec=5, vehicle_id='car', prior_decision=None)
        decided = dict(missed, prior_decision='reserved')
        self.assertTrue(audit_missed_decisions(0, []))
        self.assertTrue(audit_missed_decisions(0, [decided]))
        self.assertFalse(audit_missed_decisions(1, [missed]))
        # The counter and the events must agree, so neither can hide the other.
        self.assertFalse(audit_missed_decisions(0, [missed]))
        self.assertFalse(audit_missed_decisions(1, [decided]))

    def test_reservation_and_arrival_pair_one_to_one(self):
        people = {'p': dict(status='admitted', terminal_id='site')}
        reserve = dict(event='facility_reservation', time_sec=5, vehicle_id='car', terminal_id='site',
                       person_ids=['p'], reserved=True)
        admit = dict(event='facility_claim_admitted', time_sec=9, vehicle_id='car', terminal_id='site',
                     person_ids=['p'])
        ok, counts = audit_reservation_pairing([reserve, admit], people)
        self.assertTrue(ok)
        self.assertEqual(counts, dict(reserved=1, admitted=1, released=0, open_at_horizon=0))
        self.assertFalse(audit_reservation_pairing([admit], people)[0])
        self.assertFalse(audit_reservation_pairing([reserve, reserve, admit], people)[0])
        self.assertFalse(audit_reservation_pairing([reserve, admit, admit], people)[0])
        self.assertFalse(audit_reservation_pairing([reserve, dict(admit, person_ids=['q'])], people)[0])
        self.assertFalse(audit_reservation_pairing([reserve, dict(admit, terminal_id='other')], people)[0])
        self.assertFalse(audit_reservation_pairing([dict(reserve, time_sec=10), admit], people)[0])
        self.assertFalse(audit_reservation_pairing(
            [reserve, admit], {'p': dict(status='capacity_rejected', terminal_id='site')})[0])
        # A refused reservation opens no claim.
        self.assertFalse(audit_reservation_pairing([dict(reserve, reserved=False), admit], people)[0])
        released = dict(event='facility_claim_released', time_sec=7, vehicle_id='car', terminal_id='site')
        self.assertEqual(audit_reservation_pairing([reserve, released], {})[1]['released'], 1)
        # A release must name the facility its reservation held.
        self.assertFalse(audit_reservation_pairing([reserve, dict(released, terminal_id='other')], {})[0])
        self.assertFalse(audit_reservation_pairing([reserve, {k: v for k, v in released.items()
                                                              if k != 'terminal_id'}], {})[0])
        self.assertFalse(audit_reservation_pairing([released], {})[0])
        self.assertEqual(audit_reservation_pairing([reserve], {})[1]['open_at_horizon'], 1)

    def test_arrival_recheck_path_is_exercised_only_without_approach_decisions(self):
        check = dict(event='facility_arrival_check', time_sec=9, vehicle_id='car', prior_decision=None)
        reserve = dict(event='facility_reservation', time_sec=9, vehicle_id='car', reserved=True)
        self.assertTrue(audit_recheck_path(1, [check, reserve]))
        self.assertFalse(audit_recheck_path(0, [check, reserve]))
        self.assertFalse(audit_recheck_path(0, []))
        self.assertFalse(audit_recheck_path(1, [check]))
        self.assertFalse(audit_recheck_path(1, [check, reserve, dict(reserve, time_sec=3)]))
        decision = dict(event='facility_arrival_decision', time_sec=3, vehicle_id='car')
        self.assertFalse(audit_recheck_path(1, [decision, check, reserve]))
        self.assertFalse(audit_recheck_path(1, [dict(check, prior_decision='reserved'), reserve]))

    def test_peak_occupancy_counts_each_person_once(self):
        admit = dict(event='facility_claim_admitted', vehicle_id='car', terminal_id='site', person_ids=['a', 'b'])
        own = [dict(event='person_terminal', person_id=p, status='admitted', terminal_id='site') for p in 'ab']
        walker = dict(event='person_terminal', person_id='w', status='admitted', terminal_id='site')
        self.assertEqual(facility_peak_occupancy([admit, *own], {'site': 1}), {'site': 3})
        self.assertEqual(facility_peak_occupancy([admit, *own, walker], {'site': 1}), {'site': 4})


class ValidationCounterexamples(unittest.TestCase):
    def test_repeated_identity_is_rejected(self):
        with self.assertRaises(ValueError):
            indexed([{'id': 'fixture'}, {'id': 'fixture'}], 'id')

    def test_unavailable_reservation_cannot_be_reported_as_accepted(self):
        initial = caps = {'facility': 1}
        rows = {'facility': dict(capacity=1, admitted=0, initial_occupancy=1, reserved_at_horizon=0)}
        claim = dict(event='facility_reservation', vehicle_id='car', terminal_id='facility',
                     person_ids=['person'], reserved=False)
        self.assertTrue(all(audit_facilities(rows, {}, caps, initial, [claim]).values()))
        claim['reserved'] = True
        self.assertFalse(audit_facilities(rows, {}, caps, initial, [claim])['reservations'])

    def test_pool_limit_is_recomputed_from_events(self):
        events = []
        people, requests = {}, {}
        for person in ('a', 'b'):
            people[person] = dict(status='time_limit', mode='drt', terminal_id='site')
            requests[person] = dict(vehicle_id='v', accepted_sec='0', boarded_sec='3',
                received_sec='0', boarding_started_sec='1', deadline_sec='2', terminal_id='site',
                person_final_status='time_limit', person_final_mode='drt')
            events.append(dict(event='request_accepted', person_id=person, vehicle_id='v'))
            events.append(dict(event='drt_boarded', person_id=person, vehicle_id='v',
                               onboard_count=len(people)))
        vehicles = {'v': {'maximum_onboard': len(people)}}
        self.assertTrue(audit_passengers(requests, people, vehicles, events, {'pool': len(people)}, 10)[0])
        self.assertFalse(audit_passengers(requests, people, vehicles, events, {'pool': len(people) - 1}, 10)[0])
        requests['b']['boarding_started_sec'] = requests['b']['deadline_sec']
        self.assertFalse(audit_passengers(requests, people, vehicles, events, {'pool': len(people)}, 10)[0])
