import json
import re
import unittest
from unittest.mock import patch
from xml.etree import ElementTree as ET

import olserver


def rows(text, tag):
    return [dict(re.findall(r'(\w+)="([^"]*)"', attrs)) for attrs in re.findall(rf'<{tag} ([^>]*)/?>', text)]


class MomentBrowserTest(unittest.TestCase):
    """The browser hides groups, sets and Moments whose state is 0 or less (Show 24 found the same)."""

    def setUp(self):
        self.content = olserver.active_title_content()
        self.groups = self.content.moment_groups
        if not self.groups:
            self.skipTest("active content has no Moments browser groups")
        fresh = patch.object(olserver, "load_state", return_value={})
        fresh.start()
        self.addCleanup(fresh.stop)

    def reply(self, method, **query):
        return olserver.moment_browser_reply(method, query, self.content)[0]

    def test_retry_keeps_the_lost_moment_in_its_slot(self):
        group = next(iter(self.groups.values()))
        group_set = next(row for row in group["sets"].values() if len(row["moment_ids"]) > 1)
        ids = group_set["moment_ids"]
        mid = ids[0]
        progress = {"attempt": 1, "receipts": {}}
        state = {"ordinary_moments": {str(mid): progress}}
        for context in (olserver.BROWSER_MOMENT_CONTEXT, olserver.PROGRAM_MOMENT_CONTEXT,
                        olserver.PROGRAM_MOMENT_LAUNCH, olserver.PROGRAM_MOMENT_OPPONENT):
            self.addCleanup(context.reset, context.set(context.get()))
        with patch.object(olserver, "load_state", return_value=state), patch.object(olserver, "save_state"):
            missions = ET.fromstring(self.reply("view_missions", set_ids=group_set["id"]))
            self.assertEqual([int(m.get("Id")) for m in missions.iter("SinglesMission")], list(ids))
            olserver.PROGRAM_MOMENT_LAUNCH.set(mid)
            query = dict(mission_id=mid, game_id=0, winning_criteria_achieved="", losing_criteria_achieved="",
                         data=dict(winning_totals=[dict(id=-1, value=0, success=0)], losing_totals=[]))
            name = "singles_mission.score_post"
            loss = olserver.program_moment_reply(name, json.dumps(query))[0]
            self.assertEqual(olserver.program_moment_reply(name, json.dumps(query))[0], loss)
            result = ET.fromstring(loss).find(".//SinglesMissionProgress")
            self.assertEqual((result.get("state"), result.get("games_completed")), ("2", "0"))
            self.assertFalse(olserver.moment_browser_complete(state, mid))
            olserver.program_moment_start("{}")
            self.assertEqual(progress["attempt"], 2)
            self.assertEqual(olserver.PROGRAM_MOMENT_LAUNCH.get(), mid)

    def test_unplayed_groups_and_sets_are_available(self):
        group_ids = ",".join(map(str, self.groups))
        set_ids = ",".join(str(sid) for group in self.groups.values() for sid in group["sets"])
        groups = rows(self.reply("view_group_progress", group_ids=group_ids), "Group")
        sets = rows(self.reply("view_set_progress", set_ids=set_ids), "Set")
        self.assertTrue(groups and sets)
        self.assertEqual({row["state"] for row in groups + sets}, {"2"})

    def test_moment_and_blue_showdown_criteria(self):
        words = {
            "R": ("Score ", " runs", " run"),
            "K": ("Strike out ", " batters", " batter"),
            "HR": ("Hit ", " home runs", " home run"),
            "OUTS": ("Fails at ", " outs", " out"),
            "RUNS": ("Fails at ", " runs allowed", " run allowed"),
        }
        sets = [row for group in self.groups.values() for row in group["sets"].values()]
        browser = self.reply("view_missions", set_ids=",".join(str(row["id"]) for row in sets))
        self.addCleanup(olserver.PROGRAM_MOMENT_CONTEXT.reset,
                        olserver.PROGRAM_MOMENT_CONTEXT.set(olserver.PROGRAM_MOMENT_CONTEXT.get()))
        params = json.dumps(dict(moment_ids=",".join(map(str, self.content.moments))))
        programs = olserver.program_moment_reply("singles_mission.view_missions_by_ids", params)[0]
        self.assertEqual({int(m.get("Id")) for m in ET.fromstring(programs).iter("SinglesMission")},
                         set(self.content.moments))
        blue = olserver.showdown_mission_definitions(
            {m.identifier for m in olserver.SHOWDOWN_BLUE_MOMENTS if m.kind < 3}, blue=True)
        for page in (browser, programs, blue):
            for mission in ET.fromstring(page).iter("SinglesMission"):
                for side in ("Winning", "Losing"):
                    detail = json.loads(mission.get(side + "CriteriaDetail"))
                    row, = detail["stat_conditions"]
                    with self.subTest(mission=mission.get("Id"), side=side):
                        self.assertEqual((row["pre"], row["post"], row["post_singular"]), words[row["field"]])
                        self.assertEqual((detail["stat_binder"], row["condition"], row["id"]), (0, ">=", -1))
                        if page == blue:
                            self.assertEqual((row["field"], row["value"]),
                                             ("R", 1) if side == "Winning" else ("OUTS", 3))
                        else:
                            moment = self.content.moments[int(mission.get("Id"))]
                            mode, field, value = olserver.MOMENT_OBJECTIVES[moment["objective"]]
                            if side == "Losing":
                                situation = self.content.situations[moment["situation_id"]]
                                field, value = ("RUNS", 1) if mode == "pitching" else ("OUTS", 3 - situation["outs"])
                            self.assertEqual((row["mode"], row["field"], row["value"]), (mode, field, value))

    def test_definitions_are_marked_unlocked(self):
        group_ids = ",".join(map(str, self.groups))
        for row in rows(self.reply("view_groups", group_ids=group_ids), "Group"):
            self.assertEqual((row["unlockCriteriaInitialState"], row["unlockCriteriaType"]), ("2", "0"))
        for row in rows(self.reply("view_sets", group_ids=group_ids), "Set"):
            self.assertEqual((row["UnlockCriteriaInitialState"], row["UnlockCriteriaType"]), ("2", "0"))
            self.assertGreater(int(row["NumGames"]), 0)


if __name__ == "__main__":
    unittest.main()
