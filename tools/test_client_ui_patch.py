import unittest
import xml.etree.ElementTree as ET

from pathlib import Path

from tools.build_client_ui_patch import patch_main_source, patch_wnd01_xml, patch_output_paths


class ClientJobUiPatchTests(unittest.TestCase):
    def test_assets_target_the_paks_that_contain_the_original_members(self):
        paths = patch_output_paths(Path("client_patches"))
        self.assertEqual(paths["main_l"], Path("client_patches/update32/script/main.l"))
        self.assertEqual(paths["wnd01_xml"], Path("client_patches/update26/setting/eng/wnd01.xml"))
        self.assertEqual(paths["manifest"], Path("client_patches/manifest.json"))

    def test_main_hook_is_inserted_once(self):
        source = "function CreateMainWnd()\n  CreateCharInfoWnd()\n  UpdateCharInfoWnd()\nend\n"
        patched = patch_main_source(source)
        self.assertEqual(patched.count("CreateJobSwapButtons(WND_CHAR_INFO)"), 1)
        self.assertIn("CreateCharInfoWnd()\n  CreateJobSwapButtons(WND_CHAR_INFO)\n  UpdateCharInfoWnd()", patched)
        self.assertEqual(patch_main_source(patched), patched)

    def test_wnd01_gets_two_buttons_and_is_idempotent(self):
        original = b"""<?xml version="1.0"?>
<root>
  <window class="WND_CLASS_BASE" range="0,0,205,62" id="158" icon="158">
    <style wsVisible="" wsMoveable="" />
    <child>831</child>
  </window>
  <icon id="158" dir="\\wnd01\\" normal="w008_01_1" focus="normal" down="normal" disable="normal">
    <attrib ICON_ATTRIB_THEME="" ICON_ATTRIB_FAST="" />
  </icon>
</root>
"""
        patched = patch_wnd01_xml(original)
        root = ET.fromstring(patched)
        self.assertEqual(len(root.findall(".//window[@id='28970']")), 1)
        self.assertEqual(len(root.findall(".//window[@id='28971']")), 1)
        self.assertEqual(len(root.findall(".//icon[@id='28972']")), 1)
        self.assertEqual(len(root.findall(".//icon[@id='28973']")), 1)
        self.assertIn(b"<child>28970</child>", patched)
        self.assertIn(b"<child>28971</child>", patched)
        self.assertEqual(patch_wnd01_xml(patched), patched)

    def test_main_hook_preserves_repo_specific_map_define(self):
        source = (
            'function CreateMainWnd()\n'
            '  CreateCharInfoWnd()\n'
            '  UpdateCharInfoWnd()\n'
            'end\n'
            'if game.isdef("__DATA29MAP") then\n'
            '  window.show(WND_STAGEMAP, false)\n'
            'end\n'
        )
        patched = patch_main_source(source)
        self.assertIn('__DATA29MAP', patched)
        self.assertNotIn('__DATA28MAP', patched)

    def test_wnd01_rejects_partial_collisions(self):
        original = b"""<root>
<window id="158"><child>831</child></window>
<icon id="28970" />
</root>"""
        with self.assertRaises(ValueError):
            patch_wnd01_xml(original)


if __name__ == "__main__":
    unittest.main()
