import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from service.application import Application
from service.codec import payload_hash
from service.domain import journal, workflow
from service.errors import ServiceError
from service.scenario import load_steps, play
from tests import FIXTURE_DIRECTORY


def packet(name, source, entries):
    return {'packet': name, 'source': source, 'entries': entries}


def put(record, alias='MT', dimension='weight', basis='net', equipment=('reefer',),
        factor='1000', maximum='24000', citation='North pier notation circular 41'):
    return {'id': record, 'alias': alias, 'dimension': dimension, 'basis': basis,
            'equipment': list(equipment), 'factor': factor, 'maximum': maximum,
            'line_kind': 'manifest', 'citation': citation}


BASE = packet('first-issue', 'North pier circular 41', [
    put('reefer-mass'),
    put('reefer-volume', dimension='volume', basis='nominal', factor='1', maximum='70'),
    put('gp20-mass', equipment=('gp20',), maximum='28200'),
])
CARRIER = packet('carrier-correction', 'Carrier notice C-17', [
    put('reefer-mass', maximum='22000', citation='Carrier notice C-17'),
    put('hc40-mass', equipment=('hc40',), maximum='26500', citation='Carrier notice C-17'),
])
PIER = packet('pier-correction', 'Pier amendment P-9', [
    put('reefer-mass', factor='1016', maximum='22000', citation='Pier amendment P-9'),
    put('reefer-volume', dimension='volume', basis='nominal', factor='1', maximum='75',
        citation='Pier amendment P-9'),
])
MERGE = {'merge': 'merge-c17-p9', 'packets': ['carrier-correction', 'pier-correction'],
         'resolutions': {'reefer-mass': 'carrier-correction'}, 'expected_version': 1,
         'reason': 'Adopt the verified carrier factor'}


class MergePublicationTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / 'merge.sqlite3'
        self.app = Application(self.path, workflow.configure, workflow.ACTIONS, workflow.REPLAY_ACTIONS)
        for staged in (BASE, CARRIER, PIER):
            self.dispatch('stage-cargo-circular', staged)
        self.dispatch('publish-cargo-circular', {'packet': 'first-issue', 'expected_version': 0})

    def dispatch(self, action, data):
        return self.app.dispatch(action, data)[0]

    def merge(self, **overrides):
        return self.dispatch('merge-cargo-circulars', dict(MERGE, **overrides))

    def test_merge_combines_non_conflicting_records_and_reports_decision(self):
        result = self.merge()
        self.assertTrue(result['created'])
        self.assertEqual((result['version'], result['previous_version']), (2, 1))
        self.assertEqual(result['changes'], {'inserted': 1, 'updated': 2, 'withdrawn': 0, 'unchanged': 0})
        self.assertEqual(result['record_count'], 4)
        self.assertEqual(result['adopted'], [{'record': 'reefer-mass', 'packet': 'carrier-correction'}])
        self.assertEqual(result['shelved'], [{'record': 'reefer-mass', 'packet': 'pier-correction'}])
        with self.app.storage.connection() as db:
            rows = db.execute(
                'SELECT record,packet,origin FROM published_record WHERE version=2 ORDER BY record').fetchall()
            provenance = {row['record']: (row['packet'], row['origin']) for row in rows}
        self.assertEqual(provenance['reefer-mass'], ('carrier-correction', 2))
        self.assertEqual(provenance['hc40-mass'], ('carrier-correction', 2))
        self.assertEqual(provenance['reefer-volume'], ('pier-correction', 2))
        self.assertEqual(provenance['gp20-mass'], ('first-issue', 1))

    def test_conflict_requires_an_explicit_resolution(self):
        with self.assertRaises(ServiceError) as caught:
            self.merge(resolutions={})
        self.assertEqual(caught.exception.code, 'merge_conflict')
        self.assertIn('reefer-mass', str(caught.exception))
        with self.app.storage.connection() as db:
            self.assertEqual(journal.current(db), 1)
            self.assertEqual(db.execute('SELECT count(*) FROM merge_event').fetchone()[0], 0)
            self.assertEqual(db.execute('SELECT count(*) FROM intake WHERE packet=?',
                                        ('merge-c17-p9',)).fetchone()[0], 0)

    def test_failed_merge_keeps_old_version_and_releases_packets(self):
        self.dispatch('stage-cargo-circular', packet('stale-withdrawal', 'Stale observer',
                                                     [{'id': 'nonexistent', 'op': 'withdraw'}]))
        with self.assertRaises(ServiceError) as caught:
            self.merge(packets=['carrier-correction', 'stale-withdrawal'], resolutions={})
        self.assertEqual(caught.exception.code, 'unknown_withdrawal')
        with self.app.storage.connection() as db:
            self.assertEqual(journal.current(db), 1)
            self.assertEqual(db.execute('SELECT count(*) FROM merge_event').fetchone()[0], 0)
            self.assertEqual(db.execute('SELECT count(*) FROM merge_source').fetchone()[0], 0)
            self.assertEqual(db.execute('SELECT count(*) FROM intake WHERE packet=?',
                                        ('merge-c17-p9',)).fetchone()[0], 0)
        released = self.dispatch('publish-cargo-circular',
                                 {'packet': 'carrier-correction', 'expected_version': 1})
        self.assertEqual(released['version'], 2)

    def test_merge_retry_does_not_add_a_version(self):
        first = self.merge()
        again = self.merge()
        self.assertFalse(again['created'])
        self.assertEqual({key: value for key, value in again.items() if key != 'created'},
                         {key: value for key, value in first.items() if key != 'created'})
        with self.app.storage.connection() as db:
            self.assertEqual(journal.current(db), 2)
            self.assertEqual(db.execute('SELECT count(*) FROM activation_event').fetchone()[0], 2)

    def test_merge_identifier_and_content_reuse_are_rejected(self):
        self.merge()
        with self.assertRaises(ServiceError) as reused:
            self.merge(resolutions={'reefer-mass': 'pier-correction'})
        self.assertEqual(reused.exception.code, 'merge_reused')
        with self.assertRaises(ServiceError) as duplicate:
            self.merge(merge='another-name')
        self.assertEqual(duplicate.exception.code, 'merge_reused')

    def test_merged_packets_cannot_publish_or_merge_again(self):
        self.merge()
        for name in ('carrier-correction', 'pier-correction'):
            with self.assertRaises(ServiceError) as caught:
                self.dispatch('publish-cargo-circular', {'packet': name, 'expected_version': 2})
            self.assertEqual(caught.exception.code, 'already_merged')
        self.dispatch('stage-cargo-circular', packet('third-notice', 'Third notice',
                                                     [put('gp20-mass', equipment=('gp20',),
                                                          maximum='28000', citation='Third notice')]))
        with self.assertRaises(ServiceError) as caught:
            self.merge(merge='merge-second', packets=['carrier-correction', 'third-notice'],
                       resolutions={}, expected_version=2)
        self.assertEqual(caught.exception.code, 'already_merged')

    def test_already_published_packet_cannot_merge(self):
        self.dispatch('publish-cargo-circular', {'packet': 'carrier-correction', 'expected_version': 1})
        with self.assertRaises(ServiceError) as caught:
            self.merge(expected_version=2)
        self.assertEqual(caught.exception.code, 'already_published')

    def test_retrieval_traces_the_adopted_notice(self):
        self.merge()
        answer = self.dispatch('interpret-cargo-quantity',
                               {'quantity': '２，５ ＭＴ', 'decimal_mark': ',', 'dimension': 'weight',
                                'basis': 'net', 'equipment': 'reefer'})
        self.assertEqual(answer['outcome'], 'declaration_unit_verified')
        match, = answer['matches']
        self.assertEqual(match['source_packet'], 'carrier-correction')
        self.assertEqual(match['factor'], '1000')
        self.assertEqual(match['converted'], '2500')

    def test_shelved_source_keeps_a_queryable_destination(self):
        result = self.merge()
        report = self.dispatch('show-merge-decision', {'merge': 'merge-c17-p9'})
        self.assertEqual(report['adopted'], [{'record': 'reefer-mass', 'packet': 'carrier-correction'}])
        self.assertEqual(report['shelved'], [{'record': 'reefer-mass', 'packet': 'pier-correction'}])
        self.assertEqual(report['packets'], ['carrier-correction', 'pier-correction'])
        self.assertEqual(report['digest'], result['digest'])
        self.assertEqual(report['digest'], payload_hash({
            'packets': ['carrier-correction', 'pier-correction'],
            'resolutions': {'reefer-mass': 'carrier-correction'}}))
        by_version = self.dispatch('show-merge-decision', {'version': 2})
        self.assertEqual(by_version['merge'], 'merge-c17-p9')
        with self.app.storage.connection() as db:
            row = db.execute("SELECT payload FROM packet_mutation WHERE packet='pier-correction' "
                             "AND record='reefer-mass'").fetchone()
        self.assertEqual(json.loads(row['payload'])['factor'], '1016')

    def test_uninvolved_records_stay_untouched(self):
        self.merge()
        difference = self.dispatch('compare-publications', {'previous': 1, 'version': 2})
        self.assertEqual(difference['difference'], [
            {'record': 'hc40-mass', 'operation': 'inserted'},
            {'record': 'reefer-mass', 'operation': 'updated'},
            {'record': 'reefer-volume', 'operation': 'updated'},
        ])

    def test_merge_validates_resolution_targets(self):
        with self.assertRaises(ServiceError) as extra:
            self.merge(resolutions={'reefer-mass': 'carrier-correction',
                                    'hc40-mass': 'carrier-correction'})
        self.assertEqual(extra.exception.code, 'invalid_action_input')
        with self.assertRaises(ServiceError) as outsider:
            self.merge(resolutions={'reefer-mass': 'first-issue'})
        self.assertEqual(outsider.exception.code, 'invalid_action_input')

    def test_merge_requires_staged_packets_with_accepted_changes(self):
        with self.assertRaises(ServiceError) as unknown:
            self.merge(packets=['carrier-correction', 'missing-packet'], resolutions={})
        self.assertEqual(unknown.exception.status, 404)
        self.dispatch('stage-cargo-circular', packet('all-bad', 'Bad factors', [
            put('broken', factor='0', maximum='10', citation='Bad factors')]))
        with self.assertRaises(ServiceError) as empty:
            self.merge(packets=['carrier-correction', 'all-bad'], resolutions={})
        self.assertEqual(empty.exception.code, 'empty_publication')

    def test_merge_checks_the_live_head(self):
        with self.assertRaises(ServiceError) as caught:
            self.merge(expected_version=0)
        self.assertEqual(caught.exception.code, 'head_changed')
        with self.app.storage.connection() as db:
            self.assertEqual(journal.current(db), 1)
            self.assertEqual(db.execute('SELECT count(*) FROM merge_event').fetchone()[0], 0)

    def test_identical_mutation_in_both_packets_merges_without_resolution(self):
        entry = put('hc40-mass', equipment=('hc40',), maximum='26500', citation='Same wording')
        self.dispatch('stage-cargo-circular', packet('notice-a', 'Notice A', [dict(entry)]))
        self.dispatch('stage-cargo-circular', packet('notice-b', 'Notice B', [dict(entry)]))
        result = self.dispatch('merge-cargo-circulars', {'merge': 'merge-identical',
                                                         'packets': ['notice-a', 'notice-b'],
                                                         'expected_version': 1})
        self.assertEqual(result['changes']['inserted'], 1)
        self.assertEqual(result['adopted'], [])
        with self.app.storage.connection() as db:
            row = db.execute("SELECT packet FROM published_record WHERE version=2 "
                             "AND record='hc40-mass'").fetchone()
        self.assertEqual(row['packet'], 'notice-a')

    def test_merge_withdraw_conflict_resolution(self):
        self.dispatch('stage-cargo-circular', packet('withdrawal-notice', 'Withdrawal notice',
                                                     [{'id': 'reefer-mass', 'op': 'withdraw'}]))
        result = self.dispatch('merge-cargo-circulars', {
            'merge': 'merge-withdraw', 'packets': ['carrier-correction', 'withdrawal-notice'],
            'resolutions': {'reefer-mass': 'withdrawal-notice'}, 'expected_version': 1})
        self.assertEqual(result['changes']['withdrawn'], 1)
        self.assertEqual(result['record_count'], 3)
        answer = self.dispatch('interpret-cargo-quantity',
                               {'quantity': '２，５ ＭＴ', 'decimal_mark': ',', 'dimension': 'weight',
                                'basis': 'net', 'equipment': 'reefer'})
        self.assertEqual(answer['outcome'], 'measurement_inconsistent')
        self.assertEqual(answer['match_ids'], [])

    def test_no_effect_merge_is_rejected(self):
        self.dispatch('stage-cargo-circular', packet('echo-a', 'Echo A', [put('reefer-mass')]))
        self.dispatch('stage-cargo-circular',
                      packet('echo-b', 'Echo B', [put('gp20-mass', equipment=('gp20',),
                                                      maximum='28200')]))
        with self.assertRaises(ServiceError) as caught:
            self.dispatch('merge-cargo-circulars', {'merge': 'merge-echo',
                                                    'packets': ['echo-a', 'echo-b'],
                                                    'expected_version': 1})
        self.assertEqual(caught.exception.code, 'no_effect')
        with self.app.storage.connection() as db:
            self.assertEqual(journal.current(db), 1)

    def test_documented_merge_scenario(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        app = Application(Path(directory.name) / 'fixture.sqlite3', workflow.configure,
                          workflow.ACTIONS, workflow.REPLAY_ACTIONS)
        steps = load_steps(FIXTURE_DIRECTORY / 'merge-demo.json')
        self.assertEqual(play(app, steps)['passed'], len(steps))
