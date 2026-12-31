"""Synthetic disc, catalogue and progress. No game files required."""
from collections import Counter
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
import xml.etree.ElementTree as ET

import olserver as server


class Rewards(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        root = Path(folder.name)
        self.path = root / 'state.json'
        self.catalogue = root / 'catalogue'
        front = root / 'FRONTEND'
        rtts = front / 'RTTS'
        rtts.mkdir(parents=True)
        (front / 'EQUIPMENT').mkdir()
        (root / 'CROSS/LIVE').mkdir(parents=True)
        (root / 'CROSS/LIVE/PACK_EQUIPMENT.WEBP').touch()
        (root / 'PS4/UI/FRONTEND').mkdir(parents=True)
        (root / 'PS4/UI/FRONTEND/FRONTEND.TEX').touch()
        (rtts / 'INVENTORYDATA.XML').write_text(
            '<response><info version="stock"/><brands><brand id="1" name="Maker"/></brands>'
            '<attribute_types><attribute_type id="3" name="Power" short_name="PWR"/></attribute_types>'
            '<slot_types><slot_type id="0" name="Bat"/></slot_types>'
            '<items><item id="1" type_id="11"/></items></response>')
        (rtts / 'INVQUANTITYDATA.XML').write_text('<response><items><item id="1" quantity="1"/></items></response>')
        models = [dict(id=n, type=0, enb=1, brand=1, name=f'Model {n}', style=n)
                  for n in (1, 2, 3, 46, 189, 313, 314, 315, 316, 245)]
        (front / 'EQUIPMENT/MLBEQUIPMENT.JSON').write_text(json.dumps(
            dict(makers=[dict(id=1, name='Maker')], eqlist=models)))
        patches = patch.multiple(server, STATE_FILE=str(self.path), WORK=str(root),
                                 LAYOUT=server.LAYOUT._replace(base=str(root), update=None, install=str(root)),
                                 EQUIP_STOCK=str(front), UPDATE_DIR=None, _inventory=None,
                                 CATALOGUE_DIR=str(self.catalogue), CARD_SOURCE='disc',
                                 affinity_available_choices=lambda *_: {}, all_cards=lambda: [],
                                 equipment_face_index=lambda *_: ({'ART': (0, None, None)},),
                                 equipment_face_choices=lambda *_: [('ART', 'own_disc')])
        patches.start()
        self.addCleanup(patches.stop)
        self.addCleanup(server.progress_file.forget)
        self.addCleanup(server.CAMPAIGN_EVENT.set, server.CAMPAIGN_EVENT.get())
        server.CAMPAIGN_EVENT.set('')

    def test_dd_shelf_and_pools_exclude_ballplayer_gear(self):
        cards = [dict(series='Live', rarity=tier, roster_player_id=n, team_id=0,
                      display_position='1B', uuid=str(n))
                 for n, tier in enumerate(server.PACK_WEIGHTS, 1)]
        products = {i: server.SHOP_PACKS[i] for i in (510001, 510042, 510045)}
        with patch.multiple(server, all_cards=lambda: cards, imported_pack_cards=lambda: {},
                            SHOP_PACKS=products, SHOP_BUNDLES={}, choice_pack_products=lambda: {},
                            shop_picture_available=lambda _: True):
            for opened in (False, True):
                if opened:
                    self.claim('10540')
                    state = server.load_state()
                    server.shop_open(state, state['pack_shop'], {'item_id': 610001})
                    self.restart()
                inv = server.inventory_data()
                inv['stems'].update(('PERK_ICON_ART', 'COLLECT_STARTER_EQUIPMENT'))
                inv['catalogue']['Perk'] = [dict(uuid='perk', name='Art', item_id=5, quantity=1)]
                shelf = ET.fromstring(server.shop_shelf())
                self.assertEqual([p.get('id') for p in shelf.findall('products/product')], ['510001'])
                pools, _ = server.shop_reward_pools(products[510001])
                self.assertEqual([(k, r['uuid']) for k, r in pools[2]], [('Perk', 'perk')])
                self.assertIsNone(server.shop_reward_pools(products[510042]))
                picker = server.equip_picker({'filter_type': 'Equipment', 'filter_special': 'Bat'})
                self.assertEqual(ET.fromstring(picker).findall('items/item'), [])
                self.assertFalse(server._dd_equipment_ok([260001] + [-1] * 14))

    def test_base_gear_survives_import(self):
        def definitions():
            root = ET.fromstring(server.equip_templates('{"mode":"templates"}'))
            self.assertIsNotNone(root.find('./items/item[@id="1"]'))
            return {i.get('id'): i.attrib for i in root.findall('./items/item[@type_id="2"]')}
        before = definitions()
        self.assertEqual(Counter(i['rarity_id'] for i in before.values()), {'1': 4, '2': 3, '3': 2, '4': 1})
        self.assertTrue(all(i['texture_name'] == 'ART' and i['attribute_0_id'] == '3' for i in before.values()))
        self.assertEqual(server.equip_owned_rows('Equipment', {}), [])
        day = self.catalogue / 'day'
        day.mkdir(parents=True)
        (day / 'items-equipment.json').write_text(json.dumps([dict(
            uuid='import', slot='Bat', name='Model 1', brand='Maker', rarity='Diamond',
            attribute_names=['Power'], attribute_values=['+5'])]))
        server._inventory = None
        after = definitions()
        self.assertEqual(after.pop('210000')['attribute_0_value'], '5')
        self.assertEqual(before, after)
        self.assertEqual(server.ballplayer_owned({}), [])
        self.assertEqual([r['uuid'] for r in server.equip_owned_rows('Equipment', {})], ['import'])
        self.assertEqual([r['uuid'] for r in server.inventory_data()['catalogue']['Equipment']], ['import'])
        self.assertNotEqual(server.SHOP_PACKS[510042].name, server.SHOP_PACKS[510045].name)
        self.claim('10540')
        state = server.load_state()
        with patch.object(server, 'PACK_RANDOM') as rng:
            rng.choices.return_value = ['Diamond']
            rng.choice.side_effect = lambda pool: next(r for r in pool if r['uuid'] == 'import')
            server.shop_open(state, state['pack_shop'], {'item_id': 610001})
        self.assertEqual(server.equip_owned_rows('Equipment', state)[0]['quantity'], 1)
        self.assertEqual(server.ballplayer_owned(state)[0]['uuid'], 'import')

    def restart(self):
        server.progress_file.forget()
        server._inventory = None
        return server.load_state()

    def test_reward_pack_replay_and_exhaustion(self):
        state = {'pack_shop': {}}
        seen = set()
        for n in range(11):
            item = server.grant_owned_pack(state['pack_shop'], 510045)
            server.save_state(state)
            state = self.restart()
            query = {'item_id': item}
            listing = ET.fromstring(server.shop_owned_packs(state['pack_shop'])).find('items/item')
            self.assertIn('55%', listing.get('description'))
            self.assertEqual(int(listing.get('type_id')), 4)
            reply = server.shop_open(state, state['pack_shop'], query)
            state = self.restart()
            self.assertEqual(server.shop_open(state, state['pack_shop'], query), reply)
            if n < 10:
                piece = ET.fromstring(reply).find('items/item')
                self.assertEqual(piece.get('type_id'), '2')
                self.assertEqual(piece.get('texture_name'), 'ART')
                self.assertNotIn(piece.get('id'), seen)
                seen.add(piece.get('id'))
                quantities = ET.fromstring(server.equip_quantities('{}'))
                self.assertEqual(quantities.find(f"./items/item[@id='{piece.get('id')}']").get('quantity'), '1')
            else:
                stubs = int(ET.fromstring(reply).find('items').get('earned_stubs'))
                self.assertIn(stubs, (250, 500, 1500, 5000))
                self.assertEqual(state['profile']['stubs'], stubs)
        self.assertEqual(len(server.ballplayer_owned(state)), 10)
        self.assertEqual(server.equip_owned(state), [])
        with self.assertRaises(server.ShopRefusal):
            server.shop_buy(state, state['pack_shop'], {'product_id': 510045, 'quantity': 1})

    def test_open_requires_a_working_pool_and_save(self):
        state = {'pack_shop': {}}
        shop = state['pack_shop']
        item = server.grant_owned_pack(shop, 510045)
        server.save_state(state)
        for failure in (patch.object(server, 'challenge_pool', return_value=None),
                        patch.object(server, 'save_state', return_value=False)):
            with failure, self.assertRaises(server.ShopRefusal):
                server.shop_open(state, shop, {'item_id': item})
            state = self.restart()
            shop = state['pack_shop']
            self.assertEqual(shop, {'next_pack_id': item + 1, 'owned_packs': {str(item): 510045}})

    def claim(self, ids, route='mlb_game.view_post_game'):
        return server.note_client_missions(route, json.dumps({'client_mission_ids': ids}))

    def packs(self):
        packs = server.load_state().get('pack_shop', {}).get('owned_packs', {})
        return [product for product in packs.values() if product == 510045]

    def game(self, payload):
        record = dict(game_type='RTTS', outcome='FINISHED', uuid='same', sub_mode=0)
        with patch.object(server, 'decode_summary_record', return_value=record), \
             patch.object(server, 'remember_summary_upload'), patch.object(server, 'credit_game'):
            server.game_create('{}', payload)

    def test_new_game_retry_and_mixed_gate(self):
        self.game(b'first')
        self.claim('10540,11563,10540')
        self.assertEqual(self.packs(), [510045] * 2)
        self.assertEqual(list(server.gate_rows(server.load_state()))[1]['status'], 'paid')
        self.restart()
        self.game(b'first')
        self.claim('10540,11563,10540', 'inventory.check_for_rewards')
        self.assertEqual(len(self.packs()), 2)
        self.game(b'next')
        self.restart()
        self.claim('10540,11563,10540')
        self.assertEqual(len(self.packs()), 4)

    def test_empty_pool_preserves_debt(self):
        with patch.object(server, 'challenge_pool', return_value=None):
            self.claim('10540')
            self.assertEqual(self.packs(), [])
            self.assertEqual(self.restart()['challenge_owed'], 1)
        self.claim('', 'inventory.check_for_rewards')
        self.assertEqual(self.packs(), [510045])
        self.assertNotIn('challenge_owed', self.restart())
        self.claim('')
        self.assertEqual(self.packs(), [510045])

    def test_full_list_retry_and_empty_ack(self):
        ids = ','.join(['10540'] * 100)
        with patch.object(server, 'ONLINE_OFF', True):
            self.claim(ids, 'inventory.check_for_rewards')
            self.restart()
            self.claim(ids)
            self.assertEqual(len(self.packs()), 100)
            self.claim('')
            self.claim('10540')
            self.assertEqual(len(self.packs()), 101)

    def test_failed_write_does_not_acknowledge(self):
        with patch.object(server, 'save_state', return_value=False), self.assertRaises(OSError):
            self.claim('10540')
        self.claim('10540')
        self.assertEqual(self.packs(), [510045])

    def test_list_extends_while_unanswered(self):
        self.claim('10540')
        self.claim('10540,10540', 'inventory.check_for_rewards')
        self.assertEqual(self.packs(), [510045, 510045])

    def test_display_is_scoped_to_one_paid_request(self):
        for route in ('inventory.check_for_rewards', 'mlb_game.view_post_game'):
            self.claim('')
            for expected in (True, False):
                token = server.CHALLENGE_DISPLAY.set([])
                try:
                    params = '{"client_mission_ids":"10540,10540"}'
                    server.note_client_missions(route, params, display=server.CHALLENGE_DISPLAY.get())
                    if route == 'inventory.check_for_rewards':
                        xml, _ = server.shop_reply(route, params)
                        item = ET.fromstring(xml).find('.//items/item')
                    else:
                        xml = server.view_post_game(params)
                        item = ET.fromstring(xml).find('.//rewards/reward')
                    self.assertEqual(item is not None, expected)
                    if expected:
                        self.assertEqual(item.get('name'), 'RTTS Equipment Pack')
                        self.assertEqual(item.get('quantity'), '2')
                finally:
                    server.CHALLENGE_DISPLAY.reset(token)
        self.assertEqual(len(self.packs()), 4)

    def test_waiting_lists(self):
        state = {'client_mission_claims': [
            {'client_mission_ids': '10540,10540', 'request': 'mlb_game.view_post_game'},
            {'client_mission_ids': '10540', 'ids': [{'id': 10540, 'status': 'unknown'}]},
            {'client_mission_ids': '10540', 'ids': [{'id': 10540, 'status': 'unknown'}]},
            {'client_mission_ids': '10540', 'ids': [{'id': '10540', 'status': 'earlier team'}]}]}
        server.save_state(state)
        self.claim('')
        self.assertEqual(len(self.packs()), 4)
        state = self.restart()
        self.assertEqual([r['status'] for r in server.gate_rows(state)], ['pack paid'] * 4 + ['earlier team'])
        state['client_mission_claims'].append({'client_mission_ids': '10540'})
        server.save_state(state)
        self.restart()
        self.claim('')
        self.restart()
        self.claim('')
        self.assertEqual(len(self.packs()), 5)

    def test_reset_and_repeated_first_answer(self):
        self.path.with_name('state.before-reset-123.json').write_text('{}')
        self.claim('10540', 'inventory.check_for_rewards')
        self.restart()
        self.claim('10540')
        self.assertEqual(self.packs(), [])
        self.game(b'next')
        self.claim('10540')
        self.assertEqual(self.packs(), [510045])

    def test_waiting_lists_before_trimming(self):
        state = {'client_mission_claims': [{'client_mission_ids': '10540'}] +
                 [{'client_mission_ids': '1', 'ids': []} for _ in range(499)]}
        server.save_state(state)
        with patch.object(server, 'challenge_pool', return_value=None):
            self.claim('77')
        self.restart()
        messages = []
        server.pay_waiting_challenges(messages.append)
        server.pay_waiting_challenges(messages.append)
        self.assertEqual(len(messages), 1)
        self.assertIn('1 Equipment Pack', messages[0])
        self.assertEqual(self.packs(), [510045])

    def test_star_rows_have_no_program_or_currency_side_effects(self):
        server.save_state({'client_mission_claims': [{'client_mission_ids': '14752'}]})
        server.pay_waiting_challenges(lambda _: None)
        self.claim('14752,14752,10540')
        self.restart()
        self.claim('14752,14752,10540', 'inventory.check_for_rewards')
        state = self.restart()
        self.assertEqual(state['challenge_stars_owed'], 9)
        self.assertEqual([row['status'] for row in server.gate_rows(state)],
                         ['stars owed'] * 3 + ['pack paid'] + ['repeat'] * 3)
        self.assertEqual(self.packs(), [510045])
        self.assertNotIn('profile', state)
        state['client_mission_claims'] = []
        server.save_state(state)
        self.game(b'one more')
        self.claim('14752')
        self.assertEqual(self.restart()['challenge_stars_owed'], 12)
