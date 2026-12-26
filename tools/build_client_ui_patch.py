#!/usr/bin/env python3
"""Build the dual-job client UI patch for the 32-bit Lua 5.1 Angel client.

The canonical MAIN.L source is the repository-maintained extracted_luas/main.lua.
MAIN.L belongs to update32; WND01.XML belongs to update26. Keep each replacement
in the archive that already contains the original member because the PAK updater
replaces entries in place and does not add missing members.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import re
import subprocess
import tempfile
from pathlib import Path
import xml.etree.ElementTree as ET

BUTTON_COMBAT = 28970
BUTTON_PROFESSION = 28971
ICON_COMBAT = 28972
ICON_PROFESSION = 28973
EXPECTED_LUA_HEADER = bytes.fromhex("1b4c75615100010404040800")


def patch_main_source(source: str) -> str:
    """Add the UI initializer once, immediately after character-info creation."""
    source = source.replace("\r\n", "\n")
    call = "  CreateJobSwapButtons(WND_CHAR_INFO)"
    if call in source:
        if source.count(call) != 1:
            raise ValueError("CreateJobSwapButtons call is duplicated in MAIN.L source")
        return source

    marker = "  CreateCharInfoWnd()\n  UpdateCharInfoWnd()"
    if source.count(marker) != 1:
        raise ValueError(
            "Could not find the unique CreateMainWnd character-info initialization marker"
        )
    return source.replace(
        marker,
        "  CreateCharInfoWnd()\n  CreateJobSwapButtons(WND_CHAR_INFO)\n  UpdateCharInfoWnd()",
        1,
    )


def patch_wnd01_xml(original: bytes) -> bytes:
    """Add two child buttons to window 158 while preserving the original XML text."""
    bom = original.startswith(b"\xef\xbb\xbf")
    text = original.decode("utf-8-sig")
    newline = "\r\n" if "\r\n" in text else "\n"

    control_ids = (BUTTON_COMBAT, BUTTON_PROFESSION, ICON_COMBAT, ICON_PROFESSION)
    present = {int(value) for value in re.findall(r'\bid="(\d+)"', text)}
    already = [value for value in control_ids if value in present]
    if already:
        expected = set(control_ids)
        if set(already) != expected:
            raise ValueError(f"Partial job UI XML IDs already exist: {already}")
        if (f"<child>{BUTTON_COMBAT}</child>" not in text
                or f"<child>{BUTTON_PROFESSION}</child>" not in text):
            raise ValueError("Job UI IDs exist, but the parent window child list is incomplete")
        ET.fromstring(text)
        return (b"\xef\xbb\xbf" if bom else b"") + text.encode("utf-8")

    parent_pattern = re.compile(
        r'(<window\b(?=[^>]*\bid="158")[^>]*>)(.*?)(</window>)',
        re.DOTALL,
    )
    parent_matches = list(parent_pattern.finditer(text))
    if len(parent_matches) != 1:
        raise ValueError(f"Expected one window definition with id=158, found {len(parent_matches)}")

    parent = parent_matches[0]
    body = parent.group(2).rstrip()
    body += (
        newline + "        <child>28970</child>"
        + newline + "        <child>28971</child>"
        + newline + "    "
    )
    text = text[:parent.start(2)] + body + text[parent.end(2):]

    icon_pattern = re.compile(
        r'(<icon\s+id="158"[^>]*>.*?</icon>)',
        re.DOTALL,
    )
    icon_matches = list(icon_pattern.finditer(text))
    if len(icon_matches) != 1:
        raise ValueError(f"Expected one icon definition with id=158, found {len(icon_matches)}")

    definitions = [
        f'    <window class="WND_CLASS_BUTTON" range="175,1,14,14" id="{BUTTON_COMBAT}" icon="{ICON_COMBAT}" tooltip="10040" tooldelay="5" tooltext="Switch to Combat Job">',
        '        <style wsVisible="" wsTab="" />',
        '        <OnCommand>OnJobSwitchCombat</OnCommand>',
        '    </window>',
        f'    <icon id="{ICON_COMBAT}" dir="\\skill\\" normal="s09" focus="normal" down="normal" disable="normal" />',
        f'    <window class="WND_CLASS_BUTTON" range="190,1,14,14" id="{BUTTON_PROFESSION}" icon="{ICON_PROFESSION}" tooltip="10040" tooldelay="5" tooltext="Switch to Profession Job">',
        '        <style wsVisible="" wsTab="" />',
        '        <OnCommand>OnJobSwitchProfession</OnCommand>',
        '    </window>',
        f'    <icon id="{ICON_PROFESSION}" dir="\\skill\\" normal="s20" focus="normal" down="normal" disable="normal" />',
    ]
    insertion = newline + newline.join(definitions) + newline
    position = icon_matches[0].end()
    text = text[:position] + insertion + text[position:]

    # Verify the patched document is well-formed before it is packaged.
    ET.fromstring(text)
    return (b"\xef\xbb\xbf" if bom else b"") + text.encode("utf-8")


def sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def patch_output_paths(root: Path) -> dict[str, Path]:
    """Return output paths in the PAKs that own the original client members."""
    return {
        "main_l": root / "update32" / "script" / "main.l",
        "wnd01_xml": root / "update26" / "setting" / "eng" / "wnd01.xml",
        "manifest": root / "manifest.json",
    }


def build(args: argparse.Namespace) -> dict:
    main_source_path = Path(args.main_source)
    jobswap_path = Path(args.jobswap)
    wnd01_path = Path(args.wnd01)
    output_root = Path(args.output_root)
    luac = Path(args.luac)

    if not main_source_path.is_file():
        raise FileNotFoundError(main_source_path)
    if not jobswap_path.is_file():
        raise FileNotFoundError(jobswap_path)
    if not wnd01_path.is_file():
        raise FileNotFoundError(wnd01_path)
    if not luac.is_file():
        raise FileNotFoundError(luac)

    main_source = patch_main_source(main_source_path.read_text(encoding="utf-8-sig"))
    jobswap_source = jobswap_path.read_text(encoding="utf-8-sig")
    xml_bytes = patch_wnd01_xml(wnd01_path.read_bytes())

    # Keep each asset in its original package. The local PAK writer only replaces
    # existing members; putting WND01.XML in update32 silently skipped it.
    outputs = patch_output_paths(output_root)
    bytecode_path = outputs["main_l"]
    xml_path = outputs["wnd01_xml"]
    bytecode_path.parent.mkdir(parents=True, exist_ok=True)
    xml_path.parent.mkdir(parents=True, exist_ok=True)

    combined_source = main_source.rstrip() + "\n\n" + jobswap_source.strip() + "\n"
    with tempfile.TemporaryDirectory(prefix="ao-client-lua-") as temp:
        temp_dir = Path(temp)
        source_path = temp_dir / "main.lua"
        source_path.write_text(combined_source, encoding="utf-8", newline="\n")
        subprocess.run(
            [str(luac.resolve()), "-o", str(bytecode_path.resolve()), "main.lua"],
            cwd=temp_dir,
            check=True,
            capture_output=True,
            text=True,
        )

    bytecode = bytecode_path.read_bytes()
    if not bytecode.startswith(EXPECTED_LUA_HEADER):
        raise ValueError(
            "luac output header does not match the client's 32-bit Lua 5.1 format: "
            + bytecode[:12].hex()
        )
    for callback in (b"OnJobSwitchCombat", b"OnJobSwitchProfession", b"CreateJobSwapButtons"):
        if callback not in bytecode:
            raise ValueError(f"Compiled MAIN.L is missing {callback.decode('ascii')}")

    xml_path.write_bytes(xml_bytes)
    manifest = {
        "target_paks": {"main_l": "update32", "wnd01_xml": "update26"},
        "client_lua": "Lua 5.1, 32-bit chunk layout",
        "lua_header": bytecode[:12].hex(),
        "main_l_sha256": sha256(bytecode),
        "wnd01_xml_sha256": sha256(xml_bytes),
        "main_source_sha256": sha256(main_source.encode("utf-8")),
        "jobswap_source_sha256": sha256(jobswap_source.encode("utf-8")),
        "buttons": {
            "combat": {"window_id": BUTTON_COMBAT, "skill_icon": 9, "callback": "OnJobSwitchCombat"},
            "profession": {"window_id": BUTTON_PROFESSION, "skill_icon": 20, "callback": "OnJobSwitchProfession"},
        },
        "packet": {"netcommand": 10, "sentinel": 65535, "combat": 1, "profession": 2},
    }
    outputs["manifest"].parent.mkdir(parents=True, exist_ok=True)
    outputs["manifest"].write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")

    if args.write_main_source:
        Path(args.write_main_source).write_text(main_source, encoding="utf-8", newline="\n")

    return manifest


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--main-source", required=True, help="Unluac output for update32 SCRIPT/MAIN.L")
    parser.add_argument("--jobswap", required=True, help="Source for the job switch callbacks")
    parser.add_argument("--wnd01", required=True, help="Original update26 SETTING/ENG/WND01.XML")
    parser.add_argument("--output-root", required=True, help="Root client_patches folder; assets are split across update26 and update32")
    parser.add_argument("--luac", required=True, help="32-bit Lua 5.1 luac executable")
    parser.add_argument("--write-main-source", help="Optional path to save the patched canonical MAIN.L source")
    args = parser.parse_args()
    manifest = build(args)
    print(json.dumps(manifest, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
