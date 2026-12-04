import os
import unittest
from unittest.mock import patch

import olserver


class UniformSelectorTest(unittest.TestCase):
    @patch.object(olserver, "_mlb_uniforms", {1: [{"assetname": "home"}, {"assetname": "away"}]})
    def test_custom_selectors_are_enabled_by_default(self):
        stock = 0x0001000100010007
        for setting in (None, "0", "yes", "1"):
            with self.subTest(setting=setting), patch.dict(os.environ):
                if setting is None:
                    os.environ.pop("BB_SHOW_UNIFORM_READBACK", None)
                else:
                    os.environ["BB_SHOW_UNIFORM_READBACK"] = setting
                for side in ("home", "away"):
                    fallback = olserver.cpu_team(1)[f"{side}_uniform_id"]
                    expected = 10001 if setting != "0" else fallback
                    self.assertEqual(olserver.worn_uniform("10001", side), expected)
                    self.assertEqual(olserver.worn_uniform(stock, side), stock)
                    self.assertEqual(olserver.worn_uniform(None, side), fallback)


if __name__ == "__main__":
    unittest.main()
