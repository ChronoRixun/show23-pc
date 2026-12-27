"""What a March to October Reward Gate has earned is written down before the reply, because the game drops it after any."""

import asyncio
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import olserver as server


class GateClaimTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.path = Path(folder.name) / 'state.json'
        for item in (patch.object(server, 'STATE_FILE', str(self.path)), patch.object(server, 'WORK', folder.name)):
            item.start()
            self.addCleanup(item.stop)

    def claims(self):
        return json.loads(self.path.read_text(encoding='utf-8')).get('client_mission_claims', []) if self.path.exists() else []

    def test_written_with_the_name_of_the_request(self):
        self.assertEqual(server.note_client_missions('mlb_game.view_post_game2', '{"client_mission_ids":"4101,4102"}'), '4101,4102')
        server.note_client_missions('inventory.check_for_rewards', '{"client_mission_ids":4103}')
        self.assertEqual([(c['request'], c['client_mission_ids']) for c in self.claims()],
                         [('mlb_game.view_post_game2', '4101,4102'), ('inventory.check_for_rewards', '4103')])

    def test_nothing_earned_changes_nothing(self):
        for params in ('{"client_mission_ids":"","popper_item_ids":""}', '{"client_mission_ids":null}', '{}', '', None, 'client_mission_ids',
                       '["client_mission_ids"]'):
            self.assertEqual(server.note_client_missions('mlb_game.view_post_game', params), '')
        self.assertFalse(self.path.exists())

    def test_the_list_does_not_grow_for_ever(self):
        for n in range(505):
            server.note_client_missions('x', json.dumps({'client_mission_ids': str(n)}))
        self.assertEqual((len(self.claims()), self.claims()[-1]['client_mission_ids']), (500, '504'))

    def test_over_the_wire_before_the_reply(self):
        """The request goes through the server's own connection; when the reply is there, the claim is on disk."""
        async def play():
            async def control(reader, writer):
                await server.handle(reader, writer, lambda _line: None, {'ping': 0, 'reply': 'empty'})
            host = await asyncio.start_server(control, '127.0.0.1', 0)
            async with host:
                reader, writer = await asyncio.open_connection('127.0.0.1', host.sockets[0].getsockname()[1])
                try:
                    event = bytes.fromhex('5a5f2e6b00000000' '00000000' '01000000' '0000' '01') + b'made up'
                    writer.write(server.chunk(server.frame('olUniversalProfileMarchToOctoberEvent', event)))
                    for number, name in enumerate(('mlb_game.view_post_game2', 'mlb_game.view_post_game', 'inventory.check_for_rewards'), 1):
                        body = server.Writer().u32(number).string(name).string(json.dumps({'client_mission_ids': f'41{number}'})).u32(0)
                        writer.write(server.chunk(server.frame('olServiceRequest', body)))
                        await writer.drain()
                        await asyncio.wait_for(server.read_chunk(reader), 5)
                        self.assertEqual(self.claims()[-1]['client_mission_ids'], f'41{number}', name)
                        self.assertEqual(len(self.claims()), number)
                        self.assertEqual(self.claims()[-1]['campaign_event'], event.hex())   # and it was not answered: the next chunk was the reply
                finally:
                    writer.close()
        asyncio.run(play())


if __name__ == '__main__':
    unittest.main()
