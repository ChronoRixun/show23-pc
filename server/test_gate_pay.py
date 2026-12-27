"""The Reward Gates of March to October pay Team Affinity: each gate once per campaign, in the same save as the claim."""

import asyncio
import json
from pathlib import Path
import struct
import tempfile
import unittest
from unittest.mock import patch

import olserver as server

LOGIN, GATE = 'inventory.check_for_rewards', 'mlb_game.view_post_game2'
A, B = 'a96e9fc0-cfb5-4870-41b1-a382736aa056', 'b96e9fc0-cfb5-4870-41b1-a382736aa056'
MID, MID_LOW, END = 11563, 11143, 12073     # team 0: gate 1 for 22,500 and for 5,000, gate 2 for 22,500
FIVE = '10026,10027,10028,10029,10030'      # team 0, gate 3: 5,000 to 10,000
EAST = str(server.AFFINITY_PROGRAM_BASE)    # Season 5, AL East


def message(*campaigns, clock=[0]):
    """The game's list, laid out like the ones in our logs. Its first field is the time, so no two are alike."""
    clock[0] += 1
    body = server.Writer().u64(1798201178 + clock[0]).u32(0).u32(len(campaigns))
    for guid, gate in campaigns:
        body.b += struct.pack('<HB', 0, gate)
        body.string(guid)
        body.b += struct.pack('<HQ', 1, 1798201178)
    return bytes(body.u32(0).b)


class GatePayTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.path = Path(folder.name) / 'state.json'
        self.side = self.path.with_name('mission-claims.jsonl')
        for item in (patch.object(server, 'STATE_FILE', str(self.path)), patch.object(server, 'WORK', folder.name),
                     patch.object(server, 'affinity_available_choices', lambda track, roles: {})):
            item.start()
            self.addCleanup(item.stop)
        self.said = []
        self.new_server()

    def new_server(self):
        server.progress_file.forget()
        self.addCleanup(server.progress_file.forget)
        server.CAMPAIGN_EVENT.set('')

    def shows(self, *campaigns):
        server.CAMPAIGN_EVENT.set(message(*campaigns).hex())
        server.note_campaigns(self.said.append)

    def claim(self, ids, request=GATE):
        return server.note_client_missions(request, json.dumps({'client_mission_ids': str(ids)}), self.said.append)

    def state(self):
        return json.loads(self.path.read_text(encoding='utf-8'))

    def points(self, track=EAST):
        return self.state().get('team_affinity', {}).get('tracks', {}).get(track, {}).get('points', 0)

    def statuses(self):
        return [row['status'] for row in server.gate_rows(self.state())]

    def write(self, *claims):
        self.path.write_text(json.dumps(dict(client_mission_claims=[
            {'time': 1, 'request': GATE, 'client_mission_ids': str(ids), **({'campaign_event': event.hex()} if event else {})}
            for ids, event in claims])), encoding='utf-8')

    def test_every_id_pays_its_amount_to_the_newest_season_of_its_division(self):
        table = server.gate_missions()
        self.assertEqual(len(table), 1590)
        self.assertEqual({gate: (min(rows), max(rows)) for gate in range(1, 6)
                          for rows in [[points for number, points, _ in table.values() if number == gate]]},
                         {1: (5000, 22500), 2: (5000, 22500), 3: (5000, 10000), 4: (7500, 17500), 5: (10000, 25000)})
        tracks = server.active_title_content().team_affinity
        with patch.object(server, 'seasonal_affinity_grant'):
            for number, (gate, points, team) in table.items():
                state, row = {}, {'id': number}
                server.pay_gate(state, row, self.said.append)
                (track, saved), = state['team_affinity']['tracks'].items()
                self.assertEqual((tracks[int(track)].season, tracks[int(track)].division, saved['points']),
                                 (5, team // 5, points))

    def test_the_gate_pays_points_and_rewards_in_one_save(self):
        saves, real = [], server.save_state
        with patch.object(server, 'save_state', lambda state: saves.append(json.loads(json.dumps(state))) or real(state)):
            self.shows((A, 1))
            saves.clear()
            self.claim(MID)
        self.assertEqual(len(saves), 1)
        self.assertEqual((self.points(), self.statuses()), (22500, ['paid']))
        track = server.active_title_content().team_affinity[int(EAST)]
        self.assertEqual(self.state()['team_affinity']['tracks'][EAST]['paid'],
                         sum(tier['ta'] <= 22500 for tier in track.tiers))
        self.assertTrue(self.state()['pack_shop'])
        self.assertIn('Reward Gate 1 pays 22500 Team Affinity, AL East Season 5', self.said[-1])

    def test_stopped_before_or_after_the_save(self):
        self.shows((A, 1))
        with patch.object(server, 'save_state', side_effect=KeyboardInterrupt):
            self.assertRaises(KeyboardInterrupt, self.claim, MID)
        self.assertEqual((self.points(), self.statuses()), (0, []))
        for _ in range(3):      # no reply, so the game sends it again: first after a new start, then twice after the save
            self.new_server()
            self.claim(MID, LOGIN)
            self.assertEqual(self.points(), 22500)

    def test_a_save_that_fails_is_kept_and_written_later(self):
        self.shows((A, 1))
        put = server.progress_file._put
        with patch.object(server.progress_file, '_put', lambda *args, **more: OSError(28, 'disk full')):
            self.claim(MID)
            self.assertEqual(server.load_state()['team_affinity']['tracks'][EAST]['points'], 22500)
        self.assertIs(server.progress_file._put, put)
        self.assertTrue(server.progress_file.flush_all(1))
        self.assertEqual((self.points(), self.statuses()), (22500, ['paid']))

    def test_progress_that_cannot_be_read(self):
        self.path.write_text('{}')
        unreadable = server.StateUnreadable('locked', str(self.path))
        with patch.object(server, 'load_state', side_effect=unreadable):
            self.assertRaises(server.StateUnreadable, self.claim, MID)
        line = self.side.read_text(encoding='utf-8')
        self.assertEqual(json.loads(line)['client_mission_ids'], str(MID))
        self.claim('', LOGIN)
        self.assertEqual((self.points(), self.side.exists()), (22500, False))
        self.side.write_text(line + '{"time": 1, "client_mission_ids": "120')     # not removed after the save, and a cut line
        self.claim('', LOGIN)
        self.assertEqual((self.points(), self.statuses()), (22500, ['paid']))

    def test_the_side_file_stays_until_the_claim_is_on_disk(self):
        self.path.write_text('{}')
        with patch.object(server, 'load_state', side_effect=server.StateUnreadable('locked', str(self.path))):
            self.assertRaises(server.StateUnreadable, self.claim, MID)
        with patch.object(server, 'save_state', return_value=False):
            self.claim('', LOGIN)
        self.assertTrue(self.side.exists())

    def test_sent_again_pays_once(self):
        self.shows((A, 1))
        self.claim(MID)
        self.claim(MID, 'mlb_game.view_post_game')
        self.claim(MID, LOGIN)
        self.shows((A, 1))
        self.assertEqual((self.points(), self.statuses()), (22500, ['paid', 'repeat', 'repeat']))
        self.shows((A, 1), (B, 1))      # another campaign passes the gate with another amount: the old copies stay unpaid
        self.claim(MID_LOW)
        self.assertEqual(self.points(), 27500)

    def test_the_list_sent_again_with_the_next_gate(self):
        self.shows((A, 1))
        self.claim(MID)
        self.shows((A, 2))
        self.claim(f'{MID},{END}')
        self.assertEqual((self.points(), self.statuses()), (45000, ['paid', 'waiting', 'paid']))

    def test_two_campaigns_with_the_same_id(self):
        self.shows((A, 1), (B, 0))
        self.claim(MID)
        self.shows((A, 1), (B, 1))
        self.claim(f'{MID},{MID}')      # the first one again, because its reply got lost, and the second campaign's
        self.assertEqual(self.points(), 45000)
        self.shows((A, 1), (B, 1))
        self.assertEqual(self.points(), 45000)
        self.assertEqual([row.get('campaign') for row in server.gate_rows(self.state())], [A, B, None])

    def test_passed_while_the_server_was_not_there(self):
        self.claim(f'{MID},{MID}', LOGIN)       # one entry for each gate passed
        self.assertEqual(self.points(), 45000)
        self.claim(f'{MID},{MID}', LOGIN)
        self.shows((A, 1), (B, 1))
        self.assertEqual(self.points(), 45000)

    def test_the_second_copy_waits_for_the_next_message(self):
        self.shows((A, 1), (B, 0))
        self.claim(MID)
        self.new_server()
        self.claim(MID, LOGIN)
        self.assertEqual((self.points(), self.statuses()), (22500, ['paid', 'waiting']))
        self.shows((A, 1), (B, 1))
        self.assertEqual((self.points(), self.statuses()), (45000, ['paid', 'paid']))

    def test_a_payment_without_a_campaign_takes_its_gate_later(self):
        self.claim(MID, LOGIN)
        self.shows((A, 1))
        self.claim(MID)
        self.shows((A, 1))
        self.assertEqual((self.points(), self.statuses()), (22500, ['paid', 'repeat']))

    def test_a_gate_nobody_claimed_is_closed(self):
        self.shows((A, 1), (B, 2))      # B passed two gates with an older server
        self.claim(MID)
        self.shows((A, 1), (B, 2))
        self.claim(MID)
        self.shows((A, 1), (B, 2))
        self.assertEqual(self.points(), 22500)

    def test_five_ids_of_gate_3_pay_the_highest(self):
        self.shows((A, 3))
        self.claim(FIVE)
        self.assertEqual((self.points(), self.statuses()), (10000, ['held'] * 4 + ['paid']))

    def test_unknown_ids_are_kept(self):
        self.claim(f'10386,x7,{MID}')
        self.assertEqual((self.points(), self.statuses()), (22500, ['unknown', 'unknown', 'paid']))
        self.assertEqual([row['id'] for row in server.gate_rows(self.state())], [10386, 'x7', MID])

    def test_older_claims_with_their_own_message(self):
        self.write((MID, message((A, 1))), (MID, None), (MID, message((A, 1), (B, 1))))
        self.claim('', LOGIN)
        self.assertEqual((self.points(), self.statuses()), (45000, ['paid', 'repeat', 'paid']))
        self.claim('', LOGIN)
        self.assertEqual(self.points(), 45000)

    def test_older_claims_without_a_message(self):
        self.write((MID, None), (MID, None), (END, None))
        self.claim('', LOGIN)
        self.assertEqual((self.points(), self.statuses()), (45000, ['paid', 'waiting', 'paid']))
        self.shows((A, 2))
        self.assertEqual((self.points(), self.statuses()), (45000, ['paid', 'repeat', 'paid']))

    def test_start_over(self):
        self.shows((A, 1))
        self.claim(MID)
        self.side.write_text(json.dumps({'key': 'k', 'client_mission_ids': str(END)}) + '\n')
        server.progress_file.let_go()
        code, answer = server.start_over_command(str(self.path), wait=0)
        self.assertEqual((code, answer['ok'], self.side.exists()), (0, True, False))
        self.assertEqual(len(list(self.path.parent.glob('mission-claims.jsonl.before-reset-*'))), 1)
        self.new_server()
        self.claim(MID, LOGIN)          # what the game still held from the team before
        self.assertEqual((self.points(), self.statuses()), (0, ['earlier team']))
        self.shows((A, 1))
        self.assertEqual(self.points(), 0)
        self.shows((A, 2))              # the new team passes the next gate
        self.claim(END)
        self.assertEqual(self.points(), 22500)

    def test_a_first_empty_list_after_start_over(self):
        self.path.with_name('state.before-reset-20261226-120000.json').write_text('{}')
        self.claim('', LOGIN)
        self.shows((A, 1))
        self.claim(MID)
        self.assertEqual(self.points(), 22500)

    def test_a_message_that_cannot_be_read_changes_nothing(self):
        good = message((A, 1))
        for body in (b'', good[:-20], good[:20], b'\xff' * 64, message((A, 200))):
            server.CAMPAIGN_EVENT.set(body.hex())
            server.note_campaigns(self.said.append)
            self.assertFalse(any(c['open'] for c in server.load_state().get('gate_campaigns', {}).values()))
        self.claim(MID)
        self.assertEqual(self.points(), 22500)

    def test_a_payment_that_fails_is_written_down_and_paid_later(self):
        with patch.object(server, 'seasonal_affinity_grant', side_effect=OSError('no cards')):
            self.claim(MID)
        self.assertEqual((self.points(), len(self.state()['client_mission_claims'])), (0, 1))
        self.claim('', LOGIN)
        self.assertEqual((self.points(), self.statuses()), (22500, ['paid']))

    def test_an_older_version_keeps_everything(self):
        self.shows((A, 1))
        self.claim(MID)
        before = self.state()
        state = server.load_state()         # what beta-032-23 does with a claim
        state['client_mission_claims'].append({'time': 2, 'request': LOGIN, 'client_mission_ids': str(MID), 'campaign_event': ''})
        server.save_state(state)
        self.assertEqual({**self.state(), 'client_mission_claims': before['client_mission_claims']}, before)
        self.claim('', LOGIN)
        self.assertEqual((self.points(), self.statuses()), (22500, ['paid', 'waiting']))

    def test_over_the_wire(self):
        """The message and the claim as the game sends them; when the reply is there, the gate is paid on disk."""
        async def play():
            async def control(reader, writer):
                await server.handle(reader, writer, self.said.append, {'ping': 0, 'reply': 'empty'})
            host = await asyncio.start_server(control, '127.0.0.1', 0)
            async with host:
                reader, writer = await asyncio.open_connection('127.0.0.1', host.sockets[0].getsockname()[1])
                try:
                    for campaigns, ids, points in (([(A, 1)], MID, 22500), ([(A, 2)], END, 45000), ([], MID, 45000),
                                                   ([(A, 2), (B, 1)], '', 67500)):     # opened later: the waiting copy
                        if campaigns:
                            writer.write(server.chunk(server.frame('olUniversalProfileMarchToOctoberEvent', message(*campaigns))))
                        body = server.Writer().u32(1).string(GATE).string(json.dumps({'client_mission_ids': str(ids)})).u32(0)
                        writer.write(server.chunk(server.frame('olServiceRequest', body)))
                        await writer.drain()
                        _, reply = await asyncio.wait_for(server.read_chunk(reader), 5)
                        self.assertIn(GATE.encode(), reply)     # the message itself got no answer
                        self.assertEqual(self.points(), points)
                finally:
                    writer.close()
        asyncio.run(play())
        self.assertEqual([row['campaign'] for row in server.gate_rows(self.state())], [A, A, B])


if __name__ == '__main__':
    unittest.main()
