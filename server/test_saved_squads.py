"""Regular DD saved squads, using a synthetic collection and a temporary progress file."""

from copy import deepcopy
import json
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch
import xml.etree.ElementTree as ET

import olserver as server


class SavedSquads(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.path = Path(folder.name) / 'state.json'
        positions = list(server.SLOT_TEXT.values())[:8] + ['C'] * 5 + ['SP'] * 5 + ['RP'] * 8 + ['C']
        self.cards = [
            dict(item_id=i, roster_player_id=i, uuid=f'{i:032x}', name=f'Player {i}', team_id=1,
                 display_position=pos, is_hitter=pos not in ('SP', 'RP'), rarity='Gold', quantity=1,
                 series=server.CAPTAIN_SERIES if i in (1, 2) else 'Live', ovr=99 if i == 27 else 80)
            for i, pos in enumerate(positions, 1)
        ]
        mocks = patch.multiple(
            server, STATE_FILE=str(self.path), CARD_SOURCE='disc', cards=lambda state=None: self.cards,
            all_cards=lambda: self.cards, unlock_all_cards_enabled=lambda: False,
            playable_cards=lambda state=None: self.cards,
            player_art=lambda: {'override': {}}, player_fields=lambda card: {}, player_looks=lambda card: '',
            player_ratings=lambda card: '', looks_fields=lambda: [],
            exchange_reward_available=lambda rule: True,
        )
        mocks.start()
        self.addCleanup(mocks.stop)
        self.original = server.default_squad(self.cards)
        self.team = dict(server._cpu_team(server.DD_TEAM_ID, 'ABC', 'City', 'Home Club'),
                         home_uniform_id=5, logo='home')
        server.save_state(dict(squad=self.original, arena_team=self.team, captains={'position': 1}, bullpen_slots=1,
                               unrelated={'keep': True}))
        self.cache = {}
        self.sequence = 0

    def call(self, action, request_id=None, **params):
        self.sequence += 1
        req = dict(name='arena_squad.' + action, params=json.dumps(params),
                   id=self.sequence if request_id is None else request_id)
        xml, _ = server.conquest_transport_reply(self.cache, req, 'empty', None)
        root = ET.fromstring(xml)
        self.assertEqual(root.findtext('status/id'), '0')
        return root.find('response')

    def edit(self, action, **params):
        lineup = self.call(action, **params).find('arena_lineups')
        self.assertIsNotNone(lineup)
        self.assertEqual(len(lineup.findall('.//position')), 26)
        return lineup

    def test_legacy_reads_and_first_edit_keep_the_old_shape(self):
        before = self.path.read_bytes()
        menu = self.call('rarity_counts')
        self.assertEqual(menu.find('squads/squad').get('name'), 'Home Club')
        self.assertEqual([r.get('type') for r in menu.findall('squad_options/existing/opt')], ['1', '2', '3'])
        self.assertEqual([r.get('type') for r in menu.findall('squad_options/new/opt')], ['6'])
        self.assertEqual(len(menu.findall('counts/position')), 12)
        self.assertEqual(self.edit('view_lineup').get('capt_pos'), '1')
        self.assertEqual(self.path.read_bytes(), before)
        self.edit('swap_position', slot_from=0, slot_to=1)
        self.assertNotIn('saved_squads', server.load_state())
        self.assertEqual(server.load_state()['squad']['lineup'][0], [self.original['lineup'][0][0], self.original['lineup'][1][1]])

    def test_legacy_round_trip_keeps_inactive_and_uses_legacy_edits(self):
        self.edit('dupe', duplicate='1', num_squads='1')
        self.edit('rename', name='A & "B"')
        old = json.loads(self.path.read_text(encoding='utf8'))
        self.assertEqual(old['squad'], self.original)
        self.assertEqual(old['saved_squads']['slots'][0]['squad'], self.original)
        self.assertNotIn('squad', old['saved_squads']['slots'][1])
        # 27924bc writes the full dictionary after editing the top-level fields.
        old['squad']['lineup'][0:2] = reversed(old['squad']['lineup'][0:2])
        old['arena_team']['home_uniform_id'] = 7
        old['captains'] = {'position': 2}
        server.save_state(old)
        self.cache = {}
        self.edit('change', index='0')
        self.assertEqual(server.load_state()['squad'], self.original)
        self.assertEqual(server.load_state()['arena_team'], old['arena_team'])
        reply = self.edit('change', amount=-1)
        self.assertEqual(reply.get('name'), 'A & "B"')
        self.assertEqual(reply.get('capt_pos'), '2')
        self.assertEqual(server.load_state()['squad'], old['squad'])
        self.assertEqual(server.load_state()['arena_team']['home_uniform_id'], 7)
        self.assertEqual(server.load_state()['unrelated'], {'keep': True})
        self.assertEqual(self.edit('change', index=0).get('name'), 'Home Club')

    def test_copy_is_independent_and_new_picks_a_fresh_roster(self):
        self.edit('dupe', duplicate=1, num_squads=1)
        self.edit('assign_player', item_mlb_player_id=27, type='lineup', slot=0)
        self.edit('assign_captain', item_mlb_player_id=2, squad_type=0)
        team_edit = dict(name='New Club', home_uniform_id=6, logo='away', primary_hue=123)
        server.reply_body('arena_team.edit_team', 'empty', json.dumps(team_edit))
        updated = server.load_state()
        updated['arena_team']['equipment_slots'] = {'bat': 4}
        server.save_state(updated)
        with patch.object(server, 'save_state', wraps=server.save_state) as save:
            self.assertEqual(self.edit('change', amount=1).get('name'), 'New Club')
            save.assert_called_once()
        self.assertEqual(server.load_state()['squad'], self.original)
        self.assertEqual(server.load_state()['arena_team'], updated['arena_team'])
        self.assertEqual(server.load_state()['arena_team']['name'], 'New Club')
        self.assertEqual(server.load_state()['arena_team']['logo'], 'away')
        self.assertEqual(server.load_state()['arena_team']['home_uniform_id'], 6)
        for slot in server.load_state()['saved_squads']['slots']:
            self.assertNotIn('arena_team', slot)
        self.assertEqual(self.edit('view_lineup').get('capt_pos'), '1')
        self.assertEqual(self.edit('change', index=1).get('name'), 'Squad 2')
        self.assertEqual(server.load_state()['arena_team']['logo'], 'away')
        self.assertEqual(server.load_state()['arena_team']['home_uniform_id'], 6)
        self.assertEqual(server.load_state()['captains']['position'], 2)
        self.call('dupe', request_id=77, duplicate=0, gen_season=0)
        self.call('dupe', request_id=77, duplicate=0, gen_season=0)
        self.assertEqual(len(server.load_state()['saved_squads']['slots']), 3)
        self.assertIn(27, server.squad_ids(server.load_state()['squad']))
        self.assertNotIn('captains', server.load_state())
        self.edit('swap_position', slot_from=0, slot_to=4)
        self.edit('generate_lineup', squad_type=0, squad_index=0, gen_season=0)
        self.assertIn(27, server.squad_ids(server.load_state()['saved_squads']['slots'][0]['squad']))
        self.assertIn(27, server.squad_ids(server.load_state()['squad']))
        self.edit('generate_lineup', squad_type=0)
        self.assertIn(27, server.squad_ids(server.load_state()['squad']))
        self.assertEqual(server.load_state()['squad']['lineup'][0][0], 27)
        self.assertEqual(self.edit('change', index=0).get('capt_pos'), '1')

    def test_damage_recovers_legacy_lineup_and_preserves_original_once(self):
        legacy = server.load_state()
        cases = [
            None, [], {'active': 0, 'slots': 'wrong'},
            {'active': True, 'slots': [{}]}, {'active': 2, 'slots': [{}]},
            {'active': 0, 'slots': [{}, {'name': 'Missing'}]},
            {'active': 0, 'slots': [{}, {'squad': {'bench': []}}]},
            {'active': 0, 'slots': [{'squad': self.original}]},
            {'active': 0, 'slots': [{}, {'squad': self.original, 'captains': {'position': []}}]},
        ]
        for damaged in cases:
            with self.subTest(damaged=damaged), patch.object(server.progress_file, '_say') as log:
                server.save_state(dict(legacy, saved_squads=damaged))
                before = self.path.read_bytes()
                menu = self.call('rarity_counts')
                self.assertEqual(len(menu.findall('squads/squad')), 1)
                self.assertEqual(menu.find('squads/squad').get('name'), 'Home Club')
                self.assertEqual(self.edit('view_lineup').get('capt_pos'), '1')
                self.assertEqual(server.exchange_protected_cards(server.load_state()), set(range(1, 27)))
                self.assertEqual(self.path.read_bytes(), before)
                log.assert_not_called()
                self.assertEqual(self.edit('change', index=0).get('name'), 'Home Club')
                self.edit('rename', name='Recovered')
                state = server.load_state()
                self.assertEqual(state['saved_squads_damaged'], damaged)
                self.assertEqual(state['squad'], self.original)
                self.assertEqual(state['saved_squads'], {'active': 0, 'slots': [{'name': 'Recovered'}]})
                log.assert_called_once_with('DD: damaged saved squads set aside. Recovered the active lineup.')

    def test_missing_inactive_card_does_not_break_protection_or_list(self):
        self.cards.append(dict(self.cards[-1], item_id=28, roster_player_id=28, uuid=f'{28:032x}'))
        self.edit('dupe', duplicate=1, num_squads=1)
        self.edit('assign_player', slot=0, type='lineup', item_mlb_player_id=27)
        self.edit('assign_player', slot=1, type='lineup', item_mlb_player_id=28)
        self.edit('change', index=0)
        self.cards.pop()
        state = server.load_state()
        self.assertEqual(len(self.call('rarity_counts').findall('squads/squad')), 2)
        self.assertEqual(self.edit('view_lineup').get('name'), 'Home Club')
        self.assertEqual([r.get('index') for r in ET.fromstring(server.ranked_squad_check(state)).findall('.//squad')],
                         ['0'])
        self.assertIn(28, server.exchange_protected_cards(state))
        self.assertNotIn(27, server.exchange_eligible(state, SimpleNamespace(rarity='Gold')))
        cards = ET.fromstring(server.player_collection({'page': 1}, search=True))
        self.assertEqual(cards.find(".//item[@id='27']").get('in_squad'), '1')
        self.assertIsNone(cards.find(".//item[@id='28']"))
        for item in (27, 28):
            _, kind = server.reply_body('inventory.quick_sell', 'empty', json.dumps({'item_id': item}))
            self.assertEqual(kind, 'refused')
        self.assertEqual(server.load_state(), state)
        self.assertIn(27, server.program_exchange_inventory(state)[1])
        self.assertIsNone(self.call('change', index=1).find(".//position[@id='28']"))
        lineup = self.call('view_lineup')
        self.assertEqual(len(lineup.findall('.//position')), 25)
        self.assertIsNone(lineup.find(".//lineup/position[@display_order='2']"))
        with self.assertRaises(ValueError):
            server.freeze_dd_squad()
        self.assertEqual(server.load_state()['squad']['lineup'][1][0], 28)
        self.edit('assign_player', slot=1, type='lineup', item_mlb_player_id=2)
        self.assertEqual(server.load_state()['squad']['lineup'][1][0], 2)

    def test_refused_actions_and_bare_calls_leave_the_save_untouched(self):
        self.edit('dupe', duplicate=1, num_squads=1)
        before = self.path.read_bytes()
        for action, params in [('dupe', '{"duplicate":0,"num_squads":1}'),
                               ('dupe', '{"duplicate":1,"squad_index":3}'),
                               ('rename', '{"name":"   "}'), ('change', '{"amount":2}'),
                               ('generate_lineup', '{"gen_season":1}'), ('delete', '{}'),
                               ('dupe', '{}'), ('dupe', '{}')]:
            xml, kind = server.reply_body('arena_squad.' + action, 'empty', params)
            self.assertIn('unchanged', kind)
            if action == 'dupe' and params == '{}':
                self.assertEqual(kind, 'bare dupe: squad unchanged')
                self.assertFalse(len(ET.fromstring(xml).find('response')))
            self.assertEqual(self.path.read_bytes(), before)

    def test_limits_and_invalid_requests_leave_a_playable_reply(self):
        self.edit('rename', name='X')
        self.edit('dupe', duplicate=0, gen_season=1)
        self.assertEqual(len(self.call('rarity_counts').findall('squads/squad')), 1)
        self.edit('rename', name='0123456789')
        for count in (1, 2, 3):
            self.edit('dupe', duplicate=1, num_squads=count)
        menu = self.call('rarity_counts')
        self.assertEqual(len(menu.findall('squads/squad')), 4)
        self.assertEqual(menu.find('squads').get('active'), '3')
        self.assertEqual(menu.find('squads/squad').get('ovr'), '80')
        self.assertEqual([r.get('is_active') for r in menu.findall('squads/squad')], ['0', '0', '0', '1'])
        self.assertEqual([r.get('type') for r in menu.findall('squad_options/existing/opt')], ['1', '3', '4'])
        self.assertFalse(menu.findall('squad_options/new/opt'))
        before = self.path.read_bytes()
        for action, args in [
            ('dupe', dict(duplicate=1, num_squads=4)), ('delete', {}),
            ('delete', dict(squad_index=4)), ('change', dict(index=-1)), ('change', dict(amount=2)),
            ('change', dict(index=0, amount=1)), ('change', dict(index=0, unknown=True)),
            ('generate_lineup', dict(unexpected=1)), ('rename', {}),
        ]:
            with self.subTest(action=action, args=args):
                self.edit(action, **args)
                self.assertEqual(self.path.read_bytes(), before)
        for name in ('', ' ', 'a\nb', 'a\x00b', 'a\u202eb', '12345678901', 2):
            self.edit('rename', name=name)
            self.assertEqual(self.path.read_bytes(), before)
        self.edit('change', index=0)
        self.assertEqual(self.edit('view_lineup').get('name'), '0123456789')
        self.edit('rename', squad_index=2, name='Away')
        self.assertEqual(self.edit('change', index=2).get('name'), 'Away')
        self.assertEqual(self.edit('change', amount=-1).get('name'), 'Squad 2')
        self.assertEqual(self.edit('change', amount=1).get('name'), 'Away')

    def test_delete_confirmation_fallback_and_retries(self):
        self.edit('delete', squad_index=0)
        self.assertNotIn('deleted_squads', server.load_state())
        for count in (1, 2, 3):
            self.edit('dupe', duplicate=1, num_squads=count)
        self.edit('change', index=1)
        self.edit('rename', name='Removed')
        self.call('delete', request_id=100, squad_index=1)
        self.call('delete', request_id=100, squad_index=1)
        state = server.load_state()
        self.assertEqual(state['saved_squads']['active'], 1)
        self.assertEqual(len(state['saved_squads']['slots']), 3)
        self.assertEqual(state['deleted_squads'][-1]['name'], 'Removed')
        self.assertEqual(state['deleted_squads'][-1]['squad'], self.original)
        self.assertGreater(state['deleted_squads'][-1]['time'], 0)
        self.assertEqual(self.edit('change', index=1).get('name'), 'Squad 3')
        self.assertNotIn('Removed', ET.tostring(self.call('rarity_counts'), encoding='unicode'))
        self.call('delete', request_id=100, squad_index=1)
        self.assertEqual(server.load_state(), state)
        self.edit('delete', squad_index=1)
        self.assertEqual(self.edit('view_lineup').get('name'), 'Squad 4')
        self.edit('delete', squad_index=1)
        self.assertEqual(self.edit('view_lineup').get('name'), 'Home Club')
        self.assertEqual(server.load_state()['deleted_squads'][-1]['name'], 'Squad 4')

    def test_new_ids_are_presses_and_archive_keeps_latest_four(self):
        old = server.load_state()
        old['deleted_squad'] = dict(name='Old', squad=self.original, time=1)
        server.save_state(old)
        for _ in range(3):
            self.edit('dupe', duplicate=1, squad_index=0)
        self.assertEqual(len(server.load_state()['saved_squads']['slots']), 4)
        for _ in range(3):
            self.edit('delete', squad_index=1)
        state = server.load_state()
        self.assertNotIn('deleted_squad', state)
        self.assertEqual([x['name'] for x in state['deleted_squads']], ['Old', 'Squad 2', 'Squad 3', 'Squad 4'])
        self.edit('dupe', duplicate=0, gen_season=0)
        self.edit('delete', squad_index=1)
        archive = server.load_state()['deleted_squads']
        self.assertEqual([x['name'] for x in archive], ['Squad 2', 'Squad 3', 'Squad 4', 'Squad 2'])
        self.assertEqual(archive[0]['captains'], {'position': 1})

    def test_short_roster_is_selectable_and_protected(self):
        self.edit('dupe', duplicate=1, num_squads=1)
        self.edit('assign_player', slot=0, item_mlb_player_id=27)
        state = server.load_state()
        state['squad']['bench'] = state['squad']['bench'][:2]
        server.save_state(state)
        self.edit('change', index=0)
        self.assertEqual(len(self.call('rarity_counts').findall('squads/squad')), 2)
        self.assertIn(27, server.exchange_protected_cards(server.load_state()))
        self.call('rename', squad_index=1, name='Repair')
        self.assertEqual(len(self.call('change', index=1).findall('.//position')), 24)
        self.assertEqual(self.call('view_lineup').find('arena_lineups').get('name'), 'Repair')
        with self.assertRaises(ValueError):
            server.freeze_dd_squad()
        self.edit('delete', squad_index=1)
        state = server.load_state()
        self.assertNotIn('saved_squads_damaged', state)
        self.assertEqual(state['deleted_squads'][0]['name'], 'Repair')

    def test_scoped_reads_and_writes(self):
        self.edit('rename', name='Regular')
        before = self.path.read_bytes()
        for scope in (dict(squad_type=4), dict(singles_criteria='test'), dict(squad_type=3),
                      dict(squad_type=0, tournament_team=1), dict(squad_type=1)):
            if scope.get('squad_type') != 1:
                self.assertEqual(self.edit('view_lineup', **scope).get('name'), 'Home Club')
            self.assertTrue(self.call('filter_inventory', filt_pos=1, per_page=7, **scope).findall('.//arena_card'))
            self.assertFalse(self.call('rarity_counts', **scope).findall('.//opt'))
            server.reply_body('arena_squad.swap_position', 'empty', json.dumps(dict(scope, slot_from=0, slot_to=1)))
            self.assertEqual(self.path.read_bytes(), before)
        self.assertEqual(self.edit('view_lineup', squad_type=0, tournament_team='').get('name'), 'Home Club')
        self.edit('swap_position', slot_from=0, slot_to=1, squad_type=0, tournament_team='')
        self.assertNotEqual(self.path.read_bytes(), before)

    def test_replayed_toggle_swap_cycle_and_copy(self):
        self.call('dupe', request_id=40, duplicate=1, squad_index=0)
        self.call('change', request_id=41, amount=1)
        self.call('swap_player', request_id=42, slot_from=0, slot_to=1)
        self.call('assign_captain', request_id=43, item_mlb_player_id=1)
        before = self.path.read_bytes()
        self.call('dupe', request_id=40, duplicate=1, squad_index=0)
        self.call('change', request_id=41, amount=1)
        self.call('swap_player', request_id=42, slot_from=0, slot_to=1)
        self.call('assign_captain', request_id=43, item_mlb_player_id=1)
        self.assertEqual(self.path.read_bytes(), before)
        self.assertEqual(server.load_state()['saved_squads']['active'], 0)
        self.assertEqual(self.edit('view_lineup').get('capt_pos'), '0')

    def test_exchange_and_quick_sell_protect_all_squads(self):
        self.edit('dupe', duplicate=1, num_squads=1)
        self.edit('dupe', duplicate=1, num_squads=1)
        self.assertEqual(len(server.load_state()['saved_squads']['slots']), 2)
        self.edit('assign_player', slot=0, type='lineup', item_mlb_player_id=27)
        state = server.load_state()
        self.assertEqual(server.exchange_protected_cards(state), set(range(1, 28)))
        rule = SimpleNamespace(rarity='Gold')
        self.assertFalse(server.exchange_eligible(state, rule))
        self.assertEqual(server.program_exchange_inventory(state)[1], set(range(1, 28)))
        query = dict(item_ids='1', item_qtys='1')
        with patch.object(server, 'program_exchange_progress', return_value=(0, True)):
            with self.assertRaisesRegex(server.ExchangeRefusal, 'last copy'):
                server.program_exchange_advance(state, 123, SimpleNamespace(matches=lambda c: True), query)
        for item in (1, 27):
            xml, kind = server.reply_body('inventory.quick_sell', 'empty', json.dumps({'item_id': item}))
            self.assertEqual(kind, 'refused')
            self.assertEqual(server.load_state(), state)
        self.edit('delete', squad_index=0)
        self.assertEqual(set(server.exchange_eligible(server.load_state(), rule)), {1})

    def test_other_modes_use_their_own_rosters_and_frozen_games_stay_frozen(self):
        other = deepcopy(self.original)
        other['lineup'][0][0] = 27
        mini = dict(squad=other, id=1, version=1)
        event = dict(squad=other)
        br = dict(picks=server.squad_ids(other))
        self.edit('dupe', duplicate=1, num_squads=1)
        self.edit('swap_position', slot_from=0, slot_to=1)
        state = server.load_state()
        state['mini_season'] = mini
        state['conquest'] = {'pending': None}
        state['showdown'] = {'run': {'squad': other}}
        state['h2h'] = {'events': {'1': event}, server.BR_MODE: {'active_run': 1, 'runs': {'1': br}}}
        server.save_state(state)
        event_rules = SimpleNamespace(id='1', team_max=99)
        with patch.object(server, 'events_enabled', return_value=True), \
                patch.object(server, 'event_rotation', return_value=(event_rules, 1, 0)), \
                patch.object(server, 'event_pool', return_value=self.cards):
            self.assertEqual(self.edit('view_lineup', squad_type=2).find('.//position').get('id'), '27')
            params = server.event_squad_params('arena_squad.swap_position', '{"slot_from":0,"slot_to":1}')
            self.assertEqual(self.edit('swap_position', **json.loads(params)).find('.//position').get('id'), '27')      # the order stays
            self.assertEqual(server.load_state()['squad'], state['squad'])
            self.assertEqual(server.event_squad_params('arena_squad.dupe', '{}'), '{}')
            self.assertEqual(server.event_squad_params('arena_squad.change', '{"squad_type":0}'), '{"squad_type":0}')
            self.edit('swap_position', squad_type=2, slot_from=0, slot_to=1)
        with patch.object(server, 'br_enabled', return_value=True):
            self.assertEqual(self.edit('view_lineup', squad_type=1).find('.//position').get('id'), '27')
        self.assertEqual(self.edit('view_lineup', squad_type=6, mini_run_id=1).find('.//position').get('id'), '27')
        self.assertEqual(self.edit('view_lineup', mini_squad_id=6, mini_run_id=1).find('.//position').get('id'), '27')
        board = patch.object(server, 'conquest_map', return_value={})
        board.start()
        self.addCleanup(board.stop)
        token = server.CQ_CHOOSER.set(True)
        try:
            xml, _ = server.reply_body('arena_squad.content_season_check', 'empty', '{}')
            self.assertEqual([r.get('name') for r in ET.fromstring(xml).findall('.//squad')], ['Home Club', 'Squad 2'])
        finally:
            server.CQ_CHOOSER.reset(token)
        snapshot, online = server.freeze_dd_squad()
        self.assertEqual(snapshot['roster'], state['squad'])
        ranked = ET.fromstring(server.ranked_squad_check(state))
        self.assertEqual([r.get('index') for r in ranked.findall('.//squad')], ['0', '1'])
        self.assertEqual(ranked.find('.//squad').get('is_szn_squad'), '0')
        self.edit('change', index=0)
        self.assertEqual(server.restore_dd_squad(snapshot).view, online.view)
        self.assertEqual(server.freeze_dd_squad()[0]['roster'], self.original)
        for squad_type in (1, 2, 4, 6):
            server.reply_body('arena_squad.generate_lineup', 'empty', json.dumps({'squad_type': squad_type}))
            self.assertEqual(server.load_state()['squad'], self.original)
        for key in ('h2h', 'mini_season', 'showdown', 'conquest'):
            self.assertEqual(server.load_state()[key], state[key])

    def test_unlock_overlay_stays_with_its_slot(self):
        with patch.object(server, 'unlock_all_cards_enabled', return_value=True):
            self.edit('dupe', duplicate=1, num_squads=1)
            self.edit('assign_player', slot=0, type='lineup', item_mlb_player_id=27)
            self.edit('assign_captain', item_mlb_player_id=2)
            self.edit('change', index=0)
            self.assertEqual(server.active_saved_squad(server.load_state()), self.original)
            self.assertEqual(self.edit('view_lineup').get('capt_pos'), '1')
            self.edit('change', index=1)
            self.assertIn(27, server.squad_ids(server.active_saved_squad(server.load_state())))
            self.assertEqual(self.edit('view_lineup').get('capt_pos'), '2')
        self.assertEqual(server.active_saved_squad(server.load_state()), self.original)
        self.assertIn(27, server.exchange_protected_cards(server.load_state()))


if __name__ == '__main__':
    unittest.main()
