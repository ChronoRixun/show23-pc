"""Synthetic DD rosters, including a legacy save and a mixed-version match."""

from copy import deepcopy
import json
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch
import xml.etree.ElementTree as ET

import olserver as server


class BullpenSlots(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.path = Path(folder.name) / 'state.json'
        positions = ['C', '1B', '2B', '3B', 'SS', 'LF', 'CF', 'RF'] + ['C'] * 5
        positions += ['SP'] * 5 + ['CP'] + ['RP'] * 7
        self.cards = [
            dict(item_id=i, roster_player_id=i, uuid=f'{i:032x}', name=f'Card {i}', team_id=1,
                 display_position=pos, display_secondary_positions='1B,2B,3B,SS,LF,CF,RF',
                 is_hitter=i <= 13, rarity='Common', quantity=1, series='Live', ovr=90 - i,
                 contact_right=50, power_right=50)
            for i, pos in enumerate(positions, 1)
        ]
        self.team = server._cpu_team(server.DD_TEAM_ID, 'ABC', 'City', 'Club')
        self.old = dict(lineup=[[i, i] for i in range(1, 10)], bench=list(range(10, 14)),
                        starters=list(range(14, 19)), relief=list(range(19, 27)))
        mocks = patch.multiple(
            server, STATE_FILE=str(self.path), all_cards=lambda: self.cards,
            cards=lambda state=None: self.cards, playable_cards=lambda state=None: self.cards,
            unlock_all_cards_enabled=lambda: False, player_art=lambda: {'override': {}},
            player_fields=lambda card: {}, player_looks=lambda card: '', player_ratings=lambda card: '',
            looks_fields=lambda: [], actionshot_handle=lambda card: 'GENERIC')
        mocks.start()
        self.addCleanup(mocks.stop)

    def roles(self, saved, team=None):
        body = server.team_reply(server.current_squad(saved), team or self.team)
        return {int(p.get('item_id')): tuple(int(p.get(k)) for k in ('pitching_role', 'pitching_position', 'role'))
                for p in ET.fromstring(body).findall('.//arena_player')}

    def test_slot_seven_closes_even_with_a_natural_cp_in_setup(self):
        saved = dict(self.old, relief=[20, 21, 22, 23, 24, 25, 19, 26])
        rows = ET.fromstring(server.lineup_reply(server.current_squad(saved), self.team)).findall('.//relief/position')
        self.assertEqual([int(p.get('item_id')) for p in rows], saved['relief'])
        roster = self.roles(saved)
        self.assertEqual([roster[i] for i in saved['relief']],
                         [(5, 0, 1), (4, 0, 1), (4, 1, 1), (4, 2, 1), (4, 3, 1),
                          (3, 0, 1), (3, 1, 2), (2, 0, 1)])
        self.assertEqual([roster[i] for i in range(14, 19)], [(1, n, 0) for n in range(5)])

    def test_starter_keeps_selection_and_all_old_roles(self):
        chosen, saved = server.choose_disc_starter(self.cards)
        expected = [13, *range(2, 9), 12, *range(18, 13, -1), 19, *range(26, 19, -1), 11, 10, 9, 1]
        self.assertEqual(json.dumps(chosen).encode(), json.dumps([f'{i:032x}' for i in expected]).encode())
        self.assertEqual(sorted(server.squad_ids(saved)), list(range(1, 27)))
        old = dict(saved, relief=expected[14:22])
        self.assertEqual(self.roles(saved), self.roles(old, dict(self.team, id=1)))
        self.assertEqual(saved['relief'], [20, 24, 23, 22, 21, 26, 25, 19])

    def test_best_squad_and_events_preserve_cp_priority(self):
        self.cards[22]['display_position'] = 'CP'
        self.cards[18]['display_position'] = 'RP'
        for build in (server.default_squad, server.generate_event_squad):
            saved = build(self.cards)
            self.assertEqual(saved['relief'], [26, 21, 22, 24, 25, 19, 20, 23])
            self.assertEqual(self.roles(saved), self.roles(self.old, dict(self.team, id=1)))

    def test_no_cp_uses_best_rp_even_in_a_low_first_pool(self):
        self.cards[18]['display_position'] = 'RP'
        for pool in (self.cards, self.cards[::-1]):
            saved = server.default_squad(pool)
            self.assertEqual(saved['relief'][7], 19)
            self.assertEqual(self.roles(saved)[19], (2, 0, 1))

    def test_generate_best_squad_updates_the_requested_saved_slot(self):
        self.cards[18]['display_position'] = 'RP'
        self.cards[24]['ovr'] = 99
        server.save_state(dict(squad=self.old, arena_team=self.team, bullpen_slots=1,
                               saved_squads=dict(active=0, slots=[{}, {'squad': self.old}])))
        server.manage_squad('arena_squad.generate_lineup', '{"squad_index":1}')
        state = server.load_state()
        self.assertEqual(state['squad'], self.old)
        self.assertEqual(state['saved_squads']['slots'][1]['squad']['relief'][7], 25)

    def test_first_save_marks_a_new_profile(self):
        state = server.load_state()
        state['disc_starter'], state['squad'] = server.choose_disc_starter(self.cards)
        server.save_state(state)
        self.assertEqual(json.loads(self.path.read_text())['bullpen_slots'], 1)

    def test_showdown_pick_replaces_the_original_first_loan(self):
        self.cards.extend(dict(self.cards[-1], item_id=i, roster_player_id=i, name=f'Loan {i}',
                               uuid=f'{i:032x}', ovr=99) for i in range(27, 31))
        state = {}
        with patch.object(server, 'active_title_content', return_value=SimpleNamespace(showdowns={})), \
                patch.object(server, 'SHOWDOWN_ROUNDS', (('relief', ('RP', 'CP')),)):
            run = server.showdown_create(state, {}, {'raid_id': server.SHOWDOWN_RAID_ID})
        self.assertEqual(run['squad']['relief'][7], 19)
        run['paid'] = True
        selected = run['draft'][0]['offers'][0]
        self.assertTrue(server.showdown_pick(state, run, {'item_mlb_player_id': selected}))
        # The lowest-rated loan was 26, even though the natural CP was 19.
        expected = dict(run['squad'], relief=[selected, 25, 24, 23, 22, 21, 20, 19])
        self.assertEqual(self.roles(run['squad']), self.roles(expected, dict(self.team, id=1)))
        self.assertNotIn('draft_relief', run)

    def test_saved_event_and_showdown_migrate_without_changing_a_frozen_view(self):
        run = dict(squad=self.old, paid=True, picks=[], draft=[dict(group='relief', slot=0, offers=[27])])
        event = dict(squad=self.old, active_run=1, runs={'1': {'wins': 1, 'losses': 0}})
        frozen = dict(roster=self.old, view_sha256='fixture')
        server.save_state(dict(showdown={'authored': {'1': {'run': run}}},
                               h2h={'events': {'1': event}, 'matches': {'1': frozen}}))
        state = server.load_state()
        entry = state['h2h']['events']['1']
        self.assertEqual(entry['squad']['relief'][7], 19)
        self.assertEqual(entry['runs'], event['runs'])
        self.assertEqual(state['h2h']['matches']['1'], frozen)
        run = state['showdown']['authored']['1']['run']
        self.assertEqual(run['squad']['relief'][7], 19)
        self.cards.append(dict(self.cards[-1], item_id=27, roster_player_id=27, name='Loan', ovr=99))
        self.assertTrue(server.showdown_pick(state, run, {'item_mlb_player_id': 27}))
        self.assertEqual(run['squad']['relief'][7], 27)
        self.assertNotIn(19, run['squad']['relief'])

    def test_cpu_other_teams_and_short_pens_keep_old_rule(self):
        saved = dict(self.old, relief=[20, 21, 22, 23, 24, 25, 19, 26])
        for team in (dict(self.team, id=1), dict(self.team, id=12310)):
            self.assertEqual(self.roles(saved, team)[19], (2, 0, 2))
        saved['relief'].pop()
        self.assertEqual(self.roles(saved)[19], (2, 0, 2))

    def test_ranked_legacy_pens_keep_all_roles(self):
        for closer, expected in ((22, 22), (None, 19)):
            with self.subTest(closer=closer):
                for card in self.cards[18:]:
                    card['display_position'] = 'CP' if card['item_id'] == closer else 'RP'
                    card['ovr'] = 90 - card['item_id']
                # Beta.6 saved the ranked picks directly, before assigning roles.
                pool = sorted(self.cards, key=lambda card: -card['ovr'])
                relief = server.pick_squad(pool)[4]
                saved = dict(self.old, relief=[card['item_id'] for card in relief])
                before = self.roles(saved, dict(self.team, id=1))
                server.save_state(dict(squad=saved))
                migrated = server.load_state()['squad']
                self.assertEqual(migrated['relief'][7], expected)
                self.assertEqual(self.roles(migrated), before)
                self.assertEqual(server.load_state()['squad'], migrated)

    def test_equal_ratings_show_no_order_so_the_pen_stays(self):
        for card in self.cards[18:]:
            card['ovr'] = 72
        server.save_state(dict(squad=self.old))
        self.assertEqual(server.load_state()['squad'], self.old)

    def test_a_closer_chosen_by_the_player_stays(self):
        # The starter's old order was the natural closer, then seven relievers of nearly the same rating.
        for card in self.cards[18:]:
            card['ovr'] = 64
        self.cards.append(dict(self.cards[25], item_id=27, roster_player_id=27, uuid=f'{27:032x}', name='Star', ovr=91))
        starter = [card['uuid'] for card in self.cards[:26]]
        starter = starter[:8] + starter[8:9] + starter[13:26] + starter[9:13]
        cases = (
            ('untouched', [19, 20, 21, 22, 23, 24, 25, 26], 19),
            ('star in the middle, closer slot untouched', [19, 20, 27, 22, 23, 24, 25, 26], 19),
            ('only middle and setup swapped', [19, 24, 21, 22, 23, 20, 25, 26], 19),
            ('star moved into the closer slot', [19, 20, 26, 22, 23, 24, 25, 27], 27),
            ('star instead of the last card', [19, 20, 21, 22, 23, 24, 25, 27], 27),
            ('another starter card moved there', [19, 20, 21, 26, 23, 24, 25, 22], 22),
        )
        for name, relief, closer in cases:
            with self.subTest(name):
                self.path.unlink(missing_ok=True)
                server.progress_file.forget()
                saved = dict(self.old, relief=relief)
                server.save_state(dict(squad=saved, disc_starter=starter))
                loaded = server.load_state()['squad']
                self.assertEqual(self.roles(loaded)[closer], (2, 0, 2 if closer == 19 else 1))
                self.assertEqual(loaded['relief'], [relief[7], *relief[1:7], relief[0]] if closer == 19 else relief)

    def test_player_swap_breaks_ranked_pattern(self):
        self.cards[18]['display_position'] = 'RP'
        self.cards[21]['display_position'] = 'CP'
        saved = deepcopy(self.old)
        self.assertTrue(server.swap_squad_slots(saved, dict(slot_from=1, slot_to=2,
                                                           type1='relief', type2='relief')))
        server.save_state(dict(squad=saved))
        self.assertEqual(server.load_state()['squad'], saved)
        self.assertEqual(self.roles(saved)[26], (2, 0, 1))

    def test_ranked_pen_with_closer_already_last_stays_put(self):
        self.cards[18]['display_position'] = 'RP'
        self.cards[25]['display_position'] = 'CP'
        server.save_state(dict(squad=self.old))
        self.assertEqual(server.load_state()['squad'], self.old)

    def test_migration_and_real_edit_survive_reload(self):
        server.save_state(dict(squad=self.old, arena_team=self.team))
        migrated = server.load_state()
        self.assertEqual(migrated['squad']['relief'], [26, 22, 23, 24, 25, 20, 21, 19])
        self.assertEqual(self.roles(migrated['squad']), self.roles(self.old, dict(self.team, id=1)))
        self.assertEqual(json.loads(self.path.read_text())['bullpen_slots'], 1)
        server.squad_swap(json.dumps(dict(slot_from=7, slot_to=0, type1='relief', type2='relief')))
        with patch.object(server, 'save_state') as save:
            changed = server.load_state()['squad']
            self.assertEqual(changed['relief'], [19, 22, 23, 24, 25, 20, 21, 26])
            self.assertEqual(self.roles(changed)[26], (2, 0, 1))
            save.assert_not_called()

    def test_saved_deleted_and_unlocked_squads_migrate_together(self):
        other = dict(self.old, relief=[20, 21, 22, 23, 24, 25, 19, 26])
        missing = dict(self.old, relief=[19, 20, 21, 22, 23, 24, 25, 99])
        state = dict(squad=self.old, unlocked_squad=self.old, deleted_squad={'squad': self.old},
                     deleted_squads=[{'squad': other, 'unlocked_squad': self.old}],
                     saved_squads=dict(active=0, slots=[{}, dict(squad=self.old, unlocked_squad=self.old),
                                                        dict(squad=missing)]),
                     mini_season={'squad': self.old})
        server.save_state(state)
        with patch.object(server, 'save_state', wraps=server.save_state) as save:
            result = server.load_state()
            self.assertEqual(server.load_state(), result)
            save.assert_called_once()
        slots = server.saved_squads(result)
        self.assertFalse(slots.damaged)
        expected = server.default_squad(self.cards)['relief']
        for row in (result, slots.slots[1], result['deleted_squad'], result['deleted_squads'][0]):
            self.assertEqual(row.get('unlocked_squad', row['squad'])['relief'], expected)
        self.assertEqual(slots.slots[1]['squad']['relief'], expected)
        self.assertEqual(slots.slots[2]['squad'], missing)
        self.assertEqual(result['deleted_squads'][0]['squad'], other)
        self.assertEqual(result['mini_season'], state['mini_season'])

    def test_missing_import_outside_bullpen_leaves_squad_alone(self):
        saved = dict(self.old, bench=[10, 11, 12, 99])
        server.save_state(dict(squad=saved))
        self.assertEqual(server.load_state()['squad'], saved)
        self.cards.append(dict(self.cards[9], item_id=99))
        self.assertEqual(server.load_state()['squad'], saved)

    def test_pending_save_keeps_order_and_marker_together(self):
        server.save_state(dict(squad=self.old))
        progress = server.progress_file.progress(str(self.path))
        with patch.object(progress, '_store'):
            result = server.load_state()
            self.assertEqual(result['squad']['relief'][7], 19)
            self.assertEqual(server.load_state(), result)
            self.assertEqual(json.loads(self.path.read_text())['squad'], self.old)
        progress.flush()
        self.assertEqual(json.loads(self.path.read_text()), result)

    def test_mini_player_uses_old_rule_despite_dd_team_id(self):
        saved = dict(self.old, relief=[20, 21, 22, 23, 24, 25, 19, 26])
        with patch.object(server, 'mini_standings', return_value=([(0, 0)], None, None, None, None)):
            view = server.mini_team_reply({'arena_team': self.team}, {'squad': saved}, 0)
        closer = ET.fromstring(view).find('.//arena_player[@pitching_role="2"]')
        self.assertEqual(closer.get('item_id'), '19')

    def test_peer_rebuild_rejects_a_different_role_map(self):
        saved = dict(self.old, relief=[20, 21, 22, 23, 24, 25, 19, 26])
        server.save_state(dict(squad=saved, arena_team=self.team))
        snapshot, local = server.freeze_dd_squad()
        self.assertEqual(server.restore_dd_squad(snapshot).view, local.view)
        legacy = deepcopy(snapshot)
        old_view = server.team_reply(local.roster, dict(local.team, id=server.DD_TEAM_ID), local.captains,
                                     parallels=local.parallels, mini=True)
        legacy['view_sha256'] = server.dd_view_digest(old_view)
        with self.assertRaisesRegex(ValueError, 'playing views differ'):
            server.restore_dd_squad(legacy)


if __name__ == '__main__':
    unittest.main()
