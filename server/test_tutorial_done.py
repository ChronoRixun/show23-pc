"""The game keeps one tutorial step. arena_tutorial.get_user_progress sets it on the way into Diamond Dynasty and
every arena_team answer sets it again. The tutorial is done while the step equals the number of tasks; otherwise
Open Packs goes the tutorial's way, which is not made for choice packs."""

import unittest
import xml.etree.ElementTree as ET
from unittest.mock import patch

import olserver as server


class TutorialDone(unittest.TestCase):
    def test_a_team_answer_leaves_the_tutorial_done(self):
        for profile in ({}, {'profile': {}}):
            with self.subTest(profile=profile), patch.object(server, 'load_state', return_value=profile):
                tasks = ET.fromstring(server.starter_missions({})).find('dd_tutorial_tasks')
            self.assertEqual(int(tasks.get('current_step')), len(tasks.findall('task')))
            team = {**server.TEAM_PRESENTATION_DEFAULTS, 'id': server.DD_TEAM_ID}
            reply = server.team_reply(server.current_squad({}), team, allow_empty=True)
            self.assertEqual(ET.fromstring(reply).find('arena_team').get('onramp_step'), tasks.get('current_step'))


if __name__ == '__main__':
    unittest.main()
