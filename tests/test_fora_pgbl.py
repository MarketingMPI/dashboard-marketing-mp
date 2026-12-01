import unittest
import painel


class ForaPgblTests(unittest.TestCase):
    """01/12/2026: leads da campanha de PGBL ficam fora do painel B2C (não dá para saber se são MQL)."""
    def test_prefixo_e_etiqueta(self):
        self.assertTrue(painel.fora_b2c("PGBL-ADS | Fulano", ["Digital"]))
        self.assertTrue(painel.fora_b2c("Fulano", ["Digital", "PGBL-2026"]))
        self.assertFalse(painel.fora_b2c("TRD | Fulano", ["Digital"]))
        self.assertFalse(painel.fora_b2c("RCON-LP02 Fulano", ["RCON", "Digital"]))

    def test_campanha_fora_da_midia_b2c(self):
        self.assertIsNone(painel.grupo_midia("[B2C] PGBL 2026 - WhatsApp - 01"))
        self.assertEqual(painel.grupo_midia("[B2C] Triade - Leads - 01"), "trd")
