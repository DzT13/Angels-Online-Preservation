"""Dual, non-simultaneous Combat / Profession job profiles.

A character always has one active profile. The inactive profile is stored as
JSON data on the character; skill XP remains in the shared bank.
"""
from __future__ import annotations

import logging
import struct
import time

log = logging.getLogger("jobs")

# Keep the job/branch policy in one mapping so server rules can be tuned
# without changing the swap implementation. Combat includes weapon, magic and
# support branches; Profession contains all production/gathering branches.
JOB_CONFIG = {
    "combat": {
        "label": "Combat Job",
        "branches": frozenset((
            9, 10, 11, 14, 17, 32,       # melee / weapon
            1, 2, 3, 4,                 # magic
            5, 6, 7, 8, 12, 13, 15, 16,
            18, 19, 33, 34, 35, 36,     # combat support
        )),
        # Extra level slots stay inside the Combat profile.
        "fill_order": (5, 6, 7, 8, 12, 13, 15, 16, 18, 19, 33, 34, 35, 36),
    },
    "profession": {
        "label": "Profession Job",
        "branches": frozenset(range(20, 32)),
        # Preserve skills.RAMAS_RELLENO order (20,21,22,23,31,30,...).
        "fill_order": (20, 21, 22, 23, 31, 30, 29, 28, 27, 26, 25, 24),
    },
}

JOB_SENTINEL = 0xFFFF
JOB_WIRE_IDS = {"combat": 1, "profession": 2}
COMBAT_GRACE_SECONDS = 4.0


def normalizar_job(job):
    value = str(job or "").strip().lower()
    aliases = {
        "c": "combat", "battle": "combat", "combat": "combat",
        "p": "profession", "prof": "profession",
        "profession": "profession", "production": "profession",
    }
    return aliases.get(value)


def rama_permitida(job, skill_id):
    """Whether a skill branch belongs to the currently active job."""
    normalized = normalizar_job(job)
    try:
        sid = int(skill_id)
    except (TypeError, ValueError):
        return False
    return bool(normalized and sid in JOB_CONFIG[normalized]["branches"])


def orden_relleno(job_activo):
    """Branch order used to fill newly opened slots for the active job."""
    job = normalizar_job(job_activo) or "profession"
    return tuple(JOB_CONFIG[job]["fill_order"])


def _normalizar_fila(fila):
    try:
        if isinstance(fila, (list, tuple)):
            if not fila:
                return None
            sid = int(fila[0])
            nivel = int(fila[1]) if len(fila) > 1 else 1
            exp = int(fila[2]) if len(fila) > 2 else 0
        else:
            sid, nivel, exp = int(fila), 1, 0
    except (TypeError, ValueError, OverflowError):
        return None
    if not (1 <= sid <= 36):
        return None
    return sid, max(1, nivel), max(0, exp)


def _normalizar_hechizos(spells):
    result = set()
    for spell in spells or ():
        try:
            mid = int(spell)
        except (TypeError, ValueError):
            continue
        if mid > 0:
            result.add(mid)
    return sorted(result)


def _snapshot_actual(p, job, skills):
    allowed = JOB_CONFIG[job]["branches"]
    rows = []
    # Legacy characters at levels 301+ may have profession filler branches
    # in their old single profile. Keep their XP in the shared bank, but do
    # not carry those branches into the Combat profile.
    banco = getattr(p, "banco_habilidades", None)
    if not isinstance(banco, dict):
        banco = {}
        p.banco_habilidades = banco
    raw_rows = getattr(p, "habilidades", None) or []
    for raw in raw_rows:
        row = _normalizar_fila(raw)
        if row is None:
            continue
        sid, nivel, exp = row
        if sid in allowed:
            rows.append(row)
        else:
            banco[sid] = [nivel, exp]
    if not rows:
        return None
    class_id = int(getattr(p, "class_id", 0) or 0)
    if len(rows) != len(raw_rows):
        class_id = int(skills.calcular_class_id([r[0] for r in rows]))
    return {
        "habilidades": [list(r) for r in rows],
        "class_id": class_id,
        "hechizos": _normalizar_hechizos(
            getattr(p, "hechizos_aprendidos", None)),
    }


def _crear_perfil_profesion(p, skills):
    # Use the project's existing filler sequence when available; the order
    # is also recorded in JOB_CONFIG so it is explicit and tunable here.
    order = tuple(getattr(
        skills, "RAMAS_RELLENO", JOB_CONFIG["profession"]["fill_order"]))
    order = tuple(sid for sid in order
                  if sid in JOB_CONFIG["profession"]["branches"])
    slots = max(0, int(skills.ranuras_de_habilidad(
        getattr(p, "nivel", 1) or 1)))
    banco = getattr(p, "banco_habilidades", None) or {}
    rows = []
    for sid in order:
        if len(rows) >= slots:
            break
        value = banco.get(sid, banco.get(str(sid), (1, 0)))
        if isinstance(value, (list, tuple)):
            nivel = int(value[0]) if value else 1
            exp = int(value[1]) if len(value) > 1 else 0
        else:
            nivel, exp = int(value or 1), 0
        rows.append((sid, max(1, nivel), max(0, exp)))
    if not rows:
        return None
    return {
        "habilidades": [list(r) for r in rows],
        "class_id": int(skills.calcular_class_id([r[0] for r in rows])),
        "hechizos": [],
    }


def _cargar_perfil(p, job, skills):
    perfiles = getattr(p, "job_perfiles", None)
    perfil = perfiles.get(job) if isinstance(perfiles, dict) else None
    if not isinstance(perfil, dict) or not perfil.get("habilidades"):
        if job != "profession":
            return None, "Combat profile is not available yet. Switch back after saving it."
        perfil = _crear_perfil_profesion(p, skills)
        if perfil is None:
            return None, "Could not create a default Profession profile for this character."
    raw_rows = perfil.get("habilidades") or []
    rows = []
    allowed = JOB_CONFIG[job]["branches"]
    for raw in raw_rows:
        row = _normalizar_fila(raw)
        if row is None or row[0] not in allowed:
            return None, f"The saved {JOB_CONFIG[job]['label']} profile contains an invalid branch."
        rows.append(row)
    if not rows:
        return None, f"The {JOB_CONFIG[job]['label']} profile is empty."
    return {
        "habilidades": [list(r) for r in rows],
        "class_id": int(perfil.get("class_id", 0) or 0),
        "hechizos": _normalizar_hechizos(perfil.get("hechizos")),
    }, ""


def en_combate(ses, p, ahora=None):
    """Block swapping during active combat and for four seconds after an attack."""
    ahora = time.time() if ahora is None else float(ahora)
    try:
        ultimo = float(getattr(ses, "ultimo_combate", 0) or 0)
    except (TypeError, ValueError):
        ultimo = 0
    if ultimo > 0 and (ahora - ultimo) < COMBAT_GRACE_SECONDS:
        return True
    entity_id = getattr(p, "entity_id", None)
    if entity_id is not None:
        for monstruo in (getattr(ses, "monstruos", None) or {}).values():
            if (getattr(monstruo, "en_combate_con", None) == entity_id
                    and getattr(monstruo, "vivo", True)):
                return True
    return False


def sync_active_profile(p, skills_module=None):
    """Refresh the in-memory active profile after a level-up slot is filled."""
    if skills_module is None:
        import skills as skills_module
    job = normalizar_job(getattr(p, "job_activo", "combat")) or "combat"
    perfil = _snapshot_actual(p, job, skills_module)
    if perfil is None:
        return False
    perfiles = getattr(p, "job_perfiles", None)
    if not isinstance(perfiles, dict):
        perfiles = {}
        p.job_perfiles = perfiles
    perfiles[job] = perfil
    return True


def swap_job(ses, p, destino, stats_builder=None):
    """Switch a character to the other job and send the /rama-equivalent refresh.

    Returns (success, user-facing message). The caller is responsible for
    displaying an error; successful swaps send their own packets.
    """
    import skills
    import clases
    import cuentas

    destino = normalizar_job(destino)
    if destino is None:
        return False, "Usage: /job combat | /job profession"
    actual = normalizar_job(getattr(p, "job_activo", "combat")) or "combat"
    if actual == destino:
        return False, f"{JOB_CONFIG[destino]['label']} is already active."
    if en_combate(ses, p):
        return False, "You cannot change jobs while in combat. Leave combat and try again."

    if not isinstance(getattr(p, "job_perfiles", None), dict):
        p.job_perfiles = {}
    perfil_actual = _snapshot_actual(p, actual, skills)
    if perfil_actual is None:
        return False, f"Cannot save the current {JOB_CONFIG[actual]['label']} profile because it has no valid branches."

    perfil_destino, error = _cargar_perfil(p, destino, skills)
    if perfil_destino is None:
        return False, error

    p.job_perfiles[actual] = perfil_actual
    p.job_perfiles[destino] = perfil_destino
    p.habilidades = [tuple(row) for row in perfil_destino["habilidades"]]
    p.class_id = int(skills.calcular_class_id(
        [row[0] for row in p.habilidades]))
    p.job_activo = destino
    p.hechizos_aprendidos = set(perfil_destino["hechizos"])
    p.job_perfiles[destino] = {
        "habilidades": [list(row) for row in p.habilidades],
        "class_id": p.class_id,
        "hechizos": sorted(p.hechizos_aprendidos),
    }

    if stats_builder is None:
        from app import _stats_ses as stats_builder

    salida = [
        clases.aviso(JOB_CONFIG[destino]["label"], tipo=7, msg_id=424),
        stats_builder(ses),
        clases.arbol(p.habilidades, banco=p.banco_habilidades),
    ]

    # Send the active branch's initial spells (with their names/notices),
    # then the extra spells learned through scrolls for this job only.
    hechizos_iniciales = skills.hechizos_iniciales_de(
        [row[0] for row in p.habilidades])
    vistos = set()
    for mid, nombre in hechizos_iniciales:
        mid = int(mid)
        if mid in vistos:
            continue
        vistos.add(mid)
        salida.append(
            struct.pack("<HIB", 0x001D, p.entity_id, 1)
            + struct.pack("<BII", clases.KIND_HECHIZO, mid, 1)
        )
        salida.append(clases.aviso(
            nombre, tipo=7, msg_id=clases.MSG_HECHIZO))
    extras = sorted(set(p.hechizos_aprendidos) - vistos)
    if extras:
        salida.extend(clases.otorgar_hechizos(p.entity_id, extras))

    ses.enviar(*salida)

    if getattr(ses, "usuario", None):
        cuentas.guardar_habilidades(ses.usuario, p.char_id, p.habilidades)
        cuentas.guardar_clase(ses.usuario, p.char_id, p.class_id)
        cuentas.guardar_banco_habilidades(
            ses.usuario, p.char_id, p.banco_habilidades)
        cuentas.guardar_job_perfiles(
            ses.usuario, p.char_id, p.job_activo, p.job_perfiles)
        cuentas.guardar_hechizos(
            ses.usuario, p.char_id, sorted(p.hechizos_aprendidos))

    log.info("[%s] job swap %s -> %s (%d branches, class %d)",
             getattr(ses, "addr", "?"), actual, destino,
             len(p.habilidades), p.class_id)
    return True, f"Switched to {JOB_CONFIG[destino]['label']}."
