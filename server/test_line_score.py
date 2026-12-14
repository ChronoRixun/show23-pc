import unittest
import xml.etree.ElementTree as ET
from unittest.mock import patch

import olserver as ol
import pvp_match as pm
from test_pvp_postgame import score_bytes
from test_pvp_slow_link import GAME


UUID = 'abababab-abab-abab-abab-abababababab'
TEAMS = {
    'home': dict(id=ol.DD_TEAM_ID, location='Home City', name='Hunters', owner_id=ol.ACCOUNT_ID,
                 owner_name='Home'),
    'away': dict(id=ol.DD_TEAM_ID, location='Away City', name='Visitors', owner_id=2, owner_name='Away'),
}
FOOTER = '^n^^n^Game Log Legend^n^^c46^Critical Play^n^^c48^Run Scored^n^^n^UMPIRES^n^'
WINNING_PLAY = '^n^Home City Hunters batting. Batter singled. Runner scored.'


def half(name, runs=0, hits=0, errors=0):
    return f'^n^{name} batting. ^n^Runs: {runs} Hits: {hits} Walks: 0 Errors: {errors} Pitches: 12 '


def inning(number, top, bottom):
    return f'^n^^c46^Inning {number}:^c46^{top}{bottom}'


def walkoff():
    return {
        'game_type': 'ARENA', 'sub_mode': ol.DD_CASUAL_SUBMODE, 'uuid': UUID,
        'outcome': 'FINISHED', 'scheduled': 1,
        'ids': {'home': ol.DD_TEAM_ID, 'away': ol.DD_TEAM_ID},
        'players': {'home': ol.ACCOUNT_ID, 'away': 2},
        'totals': {'home': {'runs': 4, 'hits': 4}, 'away': {'runs': 3, 'hits': 1}},
        'fielding_errors': {'home': 0, 'away': 1},
        'log': (inning(1, half('Visitors', 3, 1), half('Hunters', 3, 3))
                + inning(2, half('Visitors'), WINNING_PLAY) + FOOTER),
    }


class WalkoffLineScore(unittest.TestCase):
    def test_paired_summary_uses_final_totals_for_the_walkoff_half(self):
        record = walkoff()
        state = {'h2h': {}}
        ol.remember_paired_box(state, {'record': record, 'teams': TEAMS}, 'latest_casual_box')
        state['h2h']['matches'] = {GAME: {'settlement': {'winner': 'home'}}}
        game = ET.fromstring(ol.casual_game_summary(UUID, state)).find('arena_game_summary/game')
        self.assertEqual([game.get(k) for k in ('innings', 'home_runs_1', 'home_runs_2',
                                               'away_runs_1', 'away_runs_2', 'away_errors')],
                         ['2', '3', '1', '3', '0', '1'])

    def test_decoded_aggregate_contains_fielding_errors_for_postgame(self):
        record = walkoff()
        record['pitching_outs'] = {'home': 6, 'away': 4}
        decoded = ol.decode_summary_record(score_bytes(record))
        self.assertEqual(decoded['fielding_errors'], {'home': 0, 'away': 1})

    def test_line_score_includes_the_tenth_inning(self):
        record = walkoff()
        record.update(scheduled=9, log=''.join(inning(i, half('Visitors'), half('Hunters')) for i in range(1, 9))
                      + inning(9, half('Visitors', 3, 1), half('Hunters', 3, 3))
                      + inning(10, half('Visitors'), half('Hunters', 1, 1, 1)) + FOOTER)
        last, runs, errors = ol.decode_line_score(record, TEAMS)
        game = ET.fromstring(ol.summary_response(TEAMS, record, last, runs, errors)).find('arena_game_summary/game')
        self.assertEqual([game.get(k) for k in ('innings', 'inning_10', 'home_runs_10', 'away_runs_10')],
                         ['10', '10', '1', '0'])

    def test_receipt_saves_played_innings_and_pairing_keeps_scheduled_innings(self):
        record = walkoff()
        report = pm.result_report(record, 'away')
        state = {}
        view = {'match_id': GAME, 'outcome': 'loss', 'side': 'away', 'role': 'join', 'mode': 'dd_casual',
                'settlement': {'status': 'agreed', 'winner': 'home', 'decided_by': 'score'},
                'report': report, 'summary': record, 'record': record, 'teams': TEAMS}
        with patch.object(ol, 'load_state', return_value=state), patch.object(ol, 'save_state'), \
                patch.object(ol, 'settle_casual_rewards'):
            self.assertTrue(ol.h2h_record_result(view))
            self.assertFalse(ol.h2h_record_result(view))
        receipt = state['h2h']['matches'][GAME]
        self.assertEqual((receipt['innings'], receipt['report']['innings']), (2, 1))

    def test_unverifiable_halves_are_rejected(self):
        record = walkoff()
        log = record['log']
        for changes in (
            {'log': log.replace('Inning 2:', 'Inning 3:')},
            {'log': log.replace('Home City Hunters', 'Unknown Club')},
            {'log': log.replace(WINNING_PLAY, WINNING_PLAY + '^n^Runs: 1 Hits: -1')},
            {'log': log.replace(WINNING_PLAY, '^n^Home City Hunters batting. ')},
            {'log': log.removesuffix(FOOTER)},
            {'scheduled': 3},
            {'outcome': 'QUIT'},
        ):
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                ol.decode_line_score({**record, **changes}, TEAMS)

    def test_a_persisted_box_without_error_aggregates_still_shows_runs(self):
        record = walkoff()
        del record['fielding_errors']
        last, runs, errors = ol.decode_line_score(record, TEAMS)
        self.assertEqual((last, runs['home'][2], errors['away']), (2, 1, 0))
