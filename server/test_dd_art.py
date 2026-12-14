import unittest

import olserver


class BattleRoyalePackFaceTest(unittest.TestCase):
    def test_flawless_reward_uses_its_disc_face(self):
        packs = olserver.br_choice_packs()
        self.assertEqual(packs[olserver.BR_FLAWLESS]["texture"], "CPACK_BR_FLAWLESS")
        self.assertEqual(packs[olserver.BR_REWIND]["texture"], "PACK_THESHOW")

    def test_rewind_tiers_use_their_disc_faces(self):
        packs = olserver.br_choice_packs()
        silver, gold, diamond = olserver.BR_CHOICES[:3]
        self.assertEqual(packs[silver]["texture"], "CPACK_BR_PRO_SILVER")
        self.assertEqual(packs[gold]["texture"], "CPACK_BR_PRO_GOLD")
        self.assertEqual(packs[diamond]["texture"], "CPACK_BR_PRO_DIAMOND")


if __name__ == "__main__":
    unittest.main()
