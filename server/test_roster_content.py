"""Synthetic fixtures for the Show 23 roster content-update path."""

import hashlib
import io
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch
from urllib.parse import urlsplit
import xml.etree.ElementTree as ET
import zipfile

import olserver


LIVE = 'FRONTEND/STATS/ROSTER_LIVE.DAT'
MTO = 'FRONTEND/STATS/ROSTER_MTO.DAT'
STOCK = b'stock live roster' * 23
TOURNAMENT = b'tournament roster' * 31
LIVE_KIND = 'LIVE_ROSTERS'


class RosterContentTests(unittest.TestCase):
    def setUp(self):
        self.scratch = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.base = self.scratch / 'base'
        self.mods = self.scratch / 'mods'
        self.manifest = self.mods / '.overlay.txt'
        self.content = self.scratch / 'content'
        (self.base / LIVE).parent.mkdir(parents=True)
        (self.base / LIVE).write_bytes(STOCK)
        (self.base / MTO).write_bytes(TOURNAMENT)
        self.mods.mkdir()
        self.log = []
        self.enterContext(patch.multiple(
            olserver, CONTENT_DIR=str(self.content),
            ROSTER_DIRS={'base': str(self.base / 'FRONTEND/STATS')},
            LAYOUT=olserver.LAYOUT._replace(base=str(self.base)), ROSTER_SOURCE='base',
            _content_info={},
        ))
        self.enterContext(patch.dict(os.environ, {'BB_MODS_MANIFEST': ''}))

    def write_manifest(self, entries):
        self.manifest.write_bytes(b'BBMODS1\r\n' + entries.encode('utf-8'))
        os.environ['BB_MODS_MANIFEST'] = str(self.manifest)

    def update(self, kind=LIVE_KIND):
        xml = olserver.content_update_reply(json.dumps({'content_update_type': kind}))
        if xml is None:
            return None
        attributes = ET.fromstring(xml)[0].attrib
        url = urlsplit(attributes['content_url'])
        status, archive = olserver.web_answer('GET', '/__host/' + url.netloc + url.path)
        self.assertEqual(status, 200)
        self.assertEqual(hashlib.md5(archive).hexdigest(), attributes['md5'])
        self.assertEqual(len(archive), int(attributes['size']))
        with zipfile.ZipFile(io.BytesIO(archive)) as z:
            inner = {'LIVE_ROSTERS': 'roster_LIVE.dat', 'MTO_ROSTERS': 'roster_MTO.dat'}[kind]
            self.assertEqual(z.namelist(), [inner])
            return attributes, z.read(inner)

    def build(self):
        olserver.build_content(self.log.append)

    def test_redirect_and_disable_reuse_only_the_matching_content(self):
        self.build()
        stock = self.update()
        self.assertEqual(stock[1], STOCK)
        original_mto = self.update('MTO_ROSTERS')
        self.write_manifest(f'R\t{LIVE}\t{MTO}')
        self.build()
        redirected = self.update()
        self.assertEqual(redirected[1], TOURNAMENT)
        self.assertEqual(self.update('MTO_ROSTERS'), original_mto)
        for field in ('content_url', 'md5', 'id', 'uuid'):
            self.assertNotEqual(stock[0][field], redirected[0][field])
        self.assertIn(hashlib.sha256(TOURNAMENT).hexdigest(), redirected[0]['content_url'])
        archives = {path: path.stat().st_mtime_ns for path in self.content.rglob('*.zip')}
        os.environ.pop('BB_MODS_MANIFEST')
        self.build()
        self.assertEqual(self.update(), stock)
        self.assertEqual({path: path.stat().st_mtime_ns for path in self.content.rglob('*.zip')}, archives)

    def test_pack_file_later_rule_wins_and_same_path_new_bytes_invalidate(self):
        pack_file = self.mods / 'Pack/roster.dat'
        pack_file.parent.mkdir()
        pack_file.write_bytes(b'authored first version')
        self.write_manifest(f'R\t{LIVE}\t{MTO}\nF\t{LIVE.lower()}\tPack/roster.dat\n')
        self.build()
        first = self.update()
        self.assertEqual(first[1], b'authored first version')
        pack_file.write_bytes(b'authored second version')
        self.build()
        second = self.update()
        self.assertEqual(second[1], b'authored second version')
        self.assertNotEqual(first[0]['md5'], second[0]['md5'])

    def test_newer_directory_redirect_merges_missing_children_with_stock(self):
        folder = self.base / 'New/Stats'
        folder.mkdir(parents=True)
        (folder / 'ROSTER_MTO.DAT').write_bytes(b'new MTO')
        self.write_manifest(f'R\t{LIVE}\t{MTO}\nR\tfrontend/STATS\tNew/Stats\n')
        self.build()
        self.assertEqual(self.update()[1], STOCK)
        self.assertEqual(self.update('MTO_ROSTERS')[1], b'new MTO')

    def test_bad_or_stale_record_rejects_the_whole_manifest(self):
        for invalid in ('', 'R\tpath\t../escape\n', 'F\tpath\tPack/missing\n',
                        'R\tpath\tFRONTEND/STATS/ROSTER_LIVE.DAT\textra\n',
                        'F\tpath\t.hidden/file\n', 'R\tpath\tCON.abc\n',
                        'R\tpath\tC:\\file\n', 'R\tpath\twith\x00nul\n',
                        f'R\t{"a" * 241}/{"b" * 240}\t{MTO}\n',
                        f'F\tpath\tPack/{"é" * 128}\n'):
            with self.subTest(invalid=invalid[:60]):
                self.log.clear()
                self.write_manifest(f'R\t{LIVE}\t{MTO}\n' + (invalid or '\n'))
                self.build()
                self.assertEqual(self.update()[1], STOCK)
                self.assertTrue(any('rejected' in line for line in self.log))

    def test_rule_limit_applies_to_whole_manifest(self):
        self.write_manifest(f'R\t{LIVE}\t{MTO}\n' * 4096)
        self.build()
        self.assertEqual(self.update()[1], TOURNAMENT)
        self.write_manifest(f'R\t{LIVE}\t{MTO}\n' * 4097)
        self.build()
        self.assertEqual(self.update()[1], STOCK)

    def test_masking_a_roster_warns_and_serves_stock(self):
        self.write_manifest(f'R\tFRONTEND/STATS\t{MTO}\n')
        self.build()
        self.assertEqual(self.update()[1], STOCK)
        self.assertTrue(any(MTO in line and 'using stock' in line for line in self.log))

    def test_source_removed_after_manifest_load_falls_back_to_stock(self):
        pack_file = self.mods / 'Pack/roster.dat'
        pack_file.parent.mkdir()
        pack_file.write_bytes(b'temporary roster')
        self.write_manifest(f'F\t{LIVE}\tPack/roster.dat\n')
        rules = olserver.load_roster_overlay(str(self.manifest), self.base, self.log.append)
        self.assertEqual(len(rules), 1)
        pack_file.unlink()
        disc = self.base / LIVE
        self.assertEqual(olserver.read_effective_roster(disc, disc.name, rules, self.log.append),
                         (disc, STOCK))

    def test_corrupt_cache_is_repaired_before_advertising(self):
        self.build()
        initial = self.update()
        archive = next(self.content.rglob('LIVE_ROSTERS-*.zip'))
        archive.write_bytes(b'interrupted zip')
        self.build()
        self.assertEqual(self.update(), initial)
        self.assertTrue(zipfile.is_zipfile(archive))

    def test_link_below_pack_root_rejects_the_whole_manifest(self):
        target = self.scratch / 'outside'
        target.mkdir()
        (target / 'file').write_bytes(b'outside both roots')
        link = self.mods / 'Pack'
        if os.name == 'nt':
            subprocess.run(['cmd.exe', '/c', 'mklink', '/J', str(link), str(target)],
                           check=True, capture_output=True)
            self.addCleanup(link.rmdir)
        else:
            link.symlink_to(target, target_is_directory=True)
        self.write_manifest(f'R\t{LIVE}\t{MTO}\nF\tother\tPack/file\n')
        self.build()
        self.assertEqual(self.update()[1], STOCK)
        self.assertTrue(any('rejected' in line for line in self.log))


if __name__ == '__main__':
    unittest.main()
