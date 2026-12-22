import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import painel


class DashboardTests(unittest.TestCase):
    def test_template_placeholders_and_no_plain_data(self):
        t = (ROOT / "template.html").read_text(encoding="utf-8")
        self.assertEqual(t.count("/*__DATA__*/null"), 1)
        self.assertEqual(t.count("/*__RAW__*/null"), 1)
        self.assertNotIn('"leads"', t)
        self.assertIn("Painel Operacional", t)
        self.assertIn("MP_DASH", t)

    def test_origem(self):
        self.assertEqual(painel.origem("TRD | Fulano", ["Digital", "TRIADE"]), "Tríade")
        self.assertEqual(painel.origem("TRD-INT | Fulano", []), "TRD-INT")
        self.assertEqual(painel.origem("DIAG | Fulano", []), "Digital")
        self.assertEqual(painel.origem("Fulano", ["excliente"]), "Ex-cliente")
        self.assertEqual(painel.origem("Fulano", ["ind"]), "Indicação")
        self.assertEqual(painel.origem("Fulano", ["EVFO-07/10/26"]), "Eventos")
        self.assertEqual(painel.origem("Fulano", []), "Outros")

    def test_stage_history_converts_to_brt_and_keeps_only_alpha(self):
        deal = {"add_time": "2026-10-01T12:00:00Z", "stage_id": 346, "status": "lost", "lost_time": "2026-10-05T12:00:00Z"}
        log = [{"k": "stage_id", "o": "150", "n": "345", "t": "2026-10-02 12:00:00"},
               {"k": "stage_id", "o": "345", "n": "346", "t": "2026-10-03 12:00:00"}]
        h = painel.stage_history(deal, log)
        self.assertEqual(h, [[345, "2026-10-02T09:00:00", "2026-10-03T09:00:00"], [346, "2026-10-03T09:00:00", "2026-10-05T09:00:00"]])

    def test_tests_are_excluded(self):
        self.assertTrue(painel.TEST_RX.search("REGISTRO DE TESTE (QA formulario MP360) — pode apagar"))
        self.assertFalse(painel.TEST_RX.search("TRD | Celeste"))


class VeracidadeTests(unittest.TestCase):
    def test_real_entry_formats(self):
        n = lambda c: [{"add_time": "2026-10-01 10:00:00", "content": c}]
        self.assertEqual(painel.real_entry(n("Este lead entrou de verdade em 12/09/2026 às 11:05 (horário")),
                         ["2026-09-12T11:05:00", "Lead recuperado do Meta (nota)"])
        self.assertEqual(painel.real_entry(n("Enviado em: 05/10/2026 01:43"))[0], "2026-10-05T01:43:00")
        self.assertEqual(painel.real_entry(n("Entrada (Meta/form): 09/20/2026 2:07pm"))[0], "2026-09-20T14:07:00")
        self.assertEqual(painel.real_entry(n("Entrada no Meta: 2026-09-16T23:24:21+0000"))[0], "2026-09-16T20:24:21")
        self.assertIsNone(painel.real_entry(n("Planejamento")))

    def test_contact_time_retroactive_uses_due_date(self):
        a = {"done_at": "2024-10-21 13:18:44", "add": "2024-10-21 13:18:44", "due": "2024-07-09", "due_t": None}
        self.assertEqual(painel.contact_time(a), "2024-07-09T12:00:00")
        b = {"done_at": "2026-10-14 15:00:00", "add": "2026-10-10 10:00:00", "due": "2026-10-13", "due_t": None}
        self.assertEqual(painel.contact_time(b), "2026-10-14T12:00:00")

    def test_inicio_contagem_1o_contato_dia_util(self):
        A = lambda add, due: {"add": add, "due": due, "deleted": False}
        f = painel.inicio_contagem
        # sexta 23:36 (BRT), A01 empurrada para segunda -> conta da segunda 8h
        self.assertEqual(f("2026-12-18T23:36:00", [A("2026-12-19 02:36:10", "2026-12-21")]), "2026-12-21T08:00:00")
        # sábado 15:23, A01 na segunda
        self.assertEqual(f("2026-12-19T15:23:00", [A("2026-12-19 18:23:05", "2026-12-21")]), "2026-12-21T08:00:00")
        # dia útil 13:01, A01 no mesmo dia -> a própria entrada
        self.assertIsNone(f("2026-12-21T13:01:00", [A("2026-12-21 16:01:02", "2026-12-21")]))
        # dia útil 00:45 -> 8h do mesmo dia
        self.assertEqual(f("2026-12-22T00:45:00", [A("2026-12-22 03:45:03", "2026-12-22")]), "2026-12-22T08:00:00")
        # 1ª atividade é um retorno marcado longe (não é o empurrão do dia útil) -> entrada
        self.assertIsNone(f("2026-12-21T15:58:00", [A("2026-12-21 19:03:00", "2027-01-13")]))
        # sem atividade -> entrada
        self.assertIsNone(f("2026-12-21T15:58:00", []))
        # lead de fim de semana antigo, sem atividade empurrada -> entrada
        self.assertIsNone(f("2026-10-03T10:00:00", [A("2026-10-03 13:00:00", "2026-10-03")]))
        # dia útil 10h com A01 vencendo no dia seguinte (não é a regra do dia útil) -> entrada
        self.assertIsNone(f("2026-09-15T10:00:00", [A("2026-09-15 13:00:00", "2026-09-16")]))

    def test_dedupe_same_cycle_merges_new_cycle_counts_again(self):
        mk = lambda i, s, e, k: {"id": i, "s": s, "e": e, "ec": e, "ef": "Criação no CRM", "b": 0, "pk": ["x"], "k": k}
        # duplicidade no mesmo ciclo (6 dias) -> um lead só, entrada = a mais antiga
        out = painel.dedupe([mk(1, "lost", "2026-07-21T10:00:00", [["2026-07-21T11:00:00", "call"]]),
                             mk(2, "open", "2026-07-27T10:00:00", [["2026-07-27T12:00:00", "call"]])])
        self.assertEqual(len(out), 1)
        self.assertEqual(out[0]["id"], 2)
        self.assertEqual(out[0]["e"], "2026-07-21T10:00:00")
        self.assertEqual(len(out[0]["k"]), 2)
        self.assertEqual(out[0]["dd"], [1])
        # nova conversão 31 dias depois -> ciclo novo, conta no próprio período e é marcada reincidente
        out = painel.dedupe([mk(1, "lost", "2026-09-12T10:00:00", []), mk(2, "open", "2026-10-13T10:00:00", [])])
        self.assertEqual(sorted(l["e"][:10] for l in out), ["2026-09-12", "2026-10-13"])
        self.assertEqual([l.get("re") for l in out if l["id"] == 2], ["2026-09-12"])
        # ganho nunca some dentro de um negócio aberto recriado depois (caso real 09/11/2026)
        out = painel.dedupe([mk(1, "won", "2026-11-03T12:00:00", []), mk(2, "open", "2026-11-09T10:00:00", [])])
        self.assertEqual((len(out), out[0]["id"], out[0]["s"], out[0]["dd"]), (1, 1, "won", [2]))
        # negócio recriado SEM a etiqueta Digital continua Digital (caso real #55538 → #55625, 12/2026)
        a, b = mk(1, "lost", "2026-12-09T10:00:00", []), mk(2, "open", "2026-12-21T18:00:00", [])
        a["lb"], b["lb"] = ["Digital"], []
        out = painel.dedupe([a, b])
        self.assertEqual((len(out), out[0]["id"], out[0]["lb"]), (1, 2, ["Digital"]))
        # e sem nenhuma etiqueta Digital no grupo, nada muda
        a["lb"] = ["IND"]
        self.assertEqual(painel.dedupe([a, b])[0]["lb"], [])

    def test_each_done_contact_counts(self):
        cache = {"users": {"1": "Consultor"}, "labels": {}, "stage_pipe": {}, "deals": [
            {"id": 9, "title": "TRD | X", "status": "lost", "stage_id": 345, "owner_id": 1, "label_ids": [],
             "add_time": "2026-10-06T12:00:00Z", "lost_time": "2026-10-07T12:00:00Z", "lost_reason": "Sem contato"}],
            "per_deal": {"9": {"pk": [], "log": [], "acts": [
                {"id": i, "type": "call", "done": i < 3, "done_at": "2026-10-06 18:56:00" if i < 3 else None,
                 "add": "2026-10-06 12:00:00", "due": "2026-10-06", "due_t": None} for i in range(1, 6)]}}}
        leads, _ = painel.model(cache)
        self.assertEqual(len(leads[0]["k"]), 2)  # A01 e A02 concluídas no mesmo minuto = 2 contatos; pendentes não contam

    def test_closed_before_moving_keeps_creation_as_entry(self):
        cache = {"users": {"1": "C"}, "labels": {}, "stage_pipe": {"10": "Outro funil"}, "deals": [
            {"id": 7, "title": "X", "status": "won", "stage_id": 350, "owner_id": 1, "label_ids": [],
             "add_time": "2025-01-31T18:47:00Z", "won_time": "2025-01-31T18:47:30Z"}],
            "per_deal": {"7": {"pk": [], "acts": [], "log": [{"k": "stage_id", "o": "10", "n": "350", "t": "2025-09-04 13:30:00"}]}}}
        l = painel.model(cache)[0][0]
        self.assertEqual(l["e"][:16], "2025-01-31T15:47")
        self.assertLessEqual(l["e"], l["w"])

    def test_moved_into_alpha_from_base(self):
        deal = {"add_time": "2024-10-21T14:00:00Z"}
        log = [{"k": "stage_id", "o": "351", "n": "345", "t": "2026-10-08 19:40:00"}]
        self.assertEqual(painel.moved_into_alpha(deal, log, {"351": "B2C Base de Relacionamento"}),
                         ("2026-10-08T16:40:00", "B2C Base de Relacionamento"))
        self.assertIsNone(painel.moved_into_alpha(deal, [], {}))

class PipedriveHoraEmHoraTests(unittest.TestCase):
    """Publicações à mão não leem o Pipedrive se a última leitura tem menos de 1 hora; o agendamento lê."""
    def _pular(self, minutos, evento):
        import json, os, tempfile
        from datetime import datetime, timedelta, timezone
        d = tempfile.mkdtemp(); f = Path(d) / "c.json"
        f.write_text(json.dumps({"per_deal": {"1": {}}, "last_run": (datetime.now(timezone.utc) - timedelta(minutes=minutos)).strftime("%Y-%m-%dT%H:%M:%SZ")}))
        old, painel.CACHE = painel.CACHE, f
        hor, painel.pipedrive_no_horario = painel.pipedrive_no_horario, (lambda agora=None: True)
        env = os.environ.get("GITHUB_EVENT_NAME")
        try:
            if evento: os.environ["GITHUB_EVENT_NAME"] = evento
            else: os.environ.pop("GITHUB_EVENT_NAME", None)
            return painel.pipedrive_pular()[0]
        finally:
            painel.CACHE = old; painel.pipedrive_no_horario = hor
            if env is None: os.environ.pop("GITHUB_EVENT_NAME", None)
            else: os.environ["GITHUB_EVENT_NAME"] = env

    def test_manual_reaproveita_leitura_recente(self):
        self.assertTrue(self._pular(30, "workflow_dispatch"))
        self.assertFalse(self._pular(70, "workflow_dispatch"))

    def test_agendado_le_de_hora_em_hora(self):
        self.assertFalse(self._pular(70, "schedule"))
        self.assertTrue(self._pular(40, "schedule"))      # reserva do GitHub não relê se o cron-job.org já leu


class PipedriveJanelaTests(unittest.TestCase):
    """Pipedrive só de segunda a sexta, das 7h às 19h (horário de Brasília)."""
    def _h(self, iso):
        from datetime import datetime
        return painel.pipedrive_no_horario(datetime.fromisoformat(iso))

    def test_dias_uteis_no_horario(self):
        self.assertTrue(self._h("2026-10-19T07:07:00-03:00"))     # segunda 7h07
        self.assertTrue(self._h("2026-10-23T19:07:00-03:00"))     # sexta 19h07 (última leitura)
        self.assertTrue(self._h("2026-10-21T15:07:00+00:00"))     # 12h07 em Brasília

    def test_fora_do_horario_e_fim_de_semana(self):
        self.assertFalse(self._h("2026-10-19T06:59:00-03:00"))
        self.assertFalse(self._h("2026-10-19T20:07:00-03:00"))
        self.assertFalse(self._h("2026-10-24T10:07:00-03:00"))    # sábado
        self.assertFalse(self._h("2026-10-25T10:07:00-03:00"))    # domingo
        self.assertFalse(self._h("2026-10-19T09:30:00+00:00"))    # 6h30 em Brasília

    def test_recarga_completa_uma_vez_por_semana(self):
        self.assertEqual(painel.semana("2026-10-19"), painel.semana("2026-10-23"))
        self.assertNotEqual(painel.semana("2026-10-18"), painel.semana("2026-10-19"))


class ReuniaoTests(unittest.TestCase):
    """Regra do usuário: reunião só é REALIZADA com a atividade de reunião concluída; aberta = agendada."""
    def a(self, tipo, subj, done=True, add="2026-10-23 20:42:00"):
        return {"type": tipo, "subj": subj, "done": done, "add": add, "deleted": False}

    def test_ligacao_com_tipo_de_reuniao_nao_e_reuniao(self):
        x = self.a("qualificacao", "Ligação")
        self.assertFalse(painel.eh_reuniao(x)); self.assertEqual(painel.tipo_efetivo(x), "call")

    def test_reuniao_com_tipo_ligacao_e_reuniao(self):
        x = self.a("call", "Reunião Qualificação/Relacionamento", done=False)
        self.assertTrue(painel.eh_reuniao(x)); self.assertEqual(painel.tipo_efetivo(x), "meeting")

    def test_tarefa_de_agendar_nao_e_reuniao(self):
        self.assertFalse(painel.eh_reuniao(self.a("call", "Agendar reunião para sexta")))
        self.assertFalse(painel.eh_reuniao(self.a("meeting", "REUNIÃO 2 - AGENDAR")))
        self.assertFalse(painel.eh_reuniao(self.a("call", "Contato para Reunião")))

    def test_remarcada_concluida_vira_contato(self):
        x = self.a("meeting", "Reunião remarcada")
        self.assertTrue(painel.eh_reuniao(x)); self.assertEqual(painel.tipo_efetivo(x), "call")

    def test_meeting_comum(self):
        self.assertEqual(painel.tipo_efetivo(self.a("meeting", "Fulano")), "meeting")


class CachePreservaTests(unittest.TestCase):
    """Leitura do Pipedrive não pode apagar o resto do cache (Instagram, mídia, MP PRO)."""
    def test_sync_mantem_instagram_e_midia(self):
        import json, tempfile, datetime as dt
        orig = {k: getattr(painel, k) for k in ("CACHE", "fetch_deals", "get", "fetch_paged_deal_items", "get_many")}
        try:
            tmp = Path(tempfile.mkdtemp()) / "c.json"; painel.CACHE = tmp
            hoje = dt.datetime.now(painel.BRT).date().isoformat()
            deal = {"id": 1, "update_time": "x", "owner_id": 7, "stage_id": 345, "label_ids": [], "person_id": None}
            tmp.write_text(json.dumps({"full_day": hoje, "last_run": "2026-01-01T00:00:00Z", "users": {"7": "A"}, "labels": {},
                "stage_pipe": {"345": "Funil"}, "per_deal": {"1": {"u": "x", "acts": [], "log": [], "ent": None, "pk": None}},
                "ig": {"contas": {"9": {"stories_desde": "2026-10-01"}}}, "midia": {"dias": {"a": 1}}, "mppro": {"pedidos": [1]}}), encoding="utf-8")
            painel.fetch_deals = lambda: [deal]
            painel.get = lambda path, **p: {"data": []}
            painel.fetch_paged_deal_items = lambda ids, kind: {}
            painel.get_many = lambda paths: {}
            cache, n, full = painel.sync(False)
            self.assertFalse(full)
            self.assertEqual(cache["ig"]["contas"]["9"]["stories_desde"], "2026-10-01")
            self.assertEqual(cache["midia"], {"dias": {"a": 1}})
            self.assertEqual(cache["mppro"], {"pedidos": [1]})
            self.assertIn("1", cache["per_deal"])
            self.assertIn("ig", json.loads(tmp.read_text(encoding="utf-8")))
        finally:
            for k, v in orig.items(): setattr(painel, k, v)


class AtividadeApagadaTests(unittest.TestCase):
    """Atividade apagada no Pipedrive (a v2 não lista) some do painel quando o negócio tem outra atividade alterada."""
    def test_relê_lista_do_negocio(self):
        import json, tempfile, datetime as dt
        orig = {k: getattr(painel, k) for k in ("CACHE", "fetch_deals", "get", "fetch_paged_deal_items", "get_many")}
        try:
            tmp = Path(tempfile.mkdtemp()) / "c.json"; painel.CACHE = tmp
            hoje = dt.datetime.now(painel.BRT).date().isoformat()
            deal = {"id": 1, "update_time": "x", "owner_id": 7, "stage_id": 345, "label_ids": [], "person_id": None}
            velha = {"id": 10, "type": "call", "done": False, "done_at": None, "due": "2026-11-02", "due_t": None, "add": None, "subj": "", "deleted": False}
            tmp.write_text(json.dumps({"full_day": hoje, "last_run": "2026-01-01T00:00:00Z", "users": {"7": "A"}, "labels": {},
                "stage_pipe": {"345": "Funil"}, "per_deal": {"1": {"u": "x", "acts": [velha], "log": [], "ent": None, "pk": None}}}), encoding="utf-8")
            nova = {"id": 11, "deal_id": 1, "type": "call", "done": True, "marked_as_done_time": "2026-11-04 13:51:00", "due_date": "2026-11-03"}
            painel.fetch_deals = lambda: [deal]
            painel.get = lambda path, **p: {"data": [nova]} if path == "/v2/activities" else {"data": []}
            painel.fetch_paged_deal_items = lambda ids, kind: {i: [nova] for i in ids}
            painel.get_many = lambda paths: {}
            cache, n, full = painel.sync(False)
            self.assertEqual([a["id"] for a in cache["per_deal"]["1"]["acts"]], [11])
            # 2ª leitura no mesmo dia: sem atividade alterada, não relê de novo
            chamadas = []
            painel.get = lambda path, **p: {"data": []}
            painel.fetch_paged_deal_items = lambda ids, kind: chamadas.append(list(ids)) or {i: [] for i in ids}
            painel.sync(False)
            self.assertEqual(chamadas, [])
            # vencida no dia seguinte: relê 1x (pega tarefa apagada mesmo sem alteração recente)
            c = json.loads(tmp.read_text(encoding="utf-8")); c["rel_atraso"] = "2000-01-01"
            c["per_deal"]["1"]["acts"] = [velha]; tmp.write_text(json.dumps(c), encoding="utf-8")
            deal["status"] = "open"
            cache, *_ = painel.sync(False)
            self.assertEqual(chamadas, [[1]]); self.assertEqual(cache["per_deal"]["1"]["acts"], [])
            self.assertEqual(cache["rel_atraso"], hoje)
        finally:
            for k, v in orig.items(): setattr(painel, k, v)


class BusinessSuiteImportTests(unittest.TestCase):
    def test_le_csv_utf16_e_mapeia_perfil(self):
        import tempfile
        orig = painel.IG_BS_ENC
        try:
            d = Path(tempfile.mkdtemp()); painel.IG_BS_ENC = d / "bs.enc.json"
            arq = d / "REDE Principais formatos de conteúdo.csv"
            arq.write_bytes(chr(10).join(['sep=,', '"Conteúdo publicado"', '"Stories","Posts"', '"74","34"', '']).encode("utf-16"))
            painel.ig_bs_import("2026-01-01", [str(arq)])
            v = painel.ig_bs_load()["rede.meupatrimonio"]
            self.assertEqual((v["de"], v["stories"], v["posts"]), ("2026-01-01", 74, 34))
        finally:
            painel.IG_BS_ENC = orig


class YouTubeApiTests(unittest.TestCase):
    """Coleta diária pela API: junta com as exportações do Studio sem perder impressões/cliques/receita."""

    def _api(self):
        return {"coletado_dia": "2026-12-04", "coletado_em": "2026-12-04T07:10", "de": "2026-11-04", "ate": "2026-12-01",
                "diario": [["2026-11-30", 237, 7.33, 209, None, 3, None, None, 3, 0, None, None, 0, 7, 1, 2],
                           ["2026-12-01", 249, 9.77, 315, None, 2, None, None, 2, 0, None, None, 1, 5, 0, 1]],
                "videos": [], "total": {"views": 486}, "origens": [], "formatos": [], "canal_stats": {"inscritos": 8740}}

    def test_api_preserva_campos_do_studio(self):
        orig = painel.YT_ENC
        try:
            painel.YT_ENC = Path("nao-existe.enc.json")
            y = painel.youtube_payload(self._api())
            self.assertEqual((y["fonte"], y["ate"], len(y["diario"])), ("api", "2026-12-01", 2))
            self.assertEqual(y["diario"][-1][13:], [5, 0, 1])
        finally:
            painel.YT_ENC = orig

    def test_mescla_dia_a_dia(self):
        base = {"diario": [["2026-11-30", 230, 7.0, 200, 1.5, 3, 900, 4.2, 3, 0, 50, 20, 0]]}
        orig_enc, orig_crypt = painel.YT_ENC, painel.crypt
        try:
            painel.YT_ENC = Path(__file__)                       # só precisa existir
            painel.crypt = lambda modo, dados: __import__("json").dumps(base).encode()
            d = {r[0]: r for r in painel.youtube_payload(self._api())["diario"]}
            self.assertEqual(d["2026-11-30"][1], 237)            # API prevalece
            self.assertEqual(d["2026-11-30"][4], 1.5)            # receita do Studio fica
            self.assertEqual(d["2026-11-30"][6:8], [900, 4.2])   # impressões e taxa de cliques do Studio ficam
            self.assertIsNone(d["2026-12-01"][6])                # dia só da API: sem impressões
        finally:
            painel.YT_ENC, painel.crypt = orig_enc, orig_crypt

    def test_coleta_uma_vez_por_dia(self):
        hoje = painel.datetime.now(painel.BRT).date().isoformat()
        velho = {"diario": [["2026-12-01", 1]], "coletado_dia": hoje}
        self.assertIs(painel.sync_youtube(velho), velho)         # já coletou hoje: não chama a API

    def test_duracao_iso(self):
        self.assertEqual(painel._iso_dur("PT1H2M3S"), 3723)
        self.assertEqual(painel._iso_dur("PT59S"), 59)

if __name__ == "__main__":
    unittest.main()
