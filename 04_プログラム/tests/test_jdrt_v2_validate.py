import unittest

from scripts.jdrt_v2_validate import audit_facilities, audit_passengers, indexed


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
