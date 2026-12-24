"""Rewards that needed the card import are paid once it is there. Every card, pack and program here is made up."""

import copy
import json
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import olserver as server

A, B, C = ({'item_id': 990001 + n, 'uuid': f'{990001 + n:032x}', 'name': f'Player {n}', 'roster_player_id': 1 + n,
            'display_position': 'CF', 'quantity': 1, 'series': 'Test'} for n in range(3))
CHOICE, OTHER_CHOICE = 599001, 599002
PLAIN = server.SHOW_PACK
PARALLEL, SIMPLE = 799001, 799002


def tier(threshold, **reward):
    return {'threshold': threshold, 'reward': reward}


def card_reward(card, **more):
    return dict(kind='card', item_id=card['item_id'], uuid=card['uuid'], **more)


def content():
    """One program with parallel goals, one with stages, and one collection."""
    return SimpleNamespace(
        missions={},
        programs={
            PARALLEL: {'id': PARALLEL, 'parallel_goals': True, 'tiers': [
                tier(5, kind='stubs', amount=100), tier(10, **card_reward(A, stubs=50, xp=7)),
                tier(20, kind='pack', products=(CHOICE,), quantity=2), tier(30, kind='pack', product_id=PLAIN)]},
            SIMPLE: {'id': SIMPLE, 'tiers': [
                tier(10, kind='stubs', amount=100),
                tier(20, kind='pack', product_id=OTHER_CHOICE, replaces=PLAIN)]}},
        collections={'groups': {}, 'collections': {'901': {
            'id': '901', 'selector': {}, 'tiers': [{'threshold': 'all', 'reward': card_reward(C)}]}}})


class OwedRewardTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.path = Path(folder.name) / 'state.json'
        self.imported = False
        self.content = content()
        choices = {CHOICE: {'rounds': [{'picks': 1, 'options': [990101, 990102]}]},
                   OTHER_CHOICE: {'rounds': [{'picks': 1, 'options': [990201, 990202]}]}}

        def offer(pack):
            if not self.imported:
                raise server.ShopRefusal('no import')
            return pack['rounds'], {}

        catalogue = lambda: [A, B, C] if self.imported else [B]
        art = {'override': {card['item_id']: (f'ART{card["item_id"]}', card['item_id']) for card in (A, B, C)}}
        for item in (patch.object(server, 'STATE_FILE', str(self.path)),
                     patch.object(server, 'active_title_content', side_effect=lambda: self.content),
                     patch.object(server, 'all_cards', side_effect=catalogue),
                     patch.object(server, 'card_by_id',
                                  side_effect=lambda number: next((c for c in catalogue() if c['item_id'] == number), None)),
                     patch.object(server, 'player_art', return_value=art),
                     patch.object(server, 'choice_pack_products', return_value=choices),
                     patch.object(server, 'choice_pack_offer', side_effect=offer),
                     patch.object(server, 'collection_members', side_effect=lambda selector: iter([('Player', B)])),
                     patch.object(server, 'queue_profile_xp',
                                  side_effect=lambda profile, xp: profile.update(xp=profile.get('xp', 0) + xp))):
            item.start()
            self.addCleanup(item.stop)

    def earn(self, state, *, points=100):
        """Reach every tier of both programs, as a finished game does."""
        rows = state.setdefault('profile', {}).setdefault('authored_programs', {})
        for number, program in self.content.programs.items():
            saved = rows.setdefault(str(number), {'cycle': 1, 'units': {}})
            server.grant_authored_tiers(state, program, saved, points)

    def start(self, state=None):
        """One server start: what it logs, and the saved progress."""
        if state is not None:
            server.save_state(state)
        lines = []
        server.pay_owed_rewards_at_start(lines.append)
        return lines, server.load_state(migrate_team=False)

    def holdings(self, state):
        shop = state.get('pack_shop', {})
        return (state['profile'].get('stubs', 0), shop.get('gained_cards', {}), sorted(shop.get('owned_packs', {}).values()))

    def old_save(self):
        """A save as an older version leaves it: Stubs paid, nothing noted."""
        state = {}
        self.earn(state)
        del state['profile']['owed_rewards']
        return state

    def test_import_before_playing_owes_nothing(self):
        self.imported = True
        state = {}
        self.earn(state)
        self.assertNotIn('owed_rewards', state['profile'])
        before = self.holdings(state)
        self.assertEqual(before[1], {A['uuid']: 1})
        self.assertEqual(before[2], sorted([CHOICE, CHOICE, PLAIN, OTHER_CHOICE]))
        lines, after = self.start(state)
        self.assertEqual((lines, self.holdings(after)), ([], before))

    def test_import_after_playing_pays_the_real_rewards_once(self):
        state = {}
        self.earn(state)
        stubs, cards, packs = self.holdings(state)
        self.assertEqual((stubs, cards, packs), (100 + 50 + 300 + 300 + 100 + 300, {}, [PLAIN]))
        self.assertEqual(len(state['profile']['owed_rewards']), 3)
        lines, waiting = self.start(state)              # a start in between, still without the import
        self.assertEqual(self.holdings(waiting), (stubs, {}, [PLAIN]))
        self.assertIn('3 wait for the card import', lines[0])
        self.imported = True
        lines, paid = self.start()
        self.assertIn('3 earned before the card import', lines[0])
        self.assertEqual(self.holdings(paid), (stubs, {A['uuid']: 1}, sorted([PLAIN, CHOICE, CHOICE, OTHER_CHOICE])))
        self.assertEqual(paid['profile']['xp'], 7, 'the XP was paid at the time')
        self.assertNotIn('owed_rewards', paid['profile'])
        bytes_ = self.path.read_bytes()
        for _ in range(3):
            self.assertEqual(self.start()[0], [])
        self.assertEqual(self.path.read_bytes(), bytes_)
        self.earn(paid)
        self.assertEqual(self.holdings(paid), self.holdings(json.loads(bytes_)), 'the same round pays nothing again')

    def test_an_old_save_gets_what_it_missed_once(self):
        old = self.old_save()
        before = self.holdings(old)
        self.imported = True
        _, paid = self.start(old)
        # Two packs of the parallel program, one of the simple one, and the card.
        self.assertEqual(self.holdings(paid), (before[0], {A['uuid']: 1}, sorted([PLAIN, CHOICE, CHOICE, OTHER_CHOICE])))
        bytes_ = self.path.read_bytes()
        self.assertEqual(self.start()[0], [])
        self.assertEqual(self.path.read_bytes(), bytes_)

    def test_an_old_save_is_looked_at_once_and_waits_for_the_import(self):
        _, waiting = self.start(self.old_save())
        self.assertEqual(len(waiting['profile']['owed_rewards']), 3)
        _, again = self.start()
        self.assertEqual(again, waiting)
        self.imported = True
        _, paid = self.start()
        self.assertEqual(paid['pack_shop']['gained_cards'], {A['uuid']: 1})

    def test_received_rewards_are_not_owed(self):
        old = self.old_save()
        shop = old['pack_shop']
        shop['gained_cards'] = {A['uuid']: 1}           # also when the player traded it away later
        old['exchanges'] = {'spent_cards': {A['uuid']: 1}}
        shop['owned_packs']['610900'] = OTHER_CHOICE    # still closed
        shop['choice_drafts'] = {'610901': {'receipts': [{'picks': [990102], 'selected': [990102], 'reply': ''}]}}
        self.imported = True
        self.assertEqual(server.find_unpaid_rewards(old), [])

    def test_an_open_choice_pack_counts_once(self):
        old = self.old_save()
        old['pack_shop']['owned_packs']['610900'] = CHOICE
        old['pack_shop']['choice_drafts'] = {'610900': {'rounds': [], 'receipts': [], 'open_reply': ''}}
        self.assertNotIn({'program': PARALLEL, 'threshold': 20}, server.find_unpaid_rewards(old))

    def test_tiers_that_once_paid_something_else_are_left_alone(self):
        program = self.content.programs.pop(PARALLEL)
        number, threshold = min(server.OWED_UNCLEAR)
        self.content.programs[number] = dict(program, id=number, tiers=[tier(threshold, **card_reward(A))])
        old = self.old_save()
        self.assertEqual([place['program'] for place in server.find_unpaid_rewards(old)], [SIMPLE])

    def test_an_older_pack_waits_for_the_program_to_replace_it(self):
        old = self.old_save()
        old['profile']['authored_programs'][str(SIMPLE)].pop('claimed_pack_rewards')
        self.assertNotIn({'program': SIMPLE, 'threshold': 20}, server.find_unpaid_rewards(old))

    def test_a_replacement_takes_the_owed_pack_off_the_list(self):
        state = {}
        self.earn(state)
        self.imported = True
        self.content.programs[SIMPLE]['tiers'][1]['reward'].update(product_id=CHOICE)
        saved = state['profile']['authored_programs'][str(SIMPLE)]
        server.grant_authored_tiers(state, self.content.programs[SIMPLE], saved, 100, upgrades_only=True)
        self.assertNotIn({'program': SIMPLE, 'threshold': 20}, state['profile']['owed_rewards'])
        self.assertEqual(self.holdings(state)[2].count(CHOICE), 1)

    def test_a_new_round_keeps_what_is_owed(self):
        state = {}
        self.earn(state)
        state['profile']['authored_programs'] = {}      # the next round clears the program's own progress
        self.earn(state)
        self.imported = True
        _, paid = self.start(state)
        self.assertEqual(paid['pack_shop']['gained_cards'], {A['uuid']: 2}, 'each round earned one')

    def test_a_collection_reward_follows_too(self):
        for noted in (True, False):
            with self.subTest(noted=noted):
                self.imported = False
                state = {'profile': {'stubs': 0}, 'collections': {'901': {'locked': [B['uuid']], 'paid': ['all']}}}
                if noted:
                    server.note_owed_reward(state, card_reward(C), True, {'collection': '901', 'tier': 'all'})
                    state['profile']['owed_rewards_checked'] = 1
                self.imported = True
                _, paid = self.start(state)
                self.assertEqual(paid['pack_shop']['gained_cards'], {C['uuid']: 1})
                self.assertEqual(self.start()[0], [])

    def test_collecting_without_the_import_notes_the_reward(self):
        state = {'profile': {'stubs': 0}, 'squad': {'lineup': []}}
        definition = self.content.collections['collections']['901']
        with patch.object(server, 'collection_inventory', return_value={('Player', B['uuid']): B}), \
                patch.object(server, 'collection_detail', return_value='<response/>'):
            server.collection_advance(definition, [('Player', B)], state, str(B['item_id']))
        self.assertEqual(state['profile']['stubs'], 300)
        self.assertEqual(state['profile']['owed_rewards'], [{'collection': '901', 'tier': 'all'}])

    def affinity(self):
        track = SimpleNamespace(id=799100, division=0, season=1, choices={'boss': CHOICE, 'captain': OTHER_CHOICE},
                                tiers=[{'ta': 10, 'reward': 'boss'}, {'ta': 20, 'reward': 'captain'},
                                       {'ta': 30, 'reward': 'division'}])
        self.content.team_affinity = {track.id: track}
        offers = patch.object(server, 'affinity_available_choices',
                              side_effect=lambda track, roles: {role: int(self.imported) for role in roles})
        offers.start()
        self.addCleanup(offers.stop)
        return track

    def test_team_affinity_pays_the_missing_packs_once(self):
        track, division = self.affinity(), 510010
        state = {'profile': {'stubs': 0}}
        server.affinity_pay_tiers(state, track, track.tiers)
        self.assertEqual(self.holdings(state)[2], [division] * 3)
        self.assertEqual(len(self.start(state)[1]['profile']['owed_rewards']), 2)
        self.imported = True
        _, paid = self.start()
        self.assertEqual(self.holdings(paid)[2], sorted([division] * 3 + [CHOICE, OTHER_CHOICE]))
        self.assertEqual(self.start()[0], [])

    def test_team_affinity_with_the_import_notes_nothing(self):
        track = self.affinity()
        self.imported = True
        state = {'profile': {'stubs': 0}}
        server.affinity_pay_tiers(state, track, track.tiers)
        self.assertEqual(self.holdings(state)[2], sorted([CHOICE, OTHER_CHOICE, 510010]))
        self.assertNotIn('owed_rewards', state['profile'])

    def test_team_affinity_from_before_the_list_is_left_alone(self):
        track = self.affinity()
        self.imported = True
        state = {'profile': {'stubs': 0}, 'team_affinity': {'tracks': {str(track.id): {'points': 30, 'paid': 3}}},
                 'pack_shop': {'owned_packs': {'610001': 510010, '610002': 510010, '610003': 510010}}}
        _, after = self.start(state)
        self.assertEqual(after['pack_shop'], state['pack_shop'])

    def test_equipment_is_not_noted(self):
        state = {}
        server.note_owed_reward(state, {'kind': 'Equipment'}, True, {'program': 1, 'threshold': 1})
        self.assertEqual(state, {})

    def test_a_failed_save_pays_neither_nothing_nor_twice(self):
        state = {}
        self.earn(state)
        server.save_state(state)
        self.imported = True
        kept = self.path.read_bytes()
        with patch.object(server.progress_file.os, 'replace', side_effect=PermissionError('held')):
            server.pay_owed_rewards_at_start(lambda line: None)
            self.assertEqual(self.path.read_bytes(), kept)
            once = self.holdings(server.load_state(migrate_team=False))
            server.pay_owed_rewards_at_start(lambda line: None)
            self.assertEqual(self.holdings(server.load_state(migrate_team=False)), once)
        server.progress_file.flush_all()
        self.assertEqual(self.holdings(json.loads(self.path.read_bytes())), once)

    def test_an_unknown_place_waits(self):
        state = {'profile': {'owed_rewards_checked': 1, 'owed_rewards': [
            {'program': 1, 'threshold': 1}, {'collection': '1', 'tier': 'all'}]}}
        self.imported = True
        before = copy.deepcopy(state)
        self.assertEqual(server.settle_owed_rewards(state), (0, 2, False))
        self.assertEqual(state, before)


if __name__ == '__main__':
    unittest.main()
