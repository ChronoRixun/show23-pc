import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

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


def fake_webp(path, size=64):
    path.parent.mkdir(parents=True, exist_ok=True)
    body = b"VP8 " + b"\0" * size
    path.write_bytes(b"RIFF" + (len(body) + 4).to_bytes(4, "little") + b"WEBP" + body)


class EventBannerTest(unittest.TestCase):
    def test_generic_disc_banner_without_an_update(self):
        with patch.object(olserver, "UPDATE_DIR", None):
            for event in olserver.EVENTS.values():
                self.assertEqual(olserver.event_banner(event), "EVENT_TECHTEST")
                self.assertEqual(olserver.event_dashboard({}, event).count('texture="PACK_THESHOW"'), 0)

    def test_retail_banners_are_served_from_the_update(self):
        with tempfile.TemporaryDirectory() as root:
            for name in ("EVENT_KAIJU_THECITY", "EVENT_APRILMONTHLYAWARDS"):
                fake_webp(Path(root, "CROSS/LIVE", name + ".WEBP"))
            with patch.object(olserver, "UPDATE_DIR", root):
                banner = {key: olserver.event_banner(event) for key, event in olserver.EVENTS.items()}
                served = [entry[0] for entry in olserver.event_banner_art(root)["entries"]]
        self.assertEqual(banner, {"moonshot-forever": "EVENT_TECHTEST",  # its banner is absent here
                                  "april-monthly-awards": "EVENT_APRILMONTHLYAWARDS",
                                  "kaiju-part-1": "EVENT_KAIJU_THECITY",
                                  "career-tribute": "EVENT_TECHTEST"})
        self.assertEqual(served, ["EVENT_APRILMONTHLYAWARDS", "EVENT_KAIJU_THECITY"])


if __name__ == "__main__":
    unittest.main()
