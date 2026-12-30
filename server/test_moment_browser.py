import re
import unittest
from unittest.mock import patch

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

    def test_unplayed_groups_and_sets_are_available(self):
        group_ids = ",".join(map(str, self.groups))
        set_ids = ",".join(str(sid) for group in self.groups.values() for sid in group["sets"])
        groups = rows(self.reply("view_group_progress", group_ids=group_ids), "Group")
        sets = rows(self.reply("view_set_progress", set_ids=set_ids), "Set")
        self.assertTrue(groups and sets)
        self.assertEqual({row["state"] for row in groups + sets}, {"2"})

    def test_definitions_are_marked_unlocked(self):
        group_ids = ",".join(map(str, self.groups))
        for row in rows(self.reply("view_groups", group_ids=group_ids), "Group"):
            self.assertEqual((row["unlockCriteriaInitialState"], row["unlockCriteriaType"]), ("2", "0"))
        for row in rows(self.reply("view_sets", group_ids=group_ids), "Set"):
            self.assertEqual((row["UnlockCriteriaInitialState"], row["UnlockCriteriaType"]), ("2", "0"))
            self.assertGreater(int(row["NumGames"]), 0)


if __name__ == "__main__":
    unittest.main()
