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


class ShopBundleFaceTest(unittest.TestCase):
    def test_bundles_use_their_disc_box_faces(self):
        for product, count in ((510051, 10), (510052, 20), (510053, 50)):
            bundle = olserver.SHOP_BUNDLES[product]
            self.assertEqual(bundle.count, count)
            self.assertEqual(bundle.texture, f"BOX{count}_THESHOW")
            self.assertEqual(olserver.program_pack_fields(product)["texture_name"], bundle.texture)


if __name__ == "__main__":
    unittest.main()
