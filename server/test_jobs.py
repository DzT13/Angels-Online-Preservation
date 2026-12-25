"""Focused tests for dual-job profile seeding and round-trip swaps.

Run from the repository root with:
    python -m unittest server.test_jobs
"""
import sys
import types
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
import jobs


class DualJobTests(unittest.TestCase):
    def setUp(self):
        self.sent = []
        self.saved = []
        self.fake_skills = types.SimpleNamespace(
            RAMAS_RELLENO=(20, 21, 22, 23, 31, 30, 29, 28, 27, 26, 25, 24),
            ranuras_de_habilidad=lambda level: 6 + (1 if level >= 301 else 0),
            calcular_class_id=lambda ids: 7 if set(ids) & jobs.JOB_CONFIG["combat"]["branches"] else 0,
            hechizos_iniciales_de=lambda ids: (
                [(601, "Slicing Hit I")] if 9 in set(ids) else []
            ),
        )
        self.fake_clases = types.SimpleNamespace(
            KIND_HECHIZO=9,
            MSG_HECHIZO=425,
            aviso=lambda *args, **kwargs: b"notice",
            arbol=lambda *args, **kwargs: b"tree",
            otorgar_hechizos=lambda entity, ids: [b"learned-spells"] if ids else [],
        )
        self.fake_cuentas = types.SimpleNamespace(
            guardar_habilidades=lambda *args: self.saved.append("skills"),
            guardar_clase=lambda *args: self.saved.append("class"),
            guardar_banco_habilidades=lambda *args: self.saved.append("bank"),
            guardar_job_perfiles=lambda *args: self.saved.append("profiles"),
            guardar_hechizos=lambda *args: self.saved.append("spells"),
        )
        self.player = types.SimpleNamespace(
            entity_id=1234,
            char_id=77,
            nivel=301,
            job_activo="combat",
            job_perfiles={},
            habilidades=[
                (9, 2, 120), (12, 3, 40), (13, 1, 0),
                (15, 2, 10), (16, 1, 0), (33, 1, 0),
            ],
            class_id=7,
            banco_habilidades={20: [4, 77]},
            hechizos_aprendidos={9900},
        )
        self.session = types.SimpleNamespace(
            usuario="test-account",
            addr="unit-test",
            ultimo_combate=0,
            monstruos={},
            enviar=lambda *packets: self.sent.extend(packets),
        )

    def test_branch_ownership_and_job_fillers(self):
        self.assertTrue(jobs.rama_permitida("combat", 9))
        self.assertTrue(jobs.rama_permitida("combat", 36))
        self.assertFalse(jobs.rama_permitida("combat", 20))
        self.assertTrue(jobs.rama_permitida("profession", 20))
        self.assertFalse(jobs.rama_permitida("profession", 9))
        self.assertTrue(all(jobs.rama_permitida("combat", sid)
                            for sid in jobs.orden_relleno("combat")))
        self.assertTrue(all(jobs.rama_permitida("profession", sid)
                            for sid in jobs.orden_relleno("profession")))

    def test_profession_seed_and_combat_round_trip(self):
        with patch.dict(sys.modules, {
            "skills": self.fake_skills,
            "clases": self.fake_clases,
            "cuentas": self.fake_cuentas,
        }):
            ok, message = jobs.swap_job(
                self.session, self.player, "profession",
                stats_builder=lambda ses: b"stats")
            self.assertTrue(ok, message)
            self.assertEqual(self.player.job_activo, "profession")
            self.assertEqual(self.player.habilidades[0], (20, 4, 77))
            self.assertEqual(self.player.class_id, 0)
            self.assertEqual(self.player.hechizos_aprendidos, set())
            self.assertEqual(self.player.banco_habilidades[20], [4, 77])

            self.player.habilidades[0] = (20, 5, 99)
            self.player.hechizos_aprendidos = {8888}
            ok, message = jobs.swap_job(
                self.session, self.player, "combat",
                stats_builder=lambda ses: b"stats")
            self.assertTrue(ok, message)
            self.assertEqual(self.player.job_activo, "combat")
            self.assertEqual(self.player.habilidades[0], (9, 2, 120))
            self.assertEqual(self.player.class_id, 7)
            self.assertEqual(self.player.hechizos_aprendidos, {9900})
            self.assertEqual(
                self.player.job_perfiles["profession"]["habilidades"][0],
                [20, 5, 99])
            self.assertEqual(
                self.player.job_perfiles["profession"]["hechizos"], [8888])
            self.assertEqual(self.saved[-5:], [
                "skills", "class", "bank", "profiles", "spells"])
            self.assertGreaterEqual(len(self.sent), 6)

    def test_swap_is_blocked_during_combat_grace_period(self):
        with patch.dict(sys.modules, {
            "skills": self.fake_skills,
            "clases": self.fake_clases,
            "cuentas": self.fake_cuentas,
        }):
            self.session.ultimo_combate = __import__("time").time()
            ok, message = jobs.swap_job(
                self.session, self.player, "profession",
                stats_builder=lambda ses: b"stats")
            self.assertFalse(ok)
            self.assertIn("combat", message.lower())
            self.assertEqual(self.player.job_activo, "combat")


if __name__ == "__main__":
    unittest.main()
