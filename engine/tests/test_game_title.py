"""Keep the Show 24 title out of the Show 23 runtime's UI and logs."""
import re
import tokenize
import unittest

from paths import ROOT


# Match comments and character literals first so quotes inside them are ignored.
# Match strings as complete tokens so comment markers inside strings stay visible.
C_TOKENS = re.compile(
    r"""//[^\n]*|/\*[\s\S]*?\*/|'(?:\\.|[^'\\\n])*'"""
    r'''|(?P<string>R"(?P<delimiter>[^()\\\s]{0,16})\([\s\S]*?\)(?P=delimiter)"'''
    r'''|"(?:\\.|[^"\\\n])*")'''
)


class GameTitleTests(unittest.TestCase):
    def test_runtime_has_no_show24_title(self):
        old_title = "MLB The Show 24"
        hits = []
        for folder in ("src", "gpu", "scripts"):
            for path in sorted((ROOT / folder).rglob("*")):
                relative = path.relative_to(ROOT)
                if "third_party" in relative.parts:
                    continue
                if path.suffix in {".c", ".cpp", ".h", ".hpp", ".inc"}:
                    data = path.read_bytes()
                    if old_title.encode("ascii") not in data:
                        continue
                    source = data.decode("utf-8", errors="surrogateescape")
                    for token in C_TOKENS.finditer(source):
                        literal = token.group("string")
                        if literal and old_title in literal:
                            line = source.count("\n", 0, token.start()) + 1
                            hits.append(f"{relative.as_posix()}:{line}")
                elif path.suffix == ".py":
                    with tokenize.open(path) as source:
                        for token in tokenize.generate_tokens(source.readline):
                            if token.type == tokenize.STRING and old_title in token.string:
                                hits.append(f"{relative.as_posix()}:{token.start[0]}")

        self.assertFalse(hits, "Show 24 title in runtime literals:\n" + "\n".join(hits))
