import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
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


class MomentBackgroundTest(unittest.TestCase):
    def test_update_only_backgrounds_are_served_once(self):
        with tempfile.TemporaryDirectory() as root:
            base, update = Path(root, "base"), Path(root, "update")
            fake_webp(base / "CROSS/LIVE/MOM_BKG_WBC.WEBP")
            for name in ("MOM_PRO_ALLSTARGAME_BKG", "MOM_KAIJU_BKG", "PRO_KAIJU"):
                fake_webp(update / "CROSS/LIVE" / f"{name}.WEBP")
            content = SimpleNamespace(
                moments={1: {"texture_name": "MOM_PRO_ALLSTARGAME_BKG"}, 2: {"texture_name": "MOM_BKG_WBC"}},
                showdowns={7: {"moments": [{"art": "MOM_KAIJU_BKG"}, {"art": "PRO_KAIJU"}, {"art": "MOM_KAIJU_BKG"}]}})
            with patch.object(olserver, "LAYOUT", olserver.LAYOUT._replace(base=str(base), update=str(update))):
                names = olserver.moment_backgrounds(content, registered=("PRO_KAIJU",))
                self.assertEqual(names, ("MOM_PRO_ALLSTARGAME_BKG", "MOM_KAIJU_BKG"))
                served = olserver.authored_preview_art(str(update), names, "moment", 521600)
            self.assertEqual([entry[0] for entry in served["entries"]], list(names))

    def test_every_served_picture_has_its_own_number(self):
        with tempfile.TemporaryDirectory() as root:
            update = Path(root, "update")
            content = olserver.active_title_content()
            for name in (*olserver.EVENT_BANNERS.values(), *olserver.moment_backgrounds(content)):
                fake_webp(update / "CROSS/LIVE" / f"{name}.WEBP")
            empty = {"entries": [], "files": {}, "override": {}}
            with (patch.object(olserver, "LAYOUT", olserver.LAYOUT._replace(base=root, update=str(update))),
                  patch.object(olserver, "UPDATE_DIR", str(update)),
                  patch.object(olserver, "player_art", return_value=empty),
                  patch.object(olserver, "equipment_faces", return_value=empty)):
                numbers = [entry[1] for entry in olserver.card_art()["entries"]]
        self.assertGreater(len(numbers), 5)
        self.assertEqual(len(numbers), len(set(numbers)))

    def test_large_backgrounds_need_the_moment_limit(self):
        with tempfile.TemporaryDirectory() as root:
            update = Path(root)
            fake_webp(update / "CROSS/LIVE/MOM_KAIJU_BKG.WEBP", size=1_300_000)
            names = ("MOM_KAIJU_BKG",)
            self.assertEqual(olserver.authored_preview_art(str(update), names, "big", 1)["entries"], [])
            served = olserver.authored_preview_art(str(update), names, "big", 1,
                                                   limit=olserver.MOMENT_BACKGROUND_LIMIT)
            self.assertEqual([entry[0] for entry in served["entries"]], ["MOM_KAIJU_BKG"])


if __name__ == "__main__":
    unittest.main()
