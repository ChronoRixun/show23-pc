"""Generate Best Squad: the nine with the highest ratings together, also in second positions."""
import json
from pathlib import Path
import random
import tempfile
import unittest
from unittest.mock import patch

import olserver as server

PLACES = {text: number for number, text in server.SLOT_TEXT.items()}


def card(number, position, ovr, others='', name=None):
    return dict(item_id=number, name=name or f'Player {number}', display_position=position, display_secondary_positions=others,
                is_hitter=position not in ('SP', 'RP', 'CP'), ovr=ovr, quantity=1, roster_player_id=number)


def natural(ovr=60):
    return [card(number, text, ovr) for number, text in list(server.SLOT_TEXT.items())[:8]] + [card(9, '1B', ovr - 1)]


class Fielders(unittest.TestCase):
    def places(self, pool):
        nine = server.best_fielders(sorted(pool, key=lambda c: -c['ovr']))
        self.assertEqual(sorted(position for _, position in nine), list(range(1, 10)))
        self.assertEqual(len({c['name'] for c, _ in nine}), 9)
        for player, position in nine:
            text = server.SLOT_TEXT[position]
            self.assertTrue(text in ('DH', player['display_position'], *player['display_secondary_positions'].split(',')))
        return {server.SLOT_TEXT[position]: player['item_id'] for player, position in nine}

    def test_the_left_field_seen_in_the_game(self):
        pool = natural() + [card(20, 'RF', 92, 'LF,CF'), card(21, 'RF', 82, '1B,3B,LF,CF'), card(22, '1B', 79)]
        pool[5]['ovr'] = 48
        places = self.places(pool)
        self.assertEqual({places['LF'], places['RF']}, {20, 21})
        self.assertNotIn(6, places.values())

    def test_a_second_position_costs_three_points_and_loses_ties(self):
        for ovr, player in ((63, 6), (64, 20)):
            pool = [c for c in natural() if c['item_id'] != 9] + [card(9, '1B', 90), card(10, '1B', 90), card(20, 'CF', ovr, 'LF')]
            pool[6]['ovr'] = 80                       # the centre fielder stays where he is
            with self.subTest(ovr=ovr):
                self.assertEqual(self.places(pool)['LF'], player)

    def test_a_flexible_player_moves_to_the_position_nobody_else_can_play(self):
        pool = [c for c in natural() if c['item_id'] != 5] + [card(20, '2B', 85, 'SS'), card(21, '2B', 84)]
        self.assertEqual(self.places(pool)['SS'], 20)

    def test_the_better_player_takes_the_field_not_the_bat_only(self):
        pool = natural(68) + [card(20, 'CF', 72)]
        self.assertEqual(self.places(pool)['CF'], 20)

    def test_one_card_per_person_and_an_empty_position(self):
        self.places(natural() + [card(20, 'LF', 95, name='Twin'), card(21, 'RF', 94, name='Twin')])
        self.assertIsNone(server.best_fielders([c for c in natural() if c['display_position'] != 'C']))

    def test_never_worse_than_any_exchange(self):
        rng = random.Random(23)
        texts = list(server.SLOT_TEXT.values())[:8]
        for _ in range(30):
            pool = natural(rng.randint(45, 60)) + [card(i, rng.choice(texts), rng.randint(45, 99), ','.join(rng.sample(texts, 2)))
                                                   for i in range(20, 60)]
            nine = server.best_fielders(sorted(pool, key=lambda c: -c['ovr']))
            worth = lambda c, text: c['ovr'] - 3 * (text not in ('DH', c['display_position']))
            can = lambda c, text: text in ('DH', c['display_position'], *c['display_secondary_positions'].split(','))
            used = {c['name'] for c, _ in nine}
            for player, position in nine:
                text = server.SLOT_TEXT[position]
                self.assertFalse([c for c in pool if c['name'] not in used and can(c, text) and worth(c, text) > worth(player, text)])
                for other, place in nine:
                    there = server.SLOT_TEXT[place]
                    if can(player, there) and can(other, text):
                        self.assertLessEqual(worth(player, there) + worth(other, text), worth(player, text) + worth(other, there))


class Button(unittest.TestCase):
    def generate(self, *extra):
        pool = natural() + [card(30 + i, 'C', 50) for i in range(4)] + [card(40 + i, 'SP', 70 + i) for i in range(6)]
        pool += [card(50 + i, 'RP', 60 + i) for i in range(8)] + [card(60, 'CP', 61), *extra]
        for c in pool:
            c.update(uuid=f"{c['item_id']:032x}", team_id=1, rarity='Gold', series='Live')
        with tempfile.TemporaryDirectory() as folder, patch.multiple(
                server, STATE_FILE=str(Path(folder, 'state.json')), cards=lambda state=None: pool, all_cards=lambda: pool,
                playable_cards=lambda state=None: pool, unlock_all_cards_enabled=lambda: False, live_module=lambda: None,
                player_art=lambda: {'override': {}}, player_fields=lambda c: {}, player_looks=lambda c: '',
                player_ratings=lambda c: '', looks_fields=lambda: []):
            try:
                server.save_state(dict(arena_team=dict(server._cpu_team(server.DD_TEAM_ID, 'ABC', 'City', 'Club')), bullpen_slots=1))
                _, answer = server.reply_body('arena_squad.generate_lineup', 'empty', json.dumps(dict(squad_type=0)))
                self.assertEqual(answer, 'squad saved')
                squad = server.load_state()['squad']
            finally:
                server.progress_file.forget()
        self.assertEqual([len(squad[group]) for group in ('lineup', 'bench', 'starters', 'relief')], [9, 4, 5, 8])
        names = {c['item_id']: c['name'] for c in pool}
        self.assertEqual(len({names[item] for item in server.squad_ids(squad)}), 26)
        return squad

    def test_generate_fills_the_whole_squad_without_a_double(self):
        squad = self.generate(card(20, 'RF', 82, 'LF'), card(21, 'RF', 92, 'LF'), card(22, '1B', 85), card(23, '1B', 84))
        corners = {item for item, position in squad['lineup'] if position in (PLACES['LF'], PLACES['RF'])}
        self.assertEqual(corners, {20, 21})
        self.assertEqual(squad['starters'], [45, 44, 43, 42, 41])
        self.assertEqual(squad['relief'][7], 60)

    def test_nobody_bats_and_pitches_in_one_squad(self):
        # Found by Show 24: a second position frees DH for a batter whose namesake was already in the bullpen.
        squad = self.generate(card(20, 'CF', 92), card(21, 'CF', 89, 'LF'), card(22, 'C', 90),
                              card(23, 'C', 85, name='Same Name'), card(24, 'RP', 80, name='Same Name'))
        self.assertIn(23, [item for item, _ in squad['lineup']])
        self.assertNotIn(24, squad['relief'])


if __name__ == '__main__':
    unittest.main()
