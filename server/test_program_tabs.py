"""Other Programs detail and postgame replies across public content revisions."""

import unittest
import xml.etree.ElementTree as ET
from copy import deepcopy
from unittest.mock import patch

import olserver as server


class ProgramTabs(unittest.TestCase):
    def test_seventh_tab_rejected(self):
        content = server.active_title_content()
        program = deepcopy(content.programs[736009])
        for group in program['stages']:
            group.pop('tab', None)
        missions = {g['mission_id']: content.missions[g['mission_id']]
                    for group in program['stages'] for g in group['goals']}
        with self.assertRaisesRegex(ValueError, '6 program tabs'):
            server.validate_authored_programs([program], missions, ValueError,
                                              reward_packs=server.choice_pack_products(), expanded=True)

    def test_all_missions_once(self):
        for path in server.MISSION_CONTENT_DIR.parent.glob('r*/programs.json'):
            content = server.load_title_content(path.parent)
            with patch.object(server, 'active_title_content', return_value=content):
                for pid, program in content.programs.items():
                    expected = [g['mission_id'] for group in program['stages'] for g in group['goals']]
                    for detail in (False, True):
                        row = ET.Element('program')
                        server.authored_program_goals(row, program, {}, content.missions, 0,
                                                      include_moments=detail)
                        tabs = row.findall('stages/stage')
                        self.assertLessEqual(len(tabs), 6, pid)
                        actual = [int(g.get('id')) for g in row.iter('goal')
                                  if int(g.get('id')) in content.missions]
                        self.assertCountEqual(actual, expected, pid)
                        if pid in (736009, 735002, 735005):
                            self.assertEqual(len(tabs), 1)
                            self.assertEqual(tabs[0].get('is_unlocked'), '1')
                            self.assertEqual(actual, expected)

    def test_late_credits_and_current_tab(self):
        content = server.active_title_content()
        for pid in (736009, 735002, 735005):
            program = content.programs[pid]
            for group in program['stages'][6:]:
                for goal in group['goals']:
                    mid = goal['mission_id']
                    state = {'profile': {}}
                    target = content.missions[mid]['target']
                    server.settle_authored_programs(state, {str(mid): target}, program_id=pid)
                    saved = server.authored_program_state(state['profile'], program)
                    self.assertEqual(server.authored_program_status(program, saved, content.missions),
                                     (goal['points'], 0))
            units = {str(g['mission_id']): content.missions[g['mission_id']]['target']
                     for group in program['stages'] for g in group['goals']}
            fields = server.authored_program_fields(program, {'units': units}, content.missions)
            self.assertEqual(fields['current_stage'], 0)
            self.assertEqual(fields['tickets_earned'], program['total_points'])
