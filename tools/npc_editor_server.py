#!/usr/bin/env python3
"""Local stdlib-only NPC editor for Angels Online Preservation.

Run from the repository root:
    py -3.12 tools/npc_editor_server.py --open

The browser is read-only until Save is pressed. The companion validates all
values again, writes the map spawn, and optionally writes an idle dialogue.
Timestamped backups are stored under data/backups/npc_editor/.
"""
from __future__ import annotations

import argparse
import datetime as dt
import html
import json
import logging
import os
import re
import shutil
import struct
import tempfile
import threading
import urllib.parse
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
TOOLS = Path(__file__).resolve().parent
PLANTILLAS = ROOT / "server" / "plantillas"
APP_FILE = ROOT / "server" / "app.py"
TRANSITABLE = PLANTILLAS / "transitable.bin"
DIALOGOS_FILE = PLANTILLAS / "dialogos_npc.json"
HTML_FILE = TOOLS / "npc_editor.html"
BACKUP_DIR = ROOT / "data" / "backups" / "npc_editor"

# Maps without a hard-coded legacy interval receive a globally disjoint block.
# misiones.stage_de_entidad() resolves these IDs from the map's spawns array.
FALLBACK_BASE = 800_000_000
FALLBACK_WIDTH = 1_000
MAX_BODY = 64 * 1024
KLASS_CHOICES = {199, 200, 400}

LOG = logging.getLogger("npc_editor")
WRITE_LOCK = threading.RLock()
RANGE_RE = re.compile(r"(\d+)\s*<=\s*ent\s*<=\s*(\d+)")
STAGE_RE = re.compile(r"_st_ent\s*=\s*(\d+)")
NPC_TAG_RE = re.compile(r"<npc\b[^>]*>")
MSG_TAG_RE = re.compile(
    r'<[^>]*?編號="(\d+)"[^>]*?(?:內容|訊息|文字)="([^"]*)"', re.S
)


class EditorError(ValueError):
    """A validation error suitable for returning to the browser."""


class DuplicateError(EditorError):
    """An entity ID or dialogue key already exists."""


def read_json(path: Path) -> dict[str, Any]:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError as exc:
        raise EditorError(f"Required file is missing: {path.relative_to(ROOT)}") from exc
    except (OSError, json.JSONDecodeError) as exc:
        raise EditorError(f"Cannot read valid JSON from {path.name}: {exc}") from exc
    if not isinstance(value, dict):
        raise EditorError(f"{path.name} must contain a JSON object.")
    return value


def app_entity_ranges() -> dict[int, list[tuple[int, int]]]:
    """Read the explicit entity_id => stage ranges from app.py's fallback table."""
    result: dict[int, list[tuple[int, int]]] = {}
    try:
        source = APP_FILE.read_text(encoding="utf-8")
    except OSError:
        return result

    for line in source.splitlines():
        stage_match = STAGE_RE.search(line)
        if not stage_match:
            continue
        stage = int(stage_match.group(1))
        for low, high in RANGE_RE.findall(line):
            start, end = int(low), int(high)
            if start <= end:
                result.setdefault(stage, []).append((start, end))

    for stage, ranges in list(result.items()):
        result[stage] = list(dict.fromkeys(ranges))
    return result


def map_dimensions() -> dict[int, dict[str, int]]:
    """Parse transitable.bin: count, then stage/width/height + a walk bitmap."""
    dimensions: dict[int, dict[str, int]] = {}
    try:
        raw = TRANSITABLE.read_bytes()
        if len(raw) < 4:
            return dimensions
        count = struct.unpack_from("<I", raw, 0)[0]
        offset = 4
        for _ in range(count):
            if offset + 6 > len(raw):
                break
            stage, width, height = struct.unpack_from("<HHH", raw, offset)
            offset += 6
            bitmap_size = (width * height + 7) // 8
            if offset + bitmap_size > len(raw):
                break
            dimensions[int(stage)] = {"width": int(width), "height": int(height)}
            offset += bitmap_size
    except FileNotFoundError:
        LOG.warning("transitable.bin is missing; tile bounds will be unavailable.")
    except (OSError, struct.error):
        LOG.exception("Could not read transitable.bin.")
    return dimensions


def compress_ids(values: list[int]) -> list[list[int]]:
    if not values:
        return []
    ordered = sorted(set(values))
    result: list[list[int]] = []
    start = previous = ordered[0]
    for value in ordered[1:]:
        if value == previous + 1:
            previous = value
        else:
            result.append([start, previous])
            start = previous = value
    result.append([start, previous])
    return result


def free_ranges(start: int, end: int, blocked: set[int]) -> list[list[int]]:
    result: list[list[int]] = []
    run_start: int | None = None
    previous = start - 1
    for value in range(start, end + 1):
        if value in blocked:
            if run_start is not None:
                result.append([run_start, previous])
                run_start = None
            previous = value
        else:
            if run_start is None:
                run_start = value
            previous = value
    if run_start is not None:
        result.append([run_start, end])
    return result


def build_map_index() -> tuple[list[dict[str, Any]], set[int]]:
    """List every JSON map template, its ID allocation, used/free IDs and bounds."""
    if not PLANTILLAS.is_dir():
        raise EditorError(f"Map template directory not found: {PLANTILLAS}")

    maps: list[dict[str, Any]] = []
    all_used: set[int] = set()

    for path in sorted(PLANTILLAS.glob("*.json"), key=lambda item: item.name.casefold()):
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        if not isinstance(data, dict) or not isinstance(data.get("spawns"), list):
            continue
        try:
            stage = int(data["stage"])
        except (KeyError, TypeError, ValueError):
            continue

        npc_count = 0
        for spawn in data["spawns"]:
            if not isinstance(spawn, dict):
                continue
            try:
                entity_id = int(spawn.get("entity_id"))
            except (TypeError, ValueError):
                continue
            all_used.add(entity_id)
            if not spawn.get("monstruo", False):
                npc_count += 1

        maps.append({
            "file": path.name,
            "name": path.stem.replace("_", " ").title(),
            "stage": stage,
            "spawn_count": len(data["spawns"]),
            "npc_count": npc_count,
        })

    explicit = app_entity_ranges()
    dimensions = map_dimensions()
    ranges_by_stage: dict[int, list[tuple[int, int]]] = {}
    source_by_stage: dict[int, str] = {}

    for item in maps:
        stage = item["stage"]
        if stage in ranges_by_stage:
            continue
        if explicit.get(stage):
            ranges_by_stage[stage] = explicit[stage]
            source_by_stage[stage] = "server/app.py"
        else:
            start = FALLBACK_BASE + stage * FALLBACK_WIDTH
            ranges_by_stage[stage] = [(start, start + FALLBACK_WIDTH - 1)]
            source_by_stage[stage] = "editor-managed stage block"

    result: list[dict[str, Any]] = []
    for item in maps:
        stage = item["stage"]
        ranges_info = []
        next_free = None

        for start, end in ranges_by_stage[stage]:
            occupied = sorted(value for value in all_used if start <= value <= end)
            blocked = set(occupied)

            # Never offer a number inside another stage's allocated interval,
            # even if that other interval currently has no spawn using it.
            for other_stage, other_ranges in ranges_by_stage.items():
                if other_stage == stage:
                    continue
                for other_start, other_end in other_ranges:
                    lo, hi = max(start, other_start), min(end, other_end)
                    if lo <= hi:
                        blocked.update(range(lo, hi + 1))

            available = free_ranges(start, end, blocked)
            available_count = sum(right - left + 1 for left, right in available)
            if next_free is None and available:
                next_free = available[0][0]

            ranges_info.append({
                "start": start,
                "end": end,
                "used": compress_ids(occupied),
                "used_count": len(occupied),
                "free": available,
                "free_count": available_count,
            })

        item["ranges"] = ranges_info
        item["range_source"] = source_by_stage[stage]
        item["next_free"] = next_free
        item["bounds"] = dimensions.get(stage)
        result.append(item)

    return result, all_used


def pak_rank(path: Path) -> int:
    pak = path.parents[2].name.casefold()
    if pak == "data1":
        return -1
    if pak == "update":
        return 0
    match = re.fullmatch(r"update(\d+)", pak)
    return int(match.group(1)) if match else -2


def npc_catalog() -> dict[int, dict[str, Any]]:
    """Load canonical NPC IDs, names and sprite IDs from extracted npc.xml files."""
    extracted = ROOT / "extracted_paks"
    catalog: dict[int, dict[str, Any]] = {}
    if not extracted.is_dir():
        return catalog

    for path in sorted(extracted.glob("*/setting/eng/npc.xml"), key=pak_rank):
        try:
            source = path.read_text(encoding="utf-8-sig", errors="replace")
        except OSError:
            continue
        for match in NPC_TAG_RE.finditer(source):
            tag = match.group(0)
            id_match = re.search(r'編號="(\d+)"', tag)
            name_match = re.search(r'名稱="([^"]*)"', tag)
            sprite_match = re.search(r'圖號="(\d+)"', tag)
            if not id_match or not name_match:
                continue
            npc_id = int(id_match.group(1))
            catalog[npc_id] = {
                "id": npc_id,
                "name": html.unescape(name_match.group(1)),
                "sprite": int(sprite_match.group(1)) if sprite_match else 0,
            }
    return catalog


def message_catalog() -> tuple[dict[int, str], bool]:
    """Read the client's msg.xml strings. Text itself is never sent by the server."""
    extracted = ROOT / "extracted_paks"
    files = sorted(extracted.glob("*/setting/eng/msg.xml"), key=pak_rank)
    messages: dict[int, str] = {}
    for path in files:
        try:
            source = path.read_text(encoding="utf-8-sig", errors="replace")
        except OSError:
            continue
        for match in MSG_TAG_RE.finditer(source):
            messages[int(match.group(1))] = html.unescape(match.group(2))
    return messages, bool(files)


def portrait_for_sprite(sprite: int) -> int:
    if 40200 <= sprite < 41000:
        return 1000 + sprite - 40200
    if 40000 <= sprite < 50000:
        return sprite - 40000
    return sprite


def as_int(value: Any, label: str, low: int, high: int) -> int:
    if value is None or isinstance(value, bool):
        raise EditorError(f"{label} must be an integer.")
    try:
        number = int(value)
    except (ValueError, TypeError, OverflowError) as exc:
        raise EditorError(f"{label} must be an integer.") from exc
    if isinstance(value, float) and value != number:
        raise EditorError(f"{label} must be a whole number.")
    if not low <= number <= high:
        raise EditorError(f"{label} must be between {low} and {high}.")
    return number


def clean_text(value: Any, label: str, max_length: int) -> str:
    if not isinstance(value, str):
        raise EditorError(f"{label} is required.")
    result = value.strip()
    if not result:
        raise EditorError(f"{label} is required.")
    if len(result) > max_length:
        raise EditorError(f"{label} must be {max_length} characters or fewer.")
    if any(ord(char) < 32 for char in result):
        raise EditorError(f"{label} contains a control character.")
    return result


def locate_map(map_file: Any, maps: list[dict[str, Any]]) -> tuple[dict[str, Any], Path]:
    if not isinstance(map_file, str) or Path(map_file).name != map_file:
        raise EditorError("Choose a valid map template.")
    record = next((item for item in maps if item["file"] == map_file), None)
    if record is None:
        raise EditorError("The selected file is not a map plantilla with stage and spawns.")
    path = PLANTILLAS / map_file
    if path.resolve().parent != PLANTILLAS.resolve():
        raise EditorError("Invalid map path.")
    return record, path


def id_is_free(entity_id: int, record: dict[str, Any]) -> bool:
    return any(
        left <= entity_id <= right
        for item in record["ranges"]
        for left, right in item["free"]
    )


def validate_npc(
    raw: Any,
    record: dict[str, Any],
    used_ids: set[int],
    catalog: dict[int, dict[str, Any]],
) -> tuple[dict[str, Any], list[str]]:
    if not isinstance(raw, dict):
        raise EditorError("NPC data must be a JSON object.")

    entity_id = as_int(raw.get("entity_id"), "entity_id", 1, 0xFFFFFFFF)
    matching_range = next(
        (item for item in record["ranges"]
         if item["start"] <= entity_id <= item["end"]),
        None,
    )
    if matching_range is None:
        allowed = ", ".join(
            f'{item["start"]}..{item["end"]}' for item in record["ranges"]
        )
        raise EditorError(
            f"entity_id {entity_id} is outside {record['name']}'s assigned range(s): {allowed}."
        )
    if not id_is_free(entity_id, record):
        if entity_id in used_ids:
            raise DuplicateError(f"entity_id {entity_id} is already used by a spawn.")
        raise EditorError(
            f"entity_id {entity_id} is reserved for another map or is not currently free."
        )

    short_name = clean_text(raw.get("nombre"), "nombre", 16)
    try:
        short_name.encode("ascii")
    except UnicodeEncodeError as exc:
        raise EditorError("nombre must contain ASCII characters only (maximum 16).") from exc

    full_name = clean_text(raw.get("nombre_completo"), "nombre_completo", 128)
    npc_type = as_int(raw.get("npc_type"), "npc_type (canonical npc.xml ID)", 1, 65535)
    sprite = as_int(raw.get("sprite"), "sprite", 0, 65535)
    klass = as_int(raw.get("klass"), "klass", 1, 65535)
    if klass not in KLASS_CHOICES:
        raise EditorError("klass must be 199 (talkable NPC), 200 (portal/totem), or 400 (sign).")

    tile = raw.get("tile")
    if not isinstance(tile, (list, tuple)) or len(tile) != 2:
        raise EditorError("tile must contain exactly two coordinates: [x, y].")
    x = as_int(tile[0], "tile x", 0, 65535)
    y = as_int(tile[1], "tile y", 0, 65535)
    bounds = record.get("bounds")
    warnings: list[str] = []
    if bounds:
        if x >= bounds["width"] or y >= bounds["height"]:
            raise EditorError(
                f"Tile [{x}, {y}] is outside measured map bounds "
                f"(x 0..{bounds['width'] - 1}, y 0..{bounds['height'] - 1})."
            )
    else:
        warnings.append(
            "No dimensions for this stage were found in transitable.bin. "
            "Only non-negative tile coordinates can be checked."
        )

    direction = as_int(raw.get("direccion"), "direccion", 0, 7)
    if catalog:
        canonical = catalog.get(npc_type)
        if canonical is None:
            raise EditorError(
                f"npc_type {npc_type} was not found in extracted npc.xml. "
                "Enter the real npc.xml ID, not digits from the sprite."
            )
        if canonical["name"] != full_name:
            raise EditorError(
                f"npc_type {npc_type} is {canonical['name']!r} in npc.xml, not {full_name!r}."
            )
        if canonical["sprite"] and canonical["sprite"] != sprite:
            raise EditorError(
                f"npc_type {npc_type} uses sprite {canonical['sprite']} in npc.xml, not {sprite}."
            )
    else:
        warnings.append(
            "npc.xml was not found in extracted_paks; npc_type, canonical name and sprite "
            "could not be cross-checked. Verify them before using this NPC."
        )

    if matching_range["start"] >= FALLBACK_BASE:
        warnings.append(
            "This map has no explicit entity_id range in app.py. The editor-managed "
            "stage block is used; misiones.stage_de_entidad() resolves its stage from spawns."
        )

    npc = {
        "entity_id": entity_id,
        "nombre": short_name,
        "nombre_completo": full_name,
        "npc_type": npc_type,
        "sprite": sprite,
        "klass": klass,
        "monstruo": False,
        "tile": [x, y],
        "direccion": direction,
        "visible": 1,
    }
    return npc, warnings


def validate_idle_dialogue(
    raw: Any,
    npc: dict[str, Any],
    current_npcs: dict[str, Any],
    replace_existing: bool,
) -> tuple[str, dict[str, Any]] | None:
    if raw is None:
        return None
    if not isinstance(raw, dict):
        raise EditorError("Idle dialogue must be an object.")
    if npc["klass"] != 199:
        raise EditorError("Idle dialogue can only be attached to a talkable NPC (klass 199).")

    msgid = as_int(raw.get("msgid"), "idle dialogue msgid", 1, 0xFFFFFFFF)
    text = clean_text(raw.get("texto"), "idle dialogue text", 2000)
    canonical_name = npc["nombre_completo"]

    existing_key = next(
        (key for key in current_npcs if key.casefold() == canonical_name.casefold()),
        None,
    )
    if existing_key is not None and not replace_existing:
        raise DuplicateError(
            f"dialogos_npc.json already has an entry for {existing_key!r}. "
            "Enable replace existing idle dialogue to overwrite it."
        )

    messages, available = message_catalog()
    if available:
        if msgid not in messages:
            raise EditorError(
                f"msgid {msgid} was not found in extracted msg.xml. The client displays "
                "dialogue by msgid; choose a string that already exists in the client."
            )
        if text != messages[msgid]:
            raise EditorError(
                "Idle dialogue text does not match this msgid in msg.xml. "
                "The actual in-game text comes from the client's msg.xml."
            )
        text = messages[msgid]

    portrait = portrait_for_sprite(npc["sprite"])
    if not 0 <= portrait <= 65535:
        raise EditorError("Portrait value derived from sprite is outside the 16-bit range.")

    # dialogos_npc.json stores the nine-byte 0x0012 body, without the opcode.
    body_hex = struct.pack("<IHBBB", msgid, portrait, 0, 0, 0).hex()
    return existing_key or canonical_name, {
        "msgid": msgid,
        "texto": text,
        "val": portrait,
        "hex": body_hex,
    }


def backup_file(path: Path, stamp: str) -> Path:
    BACKUP_DIR.mkdir(parents=True, exist_ok=True)
    backup = BACKUP_DIR / f"{path.name}.{stamp}.bak"
    shutil.copy2(path, backup)
    return backup


def atomic_write(path: Path, content: bytes) -> None:
    temporary: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="wb", prefix=path.name + ".", suffix=".tmp",
            dir=path.parent, delete=False
        ) as handle:
            temporary = Path(handle.name)
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
        temporary = None
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def create_npc(request: Any) -> dict[str, Any]:
    if not isinstance(request, dict):
        raise EditorError("Request body must be a JSON object.")

    with WRITE_LOCK:
        maps, used_ids = build_map_index()
        record, map_path = locate_map(request.get("map_file"), maps)
        catalog = npc_catalog()
        npc, warnings = validate_npc(request.get("npc"), record, used_ids, catalog)
        warnings.append(
            "Restart the Angels Online game server before testing this NPC. "
            "Spawn, canonical-name, quest and idle-dialogue indexes are cached at runtime."
        )

        targets: list[tuple[Path, bytes]] = []
        current_map = read_json(map_path)
        if int(current_map.get("stage", -1)) != record["stage"]:
            raise EditorError("Map stage changed while the editor was open; reload and try again.")
        spawns = current_map.get("spawns")
        if not isinstance(spawns, list):
            raise EditorError(f"{map_path.name} no longer contains a spawns array.")
        for spawn in spawns:
            if not isinstance(spawn, dict):
                continue
            try:
                existing_id = int(spawn.get("entity_id", -1))
            except (TypeError, ValueError):
                continue
            if existing_id == npc["entity_id"]:
                raise DuplicateError(f"entity_id {npc['entity_id']} is already in {map_path.name}.")
        spawns.append(npc)
        targets.append((map_path, (json.dumps(current_map, ensure_ascii=False, indent=2) + "\n").encode("utf-8")))

        idle_raw = request.get("idle_dialogue")
        dialogue_written = False
        if idle_raw is not None:
            dialogue_root = read_json(DIALOGOS_FILE)
            dialogue_npcs = dialogue_root.get("npcs")
            if not isinstance(dialogue_npcs, dict):
                raise EditorError("dialogos_npc.json must contain an 'npcs' object.")
            entry = validate_idle_dialogue(
                idle_raw, npc, dialogue_npcs,
                bool(request.get("replace_idle_dialogue", False)),
            )
            if entry:
                key, value = entry
                dialogue_npcs[key] = value
                targets.append((
                    DIALOGOS_FILE,
                    (json.dumps(dialogue_root, ensure_ascii=False, indent=2) + "\n").encode("utf-8"),
                ))
                dialogue_written = True
                if not message_catalog()[1]:
                    warnings.append(
                        "msg.xml was unavailable: the idle dialogue metadata was saved, "
                        "but confirm that this msgid exists in the installed client."
                    )

        stamp = dt.datetime.now().strftime("%Y%m%d_%H%M%S_%f")
        backups: list[tuple[Path, Path]] = []
        try:
            for path, _ in targets:
                backups.append((path, backup_file(path, stamp)))
            for path, content in targets:
                atomic_write(path, content)
        except Exception:
            for original, backup in reversed(backups):
                try:
                    shutil.copy2(backup, original)
                except OSError:
                    LOG.exception("Rollback failed for %s using %s", original, backup)
            raise

        return {
            "ok": True,
            "message": f"Added {npc['nombre_completo']} to {map_path.name}.",
            "map_file": map_path.name,
            "stage": record["stage"],
            "npc": npc,
            "idle_dialogue_written": dialogue_written,
            "backups": [str(path.relative_to(ROOT)) for _, path in backups],
            "warnings": warnings,
        }


def send_json(handler: BaseHTTPRequestHandler, status: int, data: Any) -> None:
    body = (json.dumps(data, ensure_ascii=False) + "\n").encode("utf-8")
    handler.send_response(status)
    handler.send_header("Content-Type", "application/json; charset=utf-8")
    handler.send_header("Content-Length", str(len(body)))
    handler.send_header("Cache-Control", "no-store")
    handler.send_header("X-Content-Type-Options", "nosniff")
    handler.end_headers()
    handler.wfile.write(body)


class Handler(BaseHTTPRequestHandler):
    server_version = "AngelsOnlineNPCEditor/1.0"

    def log_message(self, fmt: str, *args: Any) -> None:
        LOG.info("%s - %s", self.address_string(), fmt % args)

    def send_page(self) -> None:
        try:
            body = HTML_FILE.read_bytes()
        except OSError as exc:
            send_json(self, 500, {"ok": False, "error": f"Cannot read npc_editor.html: {exc}"})
            return
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header(
            "Content-Security-Policy",
            "default-src 'self'; connect-src 'self'; img-src 'self' data:; "
            "style-src 'self' 'unsafe-inline'; script-src 'self' 'unsafe-inline'; "
            "base-uri 'none'; form-action 'self'; frame-ancestors 'none'"
        )
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self) -> None:  # noqa: N802
        parsed = urllib.parse.urlparse(self.path)
        if parsed.path in ("/", "/npc_editor.html"):
            self.send_page()
            return

        if parsed.path == "/api/maps":
            try:
                maps, _ = build_map_index()
                dialogues = read_json(DIALOGOS_FILE).get("npcs", {})
                send_json(self, 200, {
                    "ok": True,
                    "maps": maps,
                    "npc_xml_available": bool(npc_catalog()),
                    "message_xml_available": message_catalog()[1],
                    "idle_dialogue_names": list(dialogues) if isinstance(dialogues, dict) else [],
                })
            except Exception as exc:
                LOG.exception("Map listing failed")
                send_json(self, 500, {"ok": False, "error": str(exc)})
            return

        if parsed.path == "/api/npcs":
            query = urllib.parse.parse_qs(parsed.query).get("q", [""])[0].strip()
            catalog = npc_catalog()
            if not catalog:
                send_json(self, 200, {"ok": True, "available": False, "results": []})
                return
            folded = query.casefold()
            results = [
                item for item in catalog.values()
                if folded and (folded in item["name"].casefold() or str(item["id"]).startswith(query))
            ]
            results.sort(key=lambda item: (
                0 if str(item["id"]) == query else 1,
                item["name"].casefold(),
            ))
            send_json(self, 200, {"ok": True, "available": True, "results": results[:35]})
            return

        if parsed.path == "/api/message":
            raw_id = urllib.parse.parse_qs(parsed.query).get("id", [""])[0].strip()
            try:
                msgid = int(raw_id)
            except ValueError:
                send_json(self, 400, {"ok": False, "error": "Supply a numeric message ID."})
                return
            messages, available = message_catalog()
            send_json(self, 200, {
                "ok": True, "available": available,
                "found": msgid in messages, "msgid": msgid,
                "texto": messages.get(msgid),
            })
            return

        send_json(self, 404, {"ok": False, "error": "Not found."})

    def do_POST(self) -> None:  # noqa: N802
        if urllib.parse.urlparse(self.path).path != "/api/npc":
            send_json(self, 404, {"ok": False, "error": "Not found."})
            return

        origin = self.headers.get("Origin")
        if origin:
            allowed = {
                f"http://127.0.0.1:{self.server.server_port}",
                f"http://localhost:{self.server.server_port}",
            }
            if origin not in allowed:
                send_json(self, 403, {"ok": False, "error": "Cross-origin requests are not allowed."})
                return

        if not self.headers.get("Content-Type", "").lower().startswith("application/json"):
            send_json(self, 415, {"ok": False, "error": "Content-Type must be application/json."})
            return
        try:
            length = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            length = 0
        if length <= 0 or length > MAX_BODY:
            send_json(self, 413, {"ok": False, "error": f"Request body must be 1..{MAX_BODY} bytes."})
            return

        try:
            request = json.loads(self.rfile.read(length).decode("utf-8"))
            result = create_npc(request)
        except DuplicateError as exc:
            send_json(self, 409, {"ok": False, "error": str(exc)})
        except EditorError as exc:
            send_json(self, 400, {"ok": False, "error": str(exc)})
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            send_json(self, 400, {"ok": False, "error": f"Invalid JSON: {exc}"})
        except Exception as exc:
            LOG.exception("NPC creation failed")
            send_json(self, 500, {"ok": False, "error": f"Unexpected server error: {exc}"})
        else:
            send_json(self, 201, result)


def main() -> int:
    parser = argparse.ArgumentParser(description="Local web editor for Angels Online NPC spawns.")
    parser.add_argument("--host", default="127.0.0.1", help="Defaults to localhost only.")
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument("--open", action="store_true", help="Open the editor in your browser.")
    args = parser.parse_args()

    if not PLANTILLAS.is_dir():
        parser.error(f"server/plantillas not found under {ROOT}")
    if not HTML_FILE.is_file():
        parser.error(f"tools/npc_editor.html not found under {ROOT}")
    if not 1 <= args.port <= 65535:
        parser.error("--port must be between 1 and 65535")

    logging.basicConfig(level=logging.INFO, format="%(asctime)s [npc-editor] %(levelname)s: %(message)s")
    try:
        server = ThreadingHTTPServer((args.host, args.port), Handler)
    except OSError as exc:
        parser.error(f"Cannot listen on {args.host}:{args.port}: {exc}")

    url = f"http://{args.host}:{args.port}/"
    print(f"Angels Online NPC Editor: {url}")
    print("Keep this window open while using the editor. Press Ctrl+C to stop.")
    print("The editor binds to localhost by default; it is not exposed to your LAN.")
    if args.open:
        webbrowser.open(url)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nNPC Editor stopped.")
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
