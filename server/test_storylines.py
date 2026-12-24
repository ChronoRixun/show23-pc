import json
import tempfile
import unittest
import xml.etree.ElementTree as ET
from pathlib import Path
from unittest.mock import patch

import olserver


class StorylinesTest(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        for patcher in (patch.object(olserver, "STATE_FILE", str(Path(folder.name) / "state.json")),
                        patch.object(olserver, "all_cards", return_value=[]),
                        patch.object(olserver, "story_videos_ready", return_value=True)):
            patcher.start()
            self.addCleanup(patcher.stop)
        olserver.STORY_OPEN.set(False)
        self.content = olserver.storylines_content()
        self.story = self.content["stories"][0]

    def ask(self, name, **query):
        text, note = olserver.storylines_reply(name, json.dumps(query))
        root = ET.fromstring(text.split("?>", 1)[1].strip())
        return root.find("response"), note, root.findtext("status/message")

    def video(self, number, kind=1):
        return self.ask("storylines_video.view", storyline_group_id=10041, storyline_id=self.story["id"],
                        episode_id=self.story["episodes"][number - 1]["id"], video_type=kind)

    def main(self):
        return self.ask("storylines_main.view", storyline_group_id=10041)[0].find("storylines")

    def test_main_lists_every_story_and_episode(self):
        root = self.main()
        rows = root.findall("storyline")
        self.assertEqual((len(rows), len(root.findall("storyline/episode"))), (8, 66))
        self.assertEqual(root.get("intro_watched"), "false")
        self.assertIsNone(root.find("accolade_card"))         # nothing imported here
        for row in rows:
            self.assertEqual(int(row.get("total_episodes")), len(row.findall("episode")))
            self.assertEqual((row.get("completed_episodes"), row.get("outro_watched")), ("0", "false"))

    def test_teams_and_the_recap_picture(self):
        for row in self.main().findall("storyline"):
            self.assertRegex(row.get("narrative_thumbnail"), "^NGL_EPISODE_[A-Z_]+_RECAP$")
            for episode in row.findall("episode"):
                for field in ("team_1_city", "team_1_name", "team_2_city", "team_2_name"):
                    self.assertTrue(episode.get(field), field)
        first = self.main().find("storyline/episode")
        self.assertEqual(" ".join((first.get("team_1_city"), first.get("team_1_name"))), self.story["episodes"][0]["teams"][0][1])

    def test_without_the_update_there_is_one_honest_line(self):
        with patch.object(olserver, "story_videos_ready", return_value=False):
            reply, note, message = self.ask("storylines_main.view", storyline_group_id=10041)
        self.assertEqual(note, "refused")
        self.assertIn("1.21 update", message)
        self.assertFalse(olserver.STORY_OPEN.get())

    def test_ids_are_unique(self):
        ids = [self.content["group_id"], self.content["intro_mission_id"]]
        for story in self.content["stories"]:
            ids += [story["id"], story["outro_mission_id"], *(e["id"] for e in story["episodes"])]
        self.assertEqual(len(ids), len(set(ids)))
        self.assertFalse(set(ids) & set(olserver.active_title_content().moments))

    def test_episodes_open_one_after_another_and_are_remembered(self):
        self.assertEqual(self.video(2)[1], "refused")
        for number in range(1, len(self.story["episodes"]) + 1):
            self.assertEqual(self.video(number)[1], "storylines video")
            self.assertEqual(self.main().find("storyline").get("completed_episodes"), str(number))
        self.video(1)                                         # watching again changes nothing
        self.assertEqual(self.main().find("storyline").get("completed_episodes"), str(number))

    def test_outro_counts_only_after_all_episodes(self):
        advance = lambda: self.ask("mission.advance", mission_id=self.story["outro_mission_id"])
        advance()
        self.assertEqual(self.main().find("storyline").get("outro_watched"), "false")
        for number in range(1, len(self.story["episodes"]) + 1):
            self.video(number)
        advance()
        self.assertEqual(self.main().find("storyline").get("outro_watched"), "true")

    def test_a_video_counts_when_it_opens(self):
        # Leaving or skipping sends nothing, and an intro that does not count starts again at once.
        reply = self.ask("storylines_video.view", storyline_group_id=10041, video_type=0)[0]
        self.assertEqual(reply.find("storyline_group").get("intro_video"), "NLB_INTRO")
        self.assertEqual(self.main().get("intro_watched"), "true")
        self.video(1, kind=2)                                 # the outro, but no episode yet
        self.assertEqual(self.main().find("storyline").get("outro_watched"), "false")
        for number in range(1, len(self.story["episodes"]) + 1):
            self.video(number)
        self.video(1, kind=2)
        self.assertEqual(self.main().find("storyline").get("outro_watched"), "true")

    def test_other_missions_and_moments_are_left_alone(self):
        for name, query in (("mission.advance", {"mission_id": 5}), ("singles_mission.get_groups_list", {"raid_groups": 0}),
                            ("singles_mission.view_groups", {"group_ids": "1,2"}), ("singles_mission.view_teams", {"team_ids": 3}),
                            ("singles_mission.view_missions_by_ids", {"moment_ids": "733103"}),
                            ("arena_tutorial.singles_mission.view_situations", {}), ("singles_mission.view_situations", {})):
            self.assertIsNone(olserver.storylines_reply(name, json.dumps(query)), name)

    def test_groups_are_storylines_only_while_the_screen_is_open(self):
        self.main()
        reply = self.ask("singles_mission.get_groups_list", raid_groups=0)[0]
        self.assertEqual(reply.find("SinglesMissionGroups").get("ids"), "10041")
        olserver.storylines_reply("textures.screen", '{"screen":"DD_NavDiamondDynasty"}')
        self.assertIsNone(olserver.storylines_reply("singles_mission.get_groups_list", '{"raid_groups":0}'))

    def test_every_goal_reaches_the_screen(self):
        ids = ",".join(str(story["id"]) for story in self.content["stories"])
        missions = self.ask("singles_mission.view_missions", set_ids=ids)[0].findall("SinglesMissionSet/SinglesMission")
        episodes = [e for story in self.content["stories"] for e in story["episodes"]]
        self.assertEqual(len(missions), 66)
        for mission, episode in zip(missions, episodes):
            self.assertEqual(int(mission.get("Id")), episode["id"])
            rows = [row for key in ("WinningCriteriaDetail", "LosingCriteriaDetail")
                    for row in json.loads(mission.get(key))["stat_conditions"]]
            self.assertEqual(sorted(row["value"] for row in rows), sorted(goal[1] for goal in episode["goals"]))
            json.loads(mission.get("PerGameOptions"))
        by_id = self.ask("singles_mission.view_missions_by_ids", moment_ids=str(episodes[3]["id"]))[0]
        self.assertEqual(by_id.find("SinglesMissionSet/SinglesMission").get("Id"), str(episodes[3]["id"]))

    def test_sets_are_open_so_the_screen_has_a_list(self):
        sets = self.ask("singles_mission.view_sets", group_ids=10041)[0].findall("SinglesMissionGroup/Set")
        self.assertEqual([row.get("UnlockCriteriaInitialState") for row in sets], ["2"] * 8)

    def test_playing_is_refused_with_a_reason(self):
        _, note, message = self.ask("singles_mission.view_teams", team_ids=olserver.STORY_TEAM)
        self.assertEqual(note, "refused")
        self.assertIn("not possible yet", message)

    def test_recap_holds_only_real_videos(self):
        videos = self.video(1, kind=3)[0].findall("storyline/episode_list/episode")
        self.assertTrue(videos and all(row.get("episode_video") for row in videos))

    def test_damaged_progress_counts_as_none(self):
        for bad in ([], {"stories": 3}, {"stories": {str(self.story["id"]): 1}}, {"stories": {str(self.story["id"]): {"episodes": 7}}}):
            state = {"storylines": bad}
            self.assertEqual(olserver.story_done(state, self.story), (0, False))
            olserver.story_save(state, story=self.story, episode=self.story["episodes"][0])
            self.assertEqual(olserver.story_done(state, self.story), (1, False))


if __name__ == "__main__":
    unittest.main()
