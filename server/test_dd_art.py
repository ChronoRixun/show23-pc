import unittest

import olserver


class BattleRoyalePackFaceTest(unittest.TestCase):
    def test_flawless_reward_uses_its_disc_face(self):
        packs = olserver.br_choice_packs()
        self.assertEqual(packs[olserver.BR_FLAWLESS]["texture"], "CPACK_BR_FLAWLESS")
        self.assertEqual(packs[olserver.BR_REWIND]["texture"], "PACK_THESHOW")


if __name__ == "__main__":
    unittest.main()
