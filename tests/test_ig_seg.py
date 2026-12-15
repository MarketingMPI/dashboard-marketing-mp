import unittest, painel


class IgSegTests(unittest.TestCase):
    def test_perfil_pelo_nome_da_campanha(self):
        self.assertEqual(painel.ig_seg_user("[B2C] Gabriel - Seguidores IG - Perfil - 01"), "gabriel.meupatrimonio")
        self.assertEqual(painel.ig_seg_user("[B2B] Renan - Seguidores IG - Perfil - 01"), "renanlimacfp")
        self.assertIsNone(painel.ig_seg_user("[REC] [ALC] Aquisição de seguidores"))

    def test_payload_leva_as_campanhas(self):
        seg = {"camps": [{"id": "1", "user": "renanlimacfp", "dias": []}], "erro": None, "atualizado_em": "x"}
        self.assertEqual(painel.ig_payload({}, None, seg)["seg_ads"]["camps"][0]["id"], "1")
        self.assertEqual(painel.ig_payload({}, None)["seg_ads"]["camps"], [])


if __name__ == "__main__":
    unittest.main()
