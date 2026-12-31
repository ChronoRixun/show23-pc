"""Challenge of the Week: the week's matchup, the uploads in the order a real round sends them, and what is kept."""
import datetime
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
import xml.etree.ElementTree as ET
import zipfile

import olserver as server
import weekly_challenge as weekly

DAY = datetime.date(2026, 12, 30)
CONTENT = Path(__file__).parent / 'content' / 'CUSA35521' / 'weekly' / 'challenges.json'


def card(number, hitter, team=10, hand='R'):
    values = dict(contact_left=61, contact_right=72, power_left=63, power_right=74) if hitter else dict(k_per_bf=88, bb_per_bf=77)
    return dict(roster_player_id=number, is_hitter=hitter, team_id=team, name=f"Test {number}", series="Live", ovr=90, throw_hand=hand, **values)


def entry(batter=101, pitcher=202, **changes):
    bonus = dict(name='Home run', text='Hit a home run', within='Session', points=1000, multiplier=3, hits={'Home Run': 1})
    return dict(dict(batter=batter, pitcher=pitcher, stadium=10, time=1905, clouds=0, text='A test week.', bonuses=[bonus] * 4), **changes)


PLAYERS = {101: card(101, True), 202: card(202, False, team=7, hand='L'), 303: card(303, True)}


def upload(strikes=0, pitches=0, points=0, done=False, number=202653, batter=101, **more):
    return dict(dict.fromkeys(weekly.NUMBERS, 0), id=number, roster_id=batter, strikes=strikes, pitches=pitches, points=points, is_complete=done, **more)



class WeeklyTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.path = self.root / 'state.json'
        content = self.root / 'weeks.json'
        content.write_text(json.dumps({'challenges': [entry(), entry(303)]}))
        (self.root / 'disc-cards.json').write_text(json.dumps(list(PLAYERS.values())))
        (self.root / 'disc-art.json').write_text(json.dumps(dict.fromkeys(PLAYERS, {})))
        for setting in (patch.object(server, 'STATE_FILE', str(self.path)),
                        patch.object(server, 'WEEKLY_CONTENT', content, create=True),
                        patch.object(server, 'weekly_today', return_value=DAY, create=True),
                        patch.object(server, 'prepare_disc_roster'),
                        patch.object(server, 'derived_roster_path', side_effect=lambda name: self.root / name),
                        patch.object(server, 'LAYOUT', server.LAYOUT._replace(base=str(self.root), update=None)),
                        patch.object(server, 'UPDATE_DIR', None),
                        patch.object(server, 'USER_NAME', 'Me & You')):
            setting.start()
            self.addCleanup(setting.stop)
        self.addCleanup(server.progress_file.forget)
        server.save_state({'profile': {'stubs': 5}})

    def request(self, name='challenge.current', params=None):
        body, _ = server.reply_body(name, 'empty', json.dumps(params or {}))
        return ET.fromstring(body).find('response')

    def post(self, *uploads):
        for data in uploads:
            self.request('challenge.post_stats', data)

    def current(self):
        return self.request().find('challenge')

    def test_definition(self):
        challenge = self.current()
        self.assertEqual(challenge.get('id'), '202653')
        self.assertEqual(challenge.get('stadium_id'), '10')
        self.assertEqual(challenge.find('pitcher').get('is_home'), 'false')
        self.assertEqual(challenge.find('batter').get('is_home'), 'true')
        self.assertEqual(challenge.find('batter/stat/PlayerStat[@name="CON"]').get('value'), '61')
        self.assertEqual(len(challenge.findall('parlays/parlay')), 4)
        self.assertEqual(challenge.find('parlays/parlay/hit_criterias/hit_criteria').get('result'), 'Home Run')
        self.assertEqual(challenge.find('leaderboard_lists/individual_list/item').get('offset'), '0')
        self.assertIsNone(challenge.get('matchup_info_texture'))

    def test_week_boundary_and_missing_picture(self):
        self.assertEqual(self.current().find('batter').get('mlb_player_id'), '101')
        with patch.object(server, 'weekly_today', return_value=DAY + datetime.timedelta(days=5)):
            self.assertEqual(self.current().find('batter').get('mlb_player_id'), '303')
        self.post(upload(), upload(3, 8, 300))
        (self.root / 'disc-art.json').write_text(json.dumps({'303': {}, '202': {}}))
        self.assertIsNone(self.current())
        self.post(upload(batter=303), upload(9, 20, 1200, True, batter=303))
        (self.root / 'disc-art.json').write_text(json.dumps(dict.fromkeys(PLAYERS, {})))
        self.assertEqual(self.current().find('in_progress').get('points'), '300')

    def test_resume_and_restart(self):
        self.post(upload(), upload(3, 8, 300))
        server.progress_file.forget()
        progress = self.current().find('in_progress')
        self.assertEqual((progress.get('points'), progress.get('strikes')), ('300', '3'))
        self.post(upload(4, 8, 300), upload(9, 17, 400, True))
        server.progress_file.forget()
        self.assertIsNone(self.current().find('in_progress'))
        row = self.current().find('leaderboard_top_ten/challenger')
        self.assertEqual((row.get('points'), row.get('attempts')), ('400', '1'))
        self.assertEqual(server.load_state(migrate_team=False)['profile']['stubs'], 5)

    def test_best_and_ties(self):
        for points, longest, hits in [(3000, 350, 4), (2000, 500, 9), (3000, 351, 2), (3000, 351, 3)]:
            self.post(upload(), upload(9, 20, points, True, longest_hit=longest, hits=hits))
        row = self.current().find('leaderboard_top_ten/challenger')
        self.assertEqual([row.get(key) for key in ('points', 'longest_hit', 'hits', 'attempts')],
                         ['3000', '351', '3', '4'])

    def test_end_repeated_with_final_points(self):
        self.post(upload(), upload(9, 20, 3000, True), upload(9, 20, 3000, True), upload(9, 20, 3450, True))
        row = self.current().find('leaderboard_top_ten/challenger')
        self.assertEqual((row.get('points'), row.get('attempts')), ('3450', '1'))

    def test_invalid_posts_preserve_file(self):
        self.post(upload(), upload(9, 20, 3000, True), upload(), upload(2, 5, 400))
        before = self.path.read_bytes()
        end = upload(9, 20, 5000, True)
        for data in (None, [], {}, dict(end, id=202601), dict(end, roster_id=202), dict(end, hits=True),
                     dict(end, points=1.5), dict(end, points=-1), dict(end, points=2**31), dict(end, strikes=8),
                     dict(end, is_complete='true'), dict(end, pitches=0), dict(end, points=300),
                     {k: v for k, v in end.items() if k != 'hits'}):
            self.post(data)
            self.assertEqual(self.path.read_bytes(), before)
        server.reply_body('challenge.post_stats', 'empty', '{')
        server.reply_body('challenge.post_stats', 'empty', '{"points":0,' + json.dumps(end)[1:])
        self.assertEqual(self.path.read_bytes(), before)
        self.assertEqual(self.current().find('leaderboard_top_ten/challenger').get('points'), '3000')

    def test_clock_rollback(self):
        weeks = {str(202701 + i): {} for i in range(52)}
        weeks.update({str(202801 + i): {} for i in range(8)})
        server.save_state({'weekly_challenge': {'weeks': weeks}})
        self.post(upload(), upload(3, 8, 300))
        server.progress_file.forget()
        self.assertEqual(self.current().find('in_progress').get('points'), '300')
        self.post(upload(9, 17, 500, True))
        kept = server.load_state(migrate_team=False)['weekly_challenge']['weeks']
        self.assertEqual(len(kept), 60)
        self.assertEqual(kept['202653']['best']['points'], 500)

    def test_old_week_requires_original_batter(self):
        self.post(upload(), upload(2, 4, 150))
        with patch.object(server, 'weekly_today', return_value=DAY + datetime.timedelta(days=5)):
            self.post(upload(9, 14, 250, True, batter=303))
            self.assertIsNone(self.current().find('leaderboard_top_ten/challenger'))
            self.post(upload(9, 14, 250, True))
        self.assertEqual(self.current().find('leaderboard_top_ten/challenger').get('points'), '250')

    def test_text_pages(self):
        for title, words in (('Rules and Policy', ('9 strikes', 'every Monday')), ('Tips', ('Multiplier', 'Show Hits'))):
            body, kind = server.reply_body('document.view_by_title', 'empty', json.dumps(
                dict(document_category='COTW', title='Challenge of the Week ' + title)))
            page = ET.fromstring(body).find('response/document')
            self.assertEqual(kind, 'weekly challenge: text page')
            self.assertTrue(page.get('title'))
            for word in words:
                self.assertIn(word, page.text)
            if title != 'Tips':
                for parlay in self.current().iter('parlay'):
                    self.assertIn(f"{parlay.get('name')}: {parlay.get('description')} ({parlay.get('points')} points)", page.text)
        for other in ('{"document_category":"COTW","title":"x"}', '{"document_category":"OTHER","title":"y"}', '[]', '{'):
            self.assertIsNone(ET.fromstring(server.reply_body('document.view_by_title', 'empty', other)[0]).find('.//document'))

    def test_no_leader_with_zero_points(self):
        self.post(upload(), upload(9, 17, 0, True))
        self.assertIsNone(self.current().find('leaderboard_top_ten/challenger'))
        self.assertEqual(self.request('challenge.view_leaderboard').find('leaderboard/player').get('attempts'), '1')
        self.post(upload(), upload(9, 20, 700, True, hits=1))
        self.assertEqual(self.current().find('leaderboard_top_ten/challenger').get('points'), '700')

    def test_both_boards(self):
        for name in ('challenge.view_leaderboard', 'leaderboard.view_challenge'):
            empty = self.request(name)
            self.assertEqual(empty.findall('leaderboard/player'), [])
            self.assertIsNotNone(empty.find('my_stats'))
            self.assertIsNotNone(empty.find('leaderboard_columns'))
        self.post(upload(), upload(9, 12, 500, True, hits=2))
        for name in ('challenge.view_leaderboard', 'leaderboard.view_challenge'):
            board = self.request(name)
            self.assertEqual(len(board.findall('leaderboard/player')), 1)
            listed = 'Your best' if name == 'challenge.view_leaderboard' else 'Me & You'     # the first is shown in a round
            for row, who in ((board.find('leaderboard/player'), listed), (board.find('my_stats'), 'Me & You')):
                self.assertEqual([row.get(key) for key in ('username', 'points', 'rank', 'hits')], [who, '500', '1', '2'])
        self.assertEqual(self.current().find('leaderboard_top_ten/challenger').get('username'), 'Your best')
        self.assertEqual(board.find('leaderboard').get('total'), '1')
        self.assertEqual([col.get('name') for col in board.findall('leaderboard_columns/column')],
                         ['rank', 'points', 'hits'])

    def test_weekly_failure_is_local(self):
        banner = self.root / 'CROSS/LIVE/PROFILEBANNER_COTW.WEBP'
        banner.parent.mkdir(parents=True)
        banner.touch()
        empty = {'entries': [], 'files': {}, 'override': {}}
        roster = '/__host/local/scout-content/DEFAULT_ROSTERS.zip'
        with (patch.object(server, 'REPLIES_DIR', str(Path(__file__).parent / 'replies')),
              patch.object(server, 'player_art', return_value=empty),
              patch.object(server, 'equipment_faces', return_value=empty),
              patch.object(server, '_content_info', {'DEFAULT_ROSTERS': {'name': 'roster.zip', 'data': b'roster'}}),
              patch.object(server.weekly_challenge, 'render_matchup', return_value=b'picture'),
              patch.object(server, 'register_picture', side_effect=OSError('bad picture'))):
            body, kind = server.reply_body('mlb_login.post_update', 'empty', '{}')
            self.assertEqual(kind, 'made')
            self.assertIn('<response', body)
            self.assertEqual(server.web_answer('GET', roster), (200, b'roster'))
            self.assertIsNone(self.current())
        with patch.object(server, 'weekly_today', side_effect=OverflowError):
            self.assertEqual(server.active_weekly_art()['entries'], [])
            self.assertIsNone(self.current())
        (self.root / 'weeks.json').write_text('{')
        self.assertIsNone(self.current())

    def test_picture(self):
        from PIL import Image
        path = self.root / 'CROSS/LIVE/PROFILEBANNER_COTW.WEBP'
        path.parent.mkdir(parents=True)
        Image.new('RGB', (2048, 1024)).save(path)
        name = self.current().get('matchup_info_texture')
        self.assertEqual(name, 'WEEKLY_MATCHUP_202653')
        pictures = server.active_weekly_art()
        self.assertEqual(len(pictures['entries']), 2)
        with zipfile.ZipFile(io.BytesIO(next(iter(pictures['files'].values())))) as archive:
            self.assertEqual(archive.namelist(), [name + '.webp'])

    def test_rotation_content(self):
        entries = weekly.read_content(CONTENT)
        self.assertEqual(len(entries), 16)
        self.assertEqual(len({(w['batter'], w['pitcher']) for w in entries}), 16)
        self.assertTrue(all(len(w['bonuses']) == 4 for w in entries))
        self.assertEqual(server.WEEKLY_NAMES, ('challenge.current', 'challenge.post_stats',
                                               'challenge.view_leaderboard', 'leaderboard.view_challenge'))
