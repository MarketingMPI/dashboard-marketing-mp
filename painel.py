#!/usr/bin/env python
"""Dashboard do Marketing (B2C Funil Alpha, Pipedrive) - Meu Patrimônio.

Roda na nuvem (GitHub Actions, .github/workflows/atualizar.yml): a cada 1 hora e pelo botão "Atualizar agora".
Uso:
  python painel.py ci          # (Actions) restaura cache cifrado, coleta, cifra cache, gera _site/ para o Pages
  python painel.py collect     # busca Pipedrive (incremental), grava data/dashboard.json, imprime resumo
  python painel.py dev         # gera data/dev.html SEM criptografia, para revisão local (nunca publicar)
  python painel.py pages       # gera _site/ (index.html cifrado + assets) a partir do snapshot
  python painel.py refresh     # (local) dispara a atualização na nuvem (workflow_dispatch)

Escopo: TODOS os negócios do pipeline 45 (B2C Funil Alpha), qualquer origem.
Unidade de medida = LEAD. Contato = atividade de contato CONCLUÍDA; atividades
pendentes da cadência (5 por lead) não contam.
Somente stdlib + curl + node. Segredos via variáveis de ambiente (Actions) ou .env local; nunca impressos.
"""
import base64, hashlib, html as htmllib, json, os, unicodedata, re, shutil, subprocess, sys, tempfile, time, urllib.error, urllib.parse, urllib.request, pathlib
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta, timezone

HERE = pathlib.Path(__file__).resolve().parent
# Funciona tanto na raiz do projeto quanto em v2/ durante o desenvolvimento.
ROOT = HERE if (HERE / "encrypt.js").exists() else HERE.parent
DATA = ROOT / "data"; OUT = ROOT / "_site"; ASSETS = ROOT / "assets"; CACHE_ENC = ROOT / "cache" / "dash_cache.enc"
WORKFLOW = "atualizar.yml"
DATA.mkdir(exist_ok=True)
CACHE = DATA / "dash_cache.json"
SNAP = DATA / "dashboard.json"
VERIF_STATUS = ROOT / "verificacao_status.json"   # resultado resumido p/ o passo de alerta do Actions (fora do site e do Git)
ENV_FILES = [ROOT / ".env", pathlib.Path(r"C:\Users\phenr\Downloads\mp360-landing\.env")]
BASE = "https://meupatrimoniob2c.pipedrive.com/api"
REPO = "MarketingMPI/dashboard-marketing-mp"
PAGES_URL = "https://marketingmpi.github.io/dashboard-marketing-mp/"
PIPELINE = 45
BRT = timezone(timedelta(hours=-3))
STAGES = [(345, "MQL - 1º Contato"), (346, "Agendar"), (348, "Reunião"), (349, "Negociação"), (350, "Fechamento"), (438, "Cultivo")]
STAGE_IDS = {s for s, _ in STAGES}
# Atividades que representam contato com o lead (quando concluídas).
CONTACT_TYPES = {"call", "whatsapp_chat1", "whatsapp_chat", "msg", "email", "meeting", "qualificacao"}  # no-show/tarefa não são contato
# Reunião = pelo TIPO (meeting/qualificacao) OU pelo ASSUNTO começando com "Reunião" numa atividade de contato
# (ex.: ligação "Reunião Qualificação/Relacionamento" = reunião marcada com o tipo errado). Não é reunião: tipo de
# reunião cujo assunto diz outra coisa ("Ligação", "Mensagem"...) nem a TAREFA de marcar ("REUNIÃO 2 - AGENDAR").
# Realizada só quando CONCLUÍDA e não remarcada/cancelada. Regra do usuário (28/10/2026): lead que vai para Agendar
# com reunião em aberto = AGENDADO; só a atividade de reunião concluída = reunião REALIZADA.
REUNIAO_TIPOS = {"meeting", "qualificacao"}
REUNIAO_ASSUNTO_RX = re.compile(r"^\W*reuni[aã]o", re.I)
NAO_REUNIAO_RX = re.compile(r"^\W*(liga[cç][aã]o|lig\b|mensage|msg\b|whats|e-?mail|tentar|tentativa|contato|follow|flup)", re.I)
ACAO_MARCAR_RX = re.compile(r"\b(agendar|marcar|remarcar)\b", re.I)
NAO_REALIZADA_RX = re.compile(r"remarc|cancel|no.?show|n[aã]o compareceu|faltou", re.I)


def eh_reuniao(a):
    """Atividade que representa uma reunião (marcada ou realizada)."""
    if a.get("deleted"): return False
    subj, t = a.get("subj") or "", a.get("type") or ""
    if NAO_REUNIAO_RX.search(subj) or ACAO_MARCAR_RX.search(subj): return False
    if t in REUNIAO_TIPOS: return True
    return t in CONTACT_TYPES and bool(REUNIAO_ASSUNTO_RX.search(subj))


def tipo_efetivo(a):
    """Tipo usado nas métricas: 'meeting'/'qualificacao' SÓ para reunião de fato; reunião remarcada/cancelada ou
    tipo de reunião com assunto de ligação/mensagem vira 'call' (continua contando como contato)."""
    t = a.get("type") or ""
    if eh_reuniao(a) and not NAO_REALIZADA_RX.search(a.get("subj") or ""):
        return t if t in REUNIAO_TIPOS else "meeting"
    return "call" if t in REUNIAO_TIPOS else t


TYPE_NAMES = {"call": "Ligação", "whatsapp_chat1": "WhatsApp", "whatsapp_chat": "WhatsApp", "msg": "Mensagem",
              "email": "E-mail", "meeting": "Reunião", "qualificacao": "Reunião de qualificação"}
# Consultores da equipe atual: aparecem sempre no dashboard, mesmo sem leads no recorte.
EQUIPE = ["Danilo Ribeiro", "Leonardo Orefice", "Pedro Francisco", "Victor Carvalho"]   # nomes de exibição (= nome do usuário no Pipedrive)
PII_RX = [(re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}"), "(e-mail oculto)"),
          (re.compile(r"(?<!\d)\d{3}\.?\d{3}\.?\d{3}-?\d{2}(?!\d)"), "(CPF oculto)"),
          (re.compile(r"(?<!\d)(\+?55\s?)?\(?\d{2}\)?\s?9?\d{4}[-\s]?\d{4}(?!\d)"), "(telefone oculto)")]


def sem_pii(txt):
    """Dashboard mostra só o nome: e-mail, CPF ou telefone digitados no título do negócio são mascarados."""
    for rx, rep in PII_RX:
        txt = rx.sub(rep, txt or "")
    return txt


TEST_RX = re.compile(r"\b(teste|test lead|zzteste|dummy)\b|registro de teste", re.I)
# Fora do painel B2C (01/12/2026, decisão do usuário): leads da campanha de PGBL (WhatsApp) não dá para saber se são
# MQL; sujariam as contas. Saem pelo prefixo do título "PGBL…" ou pela etiqueta "PGBL…" (ex.: PGBL-2026).
FORA_RX = re.compile(r"^\s*PGBL", re.I)
def fora_b2c(title, labels):
    return bool(FORA_RX.match(title or "")) or any(FORA_RX.match(str(x)) for x in (labels or []))


# ---------------------------------------------------------------- HTTP
def token():
    if os.environ.get("PIPEDRIVE_API_TOKEN"): return os.environ["PIPEDRIVE_API_TOKEN"].strip()
    for f in ENV_FILES:
        if f.exists():
            for l in f.read_text(encoding="utf-8").splitlines():
                if l.startswith("PIPEDRIVE_API_TOKEN="):
                    return l.split("=", 1)[1].strip().strip('"')
    sys.exit("PIPEDRIVE_API_TOKEN não encontrado")


TOK = None


def url_for(path, **p):
    global TOK
    TOK = TOK or token()
    p["api_token"] = TOK
    return BASE + path + ("&" if "?" in path else "?") + urllib.parse.urlencode(p)


PD_PRAZO = [None]   # horário-limite da leitura do Pipedrive (em limite diário o curl esperava o Retry-After e a rodada estourava 20 min)


def _pd_prazo():
    if PD_PRAZO[0] and time.time() > PD_PRAZO[0]:
        raise RuntimeError("429 (tempo máximo da leitura do Pipedrive esgotado)")


def get(path, **p):
    # curl é mais estável que o SSL da stdlib neste Windows. A URL (com token) vai por stdin.
    config = f'url = "{url_for(path, **p)}"\n'
    last = "falha desconhecida"
    for i in range(5):
        _pd_prazo()
        try:
            r = subprocess.run(["curl", "--config", "-", "-fsS", "--retry", "4", "--retry-all-errors", "--retry-delay", "3", "--retry-max-time", "45",
                                "--connect-timeout", "10", "--max-time", "40"],
                               input=config, capture_output=True, text=True, timeout=60)
            if r.returncode == 0:
                return json.loads(r.stdout)
            last = (r.stderr or f"curl código {r.returncode}")[-300:]
            if "429" in last and i >= 1: break           # limite do Pipedrive: insistir só queima tempo
        except (OSError, subprocess.TimeoutExpired, json.JSONDecodeError) as e:
            last = str(e)
        time.sleep((15 if "429" in last else 3) * (i + 1))  # 429 = limite de requisições do Pipedrive
    raise RuntimeError(f"Falha de conexão com o Pipedrive em {path}: {last}") from None


def get_many(paths):
    """Busca várias URLs em paralelo com um único curl. paths: {chave: (path, params)} -> {chave: json}."""
    out, todo = {}, dict(paths)
    for attempt in range(3):
        if not todo: break
        _pd_prazo()
        with tempfile.TemporaryDirectory() as tmp:
            cfg, files = [], {}
            for i, (k, (path, params)) in enumerate(todo.items()):
                f = (pathlib.Path(tmp) / f"{i}.json").as_posix(); files[k] = f
                cfg += [f'url = "{url_for(path, **params)}"', f'output = "{f}"']
            try:
                subprocess.run(["curl", "--config", "-", "-fsS", "--parallel", "--parallel-max", "3", "--rate", "6/s",
                                "--retry", "5", "--retry-all-errors", "--retry-max-time", "60", "--connect-timeout", "10", "--max-time", "40"],
                               input="\n".join(cfg) + "\n", capture_output=True, text=True, timeout=900)
            except subprocess.TimeoutExpired:
                pass
            for k, f in files.items():
                try:
                    out[k] = json.loads(pathlib.Path(f).read_text(encoding="utf-8"))
                except (OSError, json.JSONDecodeError):
                    pass
        todo = {k: v for k, v in todo.items() if k not in out}
        if todo: time.sleep(20)
    for k, (path, params) in todo.items():  # último recurso, em série
        out[k] = get(path, **params)
    return out


# ---------------------------------------------------------------- datas
def parse_utc(s):
    """'2026-10-01T12:00:00Z' | '2026-10-01 12:00:00' (UTC) -> datetime aware UTC."""
    if not s: return None
    s = s.strip().replace("Z", "").replace("T", " ")[:19]
    try:
        return datetime.strptime(s, "%Y-%m-%d %H:%M:%S").replace(tzinfo=timezone.utc)
    except ValueError:
        try: return datetime.strptime(s[:10], "%Y-%m-%d").replace(tzinfo=timezone.utc)
        except ValueError: return None


def brt(s):
    d = parse_utc(s) if isinstance(s, str) else s
    return d.astimezone(BRT).strftime("%Y-%m-%dT%H:%M:%S") if d else None


# ---------------------------------------------------------------- coleta
# 30/11/2026: a A01 concluída pelo n8n "WhatsApp 1º contato" (1ª mensagem automática da Patrícia) NÃO é contato do
# consultor. Marca pela nota que o fluxo grava; o fluxo deixou de concluir a A01 nessa data (fica para o consultor).
AUTO_CONTATO_RX = re.compile(r"enviada automaticamente", re.I)


def norm_activity(a):
    """Normaliza atividade da v1 (/deals/{id}/activities) ou da v2 (/activities)."""
    return {"id": a["id"], "type": a.get("type") or "", "done": bool(a.get("done")), "auto": bool(AUTO_CONTATO_RX.search(a.get("note") or "")),
            "done_at": (a.get("marked_as_done_time") or None) or None, "due": a.get("due_date"), "due_t": a.get("due_time") or None,
            "add": a.get("add_time"),
            "subj": (a.get("subject") or "")[:60], "deleted": bool(a.get("is_deleted")) or a.get("active_flag") is False}


def fetch_deals():
    deals = []
    for st in ("open", "lost", "won"):
        cur = None
        while True:
            p = dict(pipeline_id=PIPELINE, status=st, limit=500)
            if cur: p["cursor"] = cur
            d = get("/v2/deals", **p)
            deals += [x for x in d.get("data") or [] if x.get("pipeline_id") == PIPELINE]
            cur = (d.get("additional_data") or {}).get("next_cursor")
            if not cur: break
    return deals


def fetch_paged_deal_items(ids, kind):
    """kind='acts' -> v1 /deals/{id}/activities ; kind='log' -> v1 /deals/{id}/changelog."""
    res = {i: [] for i in ids}
    if kind == "acts":
        pending = {i: 0 for i in ids}
        while pending:
            got = get_many({i: (f"/v1/deals/{i}/activities", {"limit": 500, "start": s}) for i, s in pending.items()})
            nxt = {}
            for i, r in got.items():
                res[i] += r.get("data") or []
                pg = (r.get("additional_data") or {}).get("pagination") or {}
                if pg.get("more_items_in_collection"): nxt[i] = pg["next_start"]
            pending = nxt
    else:
        pending = {i: None for i in ids}
        while pending:
            got = get_many({i: (f"/v1/deals/{i}/changelog", ({"limit": 500, "cursor": c} if c else {"limit": 500}))
                            for i, c in pending.items()})
            nxt = {}
            for i, r in got.items():
                res[i] += [e for e in (r.get("data") or []) if e.get("field_key") in ("stage_id", "pipeline_id", "user_id")]
                c = (r.get("additional_data") or {}).get("next_cursor")
                if c: nxt[i] = c
            pending = nxt
    return res


def real_entry(notes):
    """Entrada REAL do lead declarada nas notas do negócio (formatos usados pelo Marketing).
    O add_time do deal é a criação no CRM: lead recuperado/importado entra dias depois de chegar.
    Retorna [iso BRT, fonte] ou None."""
    for n in sorted(notes, key=lambda n: n.get("add_time") or ""):
        t = htmllib.unescape(re.sub(r"<[^>]+>", " ", n.get("content") or ""))
        m = re.search(r"entrou de verdade em\s*(\d{2})/(\d{2})/(\d{4})\s*(?:às|as)?\s*(\d{1,2}):(\d{2})", t, re.I)
        if m:
            d, mo, y, h, mi = map(int, m.groups()); return [datetime(y, mo, d, h, mi).isoformat(), "Lead recuperado do Meta (nota)"]
        m = re.search(r"Enviado em:?\s*(\d{2})/(\d{2})/(\d{4})\s+(\d{1,2}):(\d{2})", t, re.I)
        if m:
            d, mo, y, h, mi = map(int, m.groups()); return [datetime(y, mo, d, h, mi).isoformat(), "Formulário Meta (nota 'Enviado em')"]
        m = re.search(r"Entrada \(Meta/form\):?\s*(\d{1,2})/(\d{1,2})/(\d{4})\s+(\d{1,2}):(\d{2})\s*([ap]m)", t, re.I)
        if m:  # exportação CSV do Meta: data no formato US (mês primeiro)
            mo, d, y, h, mi = map(int, m.groups()[:5]); h = h % 12 + (12 if m.group(6).lower() == "pm" else 0)
            return [datetime(y, mo, d, h, mi).isoformat(), "Importação CSV do Meta (nota)"]
        m = re.search(r"Entrada no (Meta|AC):?\s*(\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2})\s*(Z|[+-]\d{2}:?\d{2})?", t, re.I)
        if m:
            z = m.group(3) or "-03:00"; z = "+00:00" if z == "Z" else (z if ":" in z else z[:3] + ":" + z[3:])
            dt = datetime.fromisoformat(m.group(2) + z).astimezone(BRT).replace(tzinfo=None)
            return [dt.isoformat(), f"Entrada no {m.group(1)} (nota)"]
    return None


def person_keys(p):
    """Identidade da pessoa: hash do e-mail e dos 8 últimos dígitos do telefone. Nada legível é guardado."""
    H = lambda x: hashlib.sha256(x.encode()).hexdigest()[:16]
    em = {H("e:" + e["value"].strip().lower()) for e in (p.get("email") or []) if (e.get("value") or "").strip()}
    ph = {H("t:" + re.sub(r"\D", "", x["value"])[-8:]) for x in (p.get("phone") or []) if len(re.sub(r"\D", "", x.get("value") or "")) >= 8}
    return sorted(em | ph)


def semana(iso_dia):
    y, w, _ = date.fromisoformat(iso_dia).isocalendar(); return f"{y}-W{w:02d}"


PD_CHAVES = ("full_day", "full_tentado", "last_run", "deals", "users", "labels", "stage_pipe", "per_deal", "rel_atraso")   # partes do cache que vêm do Pipedrive


def sync(full=False):
    """Atualiza o cache gastando o mínimo da cota diária da API (tokens: lista = 20, item = 2).
    Leitura normal: lista de negócios + atividades alteradas; atividades/histórico/notas/pessoa só dos negócios
    novos ou alterados. Recarga completa 1x por SEMANA (1ª leitura da semana); se ela falhar, não se repete no
    mesmo dia. Na recarga, histórico, nota de entrada e pessoa de negócios que não mudaram são reaproveitados."""
    cache = json.loads(CACHE.read_text(encoding="utf-8")) if CACHE.exists() else {}
    started = datetime.now(timezone.utc)
    today = started.astimezone(BRT).date().isoformat()
    if not full and (not cache.get("full_day") or semana(cache["full_day"]) != semana(today)):
        full = cache.get("full_tentado") != today
    if full and CACHE.exists():                       # marca a tentativa antes de gastar a cota
        cache["full_tentado"] = today; CACHE.write_text(json.dumps(cache, ensure_ascii=False), encoding="utf-8")
    deals = fetch_deals()
    velho = {int(k): v for k, v in (cache.get("per_deal") or {}).items()}
    meta_ok = not full and cache.get("users") and cache.get("labels") is not None and cache.get("stage_pipe")
    if meta_ok:                                       # usuários/etiquetas/etapas: só relê se aparecer algo novo
        U, L, SP = cache["users"], cache["labels"], cache["stage_pipe"]
        meta_ok = all(str(d.get("owner_id")) in U and str(d.get("stage_id")) in SP and all(str(x) in L for x in d.get("label_ids") or [])
                      for d in deals)
    if meta_ok:
        users = {int(k): v for k, v in cache["users"].items()}; labels = {int(k): v for k, v in cache["labels"].items()}
        stage_pipe = {int(k): v for k, v in cache["stage_pipe"].items()}
    else:
        users = {u["id"]: u["name"] for u in get("/v1/users")["data"]}
        fields = get("/v1/dealFields", limit=500)["data"]
        labels = {o["id"]: o["label"] for f in fields if f["key"] == "label" for o in (f.get("options") or [])}
        pipes = {p["id"]: p["name"] for p in get("/v1/pipelines")["data"]}
        stage_pipe = {s["id"]: pipes.get(s["pipeline_id"], str(s["pipeline_id"])) for s in get("/v1/stages")["data"]}
    per = {} if full else dict(velho)
    mudou = lambda d: d["id"] not in velho or velho[d["id"]].get("u") != d.get("update_time")
    changed = [d["id"] for d in deals if full or mudou(d)]
    if changed:
        novos = {d["id"] for d in deals if mudou(d)}
        acts = fetch_paged_deal_items(changed, "acts")
        logs = fetch_paged_deal_items(sorted(novos), "log")
        notes = get_many({i: ("/v1/notes", {"deal_id": i, "limit": 500}) for i in changed if i in novos or not velho[i].get("ent")})
        pids = sorted({d["person_id"] for d in deals if d["id"] in acts and d.get("person_id") and (d["id"] in novos or not velho[d["id"]].get("pk"))})
        persons = get_many({pid: (f"/v1/persons/{pid}", {}) for pid in pids})
        for d in deals:
            if d["id"] in acts:
                v = velho.get(d["id"]) or {}
                pr = (persons.get(d.get("person_id")) or {}).get("data") or {}
                per[d["id"]] = {"u": d.get("update_time"),
                                "ent": real_entry((notes.get(d["id"]) or {}).get("data") or []) if d["id"] in notes else v.get("ent"),
                                "pk": person_keys(pr) if d.get("person_id") in persons else v.get("pk"),
                                "acts": [norm_activity(a) for a in acts[d["id"]]],
                                "log": [{"k": e["field_key"], "o": e.get("old_value"), "n": e.get("new_value"), "t": e.get("time")}
                                        for e in logs[d["id"]]] if d["id"] in logs else v.get("log", [])}
    # Atividades concluídas/alteradas sem mexer no negócio (garantia extra entre as recargas diárias)
    if not full and cache.get("last_run"):
        since = (parse_utc(cache["last_run"]) - timedelta(hours=2)).strftime("%Y-%m-%dT%H:%M:%SZ")
        ids = {d["id"] for d in deals}; cur = None; mexidos = set()
        while True:
            p = {"updated_since": since, "limit": 500}
            if cur: p["cursor"] = cur
            r = get("/v2/activities", **p)
            for a in r.get("data") or []:
                did = a.get("deal_id")
                if did in ids and did in per:
                    lst = [x for x in per[did]["acts"] if x["id"] != a["id"]]
                    n = norm_activity(a)
                    if not n["deleted"]: lst.append(n)
                    per[did]["acts"] = lst
            mexidos.update(did for did in (a.get("deal_id") for a in r.get("data") or []) if did in ids and did in per)
            cur = (r.get("additional_data") or {}).get("next_cursor")
            if not cur: break
        # a v2 não devolve atividades APAGADAS: num negócio que teve atividade alterada, relê a lista inteira dele
        # (senão uma tarefa apagada/remarcada continua "vencida" no painel até a recarga semanal)
        rel = set(mexidos) - set(changed)
        # 1x por dia: relê também os negócios abertos com atividade VENCIDA (é onde uma tarefa apagada distorce o atraso)
        if cache.get("rel_atraso") != today:
            for d in deals:
                v = per.get(d["id"])
                if d.get("status") == "open" and v and any(not a["done"] and (a.get("due") or "9") < today for a in v["acts"]): rel.add(d["id"])
            cache["rel_atraso"] = today
        rel = sorted(rel - set(changed))
        if rel:
            for did, acts in fetch_paged_deal_items(rel, "acts").items():
                per[did]["acts"] = [n for n in (norm_activity(a) for a in acts) if not n["deleted"]]
    ids = {d["id"] for d in deals}
    per = {k: v for k, v in per.items() if k in ids}
    if cache.get("auto_v") != 1:   # 1x: marca as A01 concluídas pela automação que já estavam no cache (sem a nota)
        try:
            cur, auto_ids = None, set()
            while True:
                p = {"updated_since": "2026-10-28T00:00:00Z", "done": "true", "limit": 500}
                if cur: p["cursor"] = cur
                r = get("/v2/activities", **p)
                auto_ids |= {a["id"] for a in r.get("data") or [] if AUTO_CONTATO_RX.search(a.get("note") or "")}
                cur = (r.get("additional_data") or {}).get("next_cursor")
                if not cur: break
            for v in per.values():
                for a in v.get("acts") or []:
                    if a["id"] in auto_ids: a["auto"] = True
            cache["auto_v"] = 1
            print("Contatos automáticos marcados:", len(auto_ids))
        except Exception as e:
            print("AVISO marcação de contato automático:", type(e).__name__)
    # mantém o que NÃO é do Pipedrive (Instagram, mídia, MP PRO, Aplicação…): sem isso, cada leitura do Pipedrive zerava
    # o histórico do Instagram (stories, dias mais antigos) e obrigava a reler a mídia inteira.
    resto = {k: v for k, v in cache.items() if k not in PD_CHAVES}
    cache = {**resto, "full_day": today if full else cache.get("full_day"), "full_tentado": cache.get("full_tentado"), "rel_atraso": cache.get("rel_atraso"),
             "last_run": started.strftime("%Y-%m-%dT%H:%M:%SZ"),
             "deals": deals, "users": {str(k): v for k, v in users.items()}, "labels": {str(k): v for k, v in labels.items()},
             "stage_pipe": {str(k): v for k, v in stage_pipe.items()},
             "per_deal": {str(k): v for k, v in per.items()}}
    tmp = CACHE.with_suffix(".tmp"); tmp.write_text(json.dumps(cache, ensure_ascii=False), encoding="utf-8"); tmp.replace(CACHE)
    return cache, len(changed), full


# ---------------------------------------------------------------- modelagem
def origem(title, label_names):
    t = (title or "").strip().upper(); L = {x.upper() for x in label_names}
    # Eventos primeiro (13/11/2026): etiqueta EV-/EVFO-/EV3FO… ou título EV3FO/EVFO/IND EVFO — igual ao filtro fixo Eventos
    if any(re.match(r"^EV(?:\d|-|FO|\s)", x.strip(), re.I) for x in label_names) or re.match(r"^\s*(?:IND\s+)?EV\d*FO\b", t): return "Eventos"
    if "TRIADE" in L or re.match(r"^TRD\s*\|", t): return "Tríade"
    if t.startswith("TRD-INT"): return "TRD-INT"
    if "DIGITAL" in L or t.startswith("DIAG"): return "Digital"
    if "EXCLIENTE" in L or t.startswith("EXCL"): return "Ex-cliente"
    if "IND" in L or re.match(r"^IND\b", t) or any(x.startswith("IND ") for x in L): return "Indicação"
    if any(x.startswith(("EV-", "EVFO", "EV3FO", "EV ")) for x in L) or re.match(r"^EV\w*FO\b", t): return "Eventos"
    if "MFO" in L or t.startswith("MFO"): return "MFO"
    if "RCON" in L or t.startswith("RCON"): return "RCON"
    if t.startswith("CURITIBA"): return "Curitiba"
    if "OUTBOUND" in L or any(x.startswith("PROSP") for x in L): return "Prospecção"
    if "INBOUND" in L: return "Inbound"
    if t.startswith(("WHATSAPP", "CHAT")): return "WhatsApp/Chat"
    return "Outros"


def stage_history(deal, log):
    """Segmentos [stage_id, início BRT, fim BRT|None] só para etapas do Funil Alpha."""
    ch = sorted(((parse_utc(e["t"]), e) for e in log if e["k"] == "stage_id" and e.get("t")), key=lambda x: x[0])
    add = parse_utc(deal.get("add_time"))
    cur = int(ch[0][1]["o"]) if ch and str(ch[0][1].get("o") or "").isdigit() else deal["stage_id"]
    start = add; segs = []
    for t, e in ch:
        segs.append([cur, start, t])
        cur = int(e["n"]) if str(e.get("n") or "").isdigit() else cur; start = t
    end = parse_utc(deal.get("won_time") or deal.get("lost_time")) if deal["status"] != "open" else None
    segs.append([cur, start, end])
    return [[s, brt(a), brt(max(a, b) if b else None)] for s, a, b in segs if s in STAGE_IDS and a]


def contact_time(a):
    """Quando o contato aconteceu. Atividade CRIADA já concluída com vencimento anterior é registro
    retroativo (ex.: 'Whatsapp chat (2024-07-08)' lançado meses depois): vale o vencimento, não o clique."""
    done, add = parse_utc(a.get("done_at")), parse_utc(a.get("add"))
    if done and a.get("due"):
        retro = add is not None and abs((done - add).total_seconds()) < 120 and a["due"] < brt(done)[:10]
        # vencimento > 3 anos antes do registro = data digitada errada (ex.: 2015): fica a data do registro
        if retro and a["due"] >= (done - timedelta(days=3 * 365)).date().isoformat():
            if a.get("due_t"):
                return brt(parse_utc(a["due"] + " " + a["due_t"][:5] + ":00"))
            return a["due"] + "T12:00:00"
    if done: return brt(done)
    return a["due"] + "T12:00:00" if a.get("due") else None


def moved_into_alpha(deal, log, stage_pipe):
    """(entrada BRT, funil de origem) da ÚLTIMA vez que o negócio veio de outro funil para o Alpha, se isso aconteceu
    mais de 1 dia depois da criação. None quando o negócio nasceu no Alpha."""
    last = None
    for e in sorted((e for e in log if e["k"] == "stage_id" and e.get("t")), key=lambda e: e["t"]):
        o = int(e["o"]) if str(e.get("o") or "").isdigit() else None
        n = int(e["n"]) if str(e.get("n") or "").isdigit() else None
        if n in STAGE_IDS and o is not None and o not in STAGE_IDS:
            last = (parse_utc(e["t"]), stage_pipe.get(str(o), "outro funil"))
    add = parse_utc(deal.get("add_time"))
    if last and add and (last[0] - add).total_seconds() > 86400:
        return brt(last[0]), last[1]
    return None


def base_import_ids(deals, per):
    """Lotes de importação de BASE (lista de contatos subida de uma vez, ex.: ex-clientes):
    origem Import, >= 10 negócios do mesmo criador na mesma hora e sem data real de entrada em nota.
    Não são leads gerados no período; o painel os separa."""
    grp = {}
    for d in deals:
        if d.get("origin") == "Import":
            grp.setdefault((d.get("creator_user_id"), (d.get("add_time") or "")[:13]), []).append(d)
    out = set()
    for v in grp.values():
        if len(v) >= 10:
            out |= {d["id"] for d in v if not (per.get(str(d["id"])) or {}).get("ent")}
    return out


# Nome de exibição de usuários do Pipedrive no painel (por id, para não depender do nome cadastrado)
NOME_EXIBICAO = {}   # id do usuário -> nome no painel (vazio: vale o nome do usuário no Pipedrive; 16623989 voltou a Leonardo Orefice em 22/12/2026)


def assumido_parado(d, info, users):
    """Lead aberto cujo responsável foi trocado para um consultor (changelog user_id) e que, desde a troca, não teve
    nenhuma atividade criada/concluída nem mudança de etapa. Devolve o momento da troca (BRT) ou None."""
    if d["status"] != "open": return None
    own = sorted((e for e in info.get("log") or [] if e.get("k") == "user_id" and e.get("t")), key=lambda e: e["t"])
    if not own: return None
    novo = str(own[-1].get("n") or "")
    if novo.isdigit() and users.get(int(novo)) == "Marketing": return None
    T = parse_utc(own[-1]["t"])
    if not T: return None
    for a in info.get("acts") or []:
        for k in ("add", "done_at"):
            t = parse_utc(a.get(k))
            if t and t > T: return None
    for e in info.get("log") or []:
        if e.get("k") == "stage_id" and e.get("t") and parse_utc(e["t"]) > T: return None
    return brt(T)


def model(cache):
    users = {int(k): NOME_EXIBICAO.get(int(k), v) for k, v in cache["users"].items()}
    labels = {int(k): v for k, v in cache["labels"].items()}
    per = cache["per_deal"]
    base = base_import_ids(cache["deals"], per)
    leads, excl = [], Counter()
    for d in cache["deals"]:
        title = (d.get("title") or "").strip()
        if TEST_RX.search(title) or TEST_RX.search(d.get("lost_reason") or ""):
            excl["teste"] += 1; continue
        info = per.get(str(d["id"])) or {"acts": [], "log": []}
        lb = [labels.get(i, str(i)) for i in (d.get("label_ids") or [])]
        if fora_b2c(title, lb):
            excl["pgbl"] += 1; continue
        owner = users.get(d.get("owner_id"), "Sem responsável")
        if owner == "Marketing": owner = "Sem consultor (Marketing)"
        # Cada atividade de contato CONCLUÍDA = 1 contato (pedido do usuário: A01 e A02 marcadas = 2 contatos,
        # mesmo concluídas no mesmo minuto). Pendentes não contam.
        contacts = sorted([contact_time(a), tipo_efetivo(a)]
                          for a in info["acts"] if a["done"] and a["type"] in CONTACT_TYPES and contact_time(a) and not a.get("auto"))
        # Reuniões MARCADAS: quando cada atividade de reunião foi criada (aberta ou concluída) = agendamento
        ra = sorted({brt(a["add"]) for a in info["acts"] if a.get("add") and eh_reuniao(a)})
        # faltas (no-show) concluídas: base do comparecimento às reuniões (Insights)
        noshow = sorted(contact_time(a) for a in info["acts"] if a["done"] and a["type"] == "no_show" and contact_time(a))
        crm = brt(d.get("add_time")); ent = info.get("ent")
        hist = stage_history(d, info["log"])
        reat = False
        moved = moved_into_alpha(d, info["log"], cache.get("stage_pipe") or {})
        fechado = brt(d.get("won_time") or d.get("lost_time"))
        if moved and fechado and fechado < moved[0]:
            # ganho/perdido em OUTRO funil e só depois arquivado no Alpha: o ciclo aconteceu antes da mudança,
            # então a entrada continua sendo a criação (senão o tempo até ganho/perda fica negativo)
            moved = None
        if moved:
            # Negócio que já existia em outro funil e foi (re)colocado no Alpha: a entrada é a chegada ao Alpha,
            # e os contatos do ciclo anterior não contam para este ciclo.
            entry, fonte = moved[0], f"Entrou no Funil Alpha vindo de {moved[1]} (criado no CRM em {crm[8:10]}/{crm[5:7]}/{crm[:4]})"
            contacts = [x for x in contacts if x[0] >= entry]
            noshow = [x for x in noshow if x >= entry]
            ra = [x for x in ra if x >= entry]
            hist = [x for x in hist if x[1] >= entry[:19]]  # jornada do ciclo atual (etapas de antes da volta ficam fora)
            reat = "base de relacionamento" in moved[1].lower()
        else:
            entry, fonte = (ent[0], ent[1]) if ent else (crm, "Criação no CRM")
            if contacts and contacts[0][0] < entry:  # houve contato antes: o lead já existia
                entry, fonte = contacts[0][0], "1º contato registrado (anterior à criação no CRM)"
        pend = sorted(a["due"] for a in info["acts"] if not a["done"] and a.get("due"))
        # Cadência: atividades pendentes (data de vencimento + assunto) só dos abertos -> bloco "Atividades em atraso"
        pv = sorted([a["due"], sem_pii(a.get("subj") or "")[:50], tipo_efetivo(a)] for a in info["acts"]
                    if not a["done"] and not a.get("deleted") and a.get("due")) if d["status"] == "open" else []
        leads.append({
            "id": d["id"], "n": sem_pii(title), "s": d["status"], "sg": d["stage_id"], "c": owner, "o": origem(title, lb), "lb": lb,
            "e": entry, "ec": crm, "ef": fonte, "b": 1 if (d["id"] in base or reat) else 0, "pk": info.get("pk") or [], "w": brt(d.get("won_time")), "l": brt(d.get("lost_time")),
            "lr": (d.get("lost_reason") or "").strip() or ("Sem motivo informado" if d["status"] == "lost" else None),
            "k": contacts, "ns": noshow, "ra": ra,
            "pa": len(pend), "nx": pend[0] if pend else None, "pv": pv,
            "h": hist, "pp": assumido_parado(d, info, users),
            "a1": inicio_contagem(entry, info["acts"]),
        })
        if not leads[-1]["a1"]: leads[-1].pop("a1")
    return dedupe(leads), excl


# Início da contagem do 1º contato (22/12/2026, pedido do usuário): a partir da 1ª atividade em DIA ÚTIL, não da entrada.
# No Pipedrive a A01 é criada na hora em que o lead entra (até no fim de semana); a automação "Cadência MQL - lead fora do
# horário" (n8n) só muda o VENCIMENTO dela para o próximo dia útil quando o lead entra depois das 18h ou no sábado/domingo.
# Então: vencimento da 1ª atividade criada no ciclo depois do dia da entrada -> a contagem começa nesse dia útil às
# INICIO_EXPEDIENTE; entrada em dia útil antes do expediente -> começa no expediente do mesmo dia; senão, na entrada.
INICIO_EXPEDIENTE = "08:00"


def inicio_contagem(entry, acts):
    """ISO BRT de onde começa a contar o 1º contato, ou None quando é a própria entrada."""
    if not entry: return None
    dia_e = date.fromisoformat(entry[:10])
    prox = dia_e + timedelta(days=1)
    while prox.weekday() >= 5: prox += timedelta(days=1)
    cand = sorted((brt(a["add"]), a.get("due")) for a in acts if a.get("add") and not a.get("deleted")
                  and brt(a["add"]) >= (datetime.fromisoformat(entry[:19]) - timedelta(minutes=10)).strftime("%Y-%m-%dT%H:%M:%S"))
    dia = dia_e
    fora = dia_e.weekday() >= 5 or entry[11:16] >= "18:00"   # mesma regra da automação: depois das 18h ou fim de semana
    if fora and cand and cand[0][1]:
        due = date.fromisoformat(cand[0][1][:10])
        if dia_e < due <= prox: dia = due            # só o empurrão da regra do dia útil (nunca um retorno agendado longe)
    if dia.weekday() >= 5: return None                # entrada no fim de semana sem atividade empurrada: fica a entrada
    ini = f"{dia.isoformat()}T{INICIO_EXPEDIENTE}:00"
    return ini if ini > entry[:19] else None


def dedupe(leads, window_days=14):
    """Uma pessoa = um lead POR CICLO. Negócios da mesma pessoa (e-mail/telefone) que entraram com até 14 dias de
    diferença são duplicidade do mesmo ciclo e viram um lead só (canônico: aberto/ganho antes de perdido; empate ->
    o mais recente; entrada = a mais antiga; contatos = união). Uma nova conversão depois disso é um ciclo novo e
    conta no período em que aconteceu (marcada como reincidente)."""
    par = {}
    def f(x):
        while par.setdefault(x, x) != x: x = par[x]
        return x
    for l in leads:
        for k in l["pk"]:
            a, b = f(("d", l["id"])), f(("k", k))
            if a != b: par[a] = b
    groups = {}
    for l in leads: groups.setdefault(f(("d", l["id"])), []).append(l)
    out = []
    for g in groups.values():
        g.sort(key=lambda l: l["e"])
        clusters = []
        for l in g:
            if clusters and (datetime.fromisoformat(l["e"]) - datetime.fromisoformat(clusters[-1][0]["e"])).total_seconds() <= window_days * 86400:
                clusters[-1].append(l)
            else:
                clusters.append([l])
        for i, cl in enumerate(clusters):
            # canônico: GANHO > aberto > perdido (um ganho nunca pode sumir dentro de um negócio aberto recriado depois)
            # entre perdidos, vale o ÚLTIMO a ser perdido (o negócio trabalhado; os outros costumam ser duplicados descartados)
            cl_sorted = sorted(cl, key=lambda l: ({"won": 2, "open": 1}.get(l["s"], 0), (l.get("l") or "") if l["s"] == "lost" else "", l["ec"] or ""), reverse=True)
            c = dict(cl_sorted[0])
            if len(cl) > 1:
                first = cl[0]
                c["e"] = first["e"]
                c.pop("a1", None)                       # início da contagem do 1º contato vem do negócio que entrou primeiro
                if first.get("a1"): c["a1"] = first["a1"]
                c["ef"] = first["ef"] if first is cl_sorted[0] else f"{first['ef']} — negócio anterior #{first['id']}"
                c["k"] = sorted(x for l in cl for x in l["k"])
                c["ns"] = sorted(x for l in cl for x in (l.get("ns") or []))
                c["ra"] = sorted({x for l in cl for x in (l.get("ra") or [])})
                c["b"] = min(l["b"] for l in cl)
                c["dd"] = [l["id"] for l in cl_sorted[1:]]
                # etiqueta Digital: se QUALQUER negócio do ciclo tinha, o lead é Digital (consultor que recria o negócio
                # sem a etiqueta não pode tirar o lead do B2C Digital nem da meta de MQL; caso real #55538 → #55625, 12/2026)
                dig = next((x for l in cl for x in (l.get("lb") or []) if str(x).strip().lower() == "digital"), None)
                if dig and not any(str(x).strip().lower() == "digital" for x in (c.get("lb") or [])):
                    c["lb"] = list(c.get("lb") or []) + [dig]
                if c["s"] == "open":
                    c["pv"] = sorted(x for l in cl if l["s"] == "open" for x in (l.get("pv") or []))
            if i > 0:
                prev = clusters[i - 1][0]
                c["re"] = prev["e"][:10]  # reincidente: já tinha entrado antes
                c["ef"] = c["ef"] + f" · reincidente (entrada anterior em {prev['e'][8:10]}/{prev['e'][5:7]}/{prev['e'][:4]})"
            c.pop("pk", None)
            out.append(c)
    return out


# ---------------------------------------------------------------- Meta Ads (investimento em mídia, SOMENTE LEITURA)
META_ACCOUNT = "act_451721936206114"   # Meu Patrimônio CA (única conta autorizada)
META_API = "https://graph.facebook.com/v26.0/"
META_DESDE = "2025-01-01"


def meta_token():
    """Token da Meta: segredo do Actions/.env (META_ACCESS_TOKEN) ou o login OAuth do Hermes (local). Nunca impresso."""
    t = env("META_ACCESS_TOKEN")
    if t: return t
    f = pathlib.Path(os.environ.get("LOCALAPPDATA", "")) / "hermes" / "mcp-tokens" / "meta-ads.json"
    if f.exists():
        try: return json.loads(f.read_text(encoding="utf-8"))["access_token"]
        except Exception: return None
    return None


def meta_get(path, tok, **q):
    q["access_token"] = tok
    url, rows = META_API + path + "?" + urllib.parse.urlencode(q), []
    while url:
        for tent in range(4):
            try:
                req = urllib.request.Request(url, headers={"User-Agent": "mp-dashboard/1.0"})
                d = json.loads(urllib.request.urlopen(req, timeout=120).read())
                break
            except urllib.error.HTTPError as e:
                if e.code in (400, 401, 403) or tent == 3: raise
                time.sleep(5 * (tent + 1))
            except Exception:
                if tent == 3: raise
                time.sleep(5 * (tent + 1))
        rows += d.get("data", [])
        url = (d.get("paging") or {}).get("next")
    return rows


def grupo_midia(nome):
    """Campanhas B2C da Meta, agrupadas pelo nome. B2B (MP PRO, lives, consultores) fica de fora (None)."""
    n = nome or ""
    b2c = re.search(r"\[B2C\]", n, re.I) or re.search(r"tr[ií]ade|diagn[oó]stico", n, re.I)
    if not b2c or re.search(r"\[B2B\]", n, re.I): return None
    if re.search(r"\bPGBL\b", n, re.I): return None   # 01/12/2026: PGBL fora do painel B2C (leads e investimento)
    if re.search(r"tr[ií]ade", n, re.I): return "trd"
    if re.search(r"diagn[oó]stico", n, re.I): return "diag"
    if re.search(r"\[ISCA\]", n, re.I): return "isca"
    return "outros"


def sync_midia(old):
    """Investimento diário por campanha (incremental: reprocessa os últimos 35 dias, que a Meta ainda ajusta)."""
    old = old or {}
    tok = meta_token()
    if not tok:
        return {**old, "erro": "sem token da Meta"}
    hoje = datetime.now(BRT).date()
    dias = old.get("dias") or {} if old.get("v") == 3 else {}   # v3 (26/11/2026): + leads e leads do pixel
    since = META_DESDE if not dias else (hoje - timedelta(days=35)).isoformat()
    try:
        rows = meta_get(f"{META_ACCOUNT}/insights", tok, level="campaign", time_increment=1, limit=500,
                        time_range=json.dumps({"since": since, "until": hoje.isoformat()}),
                        fields="campaign_id,campaign_name,spend,impressions,inline_link_clicks,actions")
        camps = {c["id"]: c for c in meta_get(f"{META_ACCOUNT}/campaigns", tok, limit=500,
                                               fields="id,name,effective_status")}
    except Exception as e:
        code = getattr(e, "code", None)
        return {**old, "erro": f"falha ao consultar a Meta ({code or type(e).__name__})"}
    dias = {k: v for k, v in dias.items() if k[:10] < since}
    nomes = dict(old.get("nomes") or {})
    for r in rows:
        cid = r["campaign_id"]; nomes[cid] = r["campaign_name"]
        act = {a["action_type"]: int(float(a["value"])) for a in r.get("actions") or []}
        dias[f"{r['date_start']}|{cid}"] = [int(round(float(r.get("spend") or 0) * 100)), int(r.get("impressions") or 0),
                                            int(r.get("inline_link_clicks") or 0), act.get("landing_page_view", 0),
                                            act.get("initiate_checkout", 0), act.get("purchase", 0), act.get("lead", 0),
                                            act.get("offsite_conversion.fb_pixel_lead", 0)]
    for cid, c in camps.items():
        if cid in nomes: nomes[cid] = c["name"]
    status = {cid: c.get("effective_status") for cid, c in camps.items()}
    return {"v": 3, "dias": dias, "nomes": nomes, "status": status, "erro": None,
            "atualizado_em": datetime.now(BRT).strftime("%Y-%m-%dT%H:%M:%S-03:00")}


def _brl_cent(s):
    """'Saldo disponível (R$1.234,56 BRL)' / 'Available balance (R$1,234.56 BRL)' -> centavos."""
    m = re.search(r"([\d][\d.,\s\u00a0]*)", (s or "").split("R$", 1)[-1])
    if not m: return None
    n = re.sub(r"[\s\u00a0]", "", m.group(1)).rstrip(".,")
    if re.search(r",\d{1,2}$", n): n = n.replace(".", "").replace(",", ".")      # 1.234,56
    elif re.search(r"\.\d{1,2}$", n): n = n.replace(",", "")                     # 1,234.56
    else: n = n.replace(".", "").replace(",", "")                                  # 10.000 / 10,000 (inteiro)
    try: return int(round(float(n) * 100))
    except ValueError: return None


def sync_meta_conta(old):
    """Saldo da conta de anúncios (pré-paga), gasto de hoje e dos últimos 60 dias (TODAS as campanhas, B2C e B2B:
    gastam do mesmo saldo) e recargas (PIX/boleto) pelo histórico de atividades. Uma foto do saldo por leitura
    (o painel atualiza de hora em hora). SOMENTE LEITURA."""
    old = old or {}
    tok = meta_token()
    if not tok: return {**old, "erro": "sem token da Meta"}
    agora = datetime.now(BRT); hoje = agora.date()
    try:
        q = urllib.parse.urlencode({"access_token": tok, "fields": "name,currency,account_status,balance,amount_spent,spend_cap,is_prepay_account,funding_source_details,disable_reason"})
        a = json.loads(urllib.request.urlopen(urllib.request.Request(META_API + META_ACCOUNT + "?" + q, headers={"User-Agent": "mp-dashboard/1.0"}), timeout=60).read())
        dias = meta_get(f"{META_ACCOUNT}/insights", tok, level="account", time_increment=1, fields="spend",
                        time_range=json.dumps({"since": (hoje - timedelta(days=60)).isoformat(), "until": hoje.isoformat()}))
        act = meta_get(f"{META_ACCOUNT}/activities", tok, limit=200, fields="event_type,event_time,extra_data",
                       since=(hoje - timedelta(days=120)).isoformat())
    except Exception as e:
        return {**old, "erro": f"falha ao consultar a Meta ({getattr(e, 'code', None) or type(e).__name__})"}
    fs = a.get("funding_source_details") or {}
    saldo = _brl_cent(fs.get("display_string"))
    cap, gasto_total = int(a.get("spend_cap") or 0), int(a.get("amount_spent") or 0)
    if saldo is None and cap: saldo = max(0, cap - gasto_total)
    rec = []
    for x in act:
        if x.get("event_type") != "funding_event_successful": continue
        try: ex = json.loads(x.get("extra_data") or "{}")
        except ValueError: ex = {}
        ts = datetime.fromisoformat(x["event_time"].replace("+0000", "+00:00")).astimezone(BRT)
        rec.append([ts.strftime("%Y-%m-%dT%H:%M"), int(ex.get("amount") or 0), ex.get("network_id") or ""])
    gd = {r["date_start"]: int(round(float(r.get("spend") or 0) * 100)) for r in dias}
    fotos = dict(old.get("fotos") or {})
    if saldo is not None: fotos[agora.strftime("%Y-%m-%dT%H:%M")] = saldo
    corte = (hoje - timedelta(days=60)).isoformat()
    fotos = {k: v for k, v in fotos.items() if k >= corte}
    return {"saldo": saldo, "pre_pago": bool(a.get("is_prepay_account")), "status": a.get("account_status"), "motivo": a.get("disable_reason"),
            "moeda": a.get("currency"), "nome": a.get("name"), "limite": cap or None, "gasto_total": gasto_total,
            "gasto_hoje": gd.get(hoje.isoformat(), 0), "dias": sorted([k, v] for k, v in gd.items()),
            "recargas": sorted(rec), "fotos": fotos, "erro": None, "lido_em": agora.strftime("%Y-%m-%dT%H:%M:%S-03:00")}


def meta_conta_payload(m):
    if not m: return {"erro": "sem dados"}
    out = {k: m.get(k) for k in ("saldo", "pre_pago", "status", "motivo", "moeda", "limite", "gasto_hoje", "dias", "recargas", "erro", "lido_em")}
    out["fotos"] = sorted([k, v] for k, v in (m.get("fotos") or {}).items())
    return out


def midia_payload(m):
    """Só campanhas B2C. Investimento em CENTAVOS (inteiro) para a soma ser exata no dashboard e na auditoria."""
    if not m or not m.get("dias"):
        return {"camps": [], "dias": [], "atualizado_em": None, "erro": (m or {}).get("erro") or "sem dados"}
    camps, idx, dias = [], {}, []
    for key in sorted(m["dias"]):
        day, cid = key.split("|")
        g = grupo_midia(m["nomes"].get(cid, ""))
        v = m["dias"][key]
        if g is None or not any(v): continue
        if cid not in idx:
            idx[cid] = len(camps)
            camps.append({"id": cid, "nome": m["nomes"].get(cid, cid), "grupo": g, "status": (m.get("status") or {}).get(cid)})
        dias.append([day, idx[cid]] + v[:3])
    return {"camps": camps, "dias": dias, "atualizado_em": m.get("atualizado_em"), "erro": m.get("erro")}

# ---------------------------------------------------------------- GA4 (propriedade "Meu Patrimônio - B2C", SOMENTE LEITURA)
# Conta de serviço com papel Leitor. A chave vai CIFRADA (PAINEL_SENHA) em fontes/ga4_sa.enc.json:
#   python painel.py ga4-import <chave.json>      (guarda só client_email, private_key e token_uri)
# Localmente também lê GA4_SA_FILE (caminho do JSON) se existir. O token de acesso é um JWT assinado pelo node (sem libs).
GA4_PROP = "510377730"
GA4_DESDE = "2026-08-01"      # início das campanhas B2C atuais (mesmo corte do acumulado das Metas)
GA4_ENC = ROOT / "fontes" / "ga4_sa.enc.json"
GA4_EVENTOS = ["form_start", "generate_lead"]
GA4_HOST_DEV = re.compile(r"^(localhost|127\.0\.0\.1)$|\.(lovable\.app|replit\.app|replit\.dev)$", re.I)
_JWT_JS = ("const c=require('crypto');let s='';process.stdin.on('data',d=>s+=d).on('end',()=>{const {k,h,p}=JSON.parse(s);"
           "const b=x=>Buffer.from(JSON.stringify(x)).toString('base64url');const u=b(h)+'.'+b(p);"
           "process.stdout.write(u+'.'+c.sign('RSA-SHA256',Buffer.from(u),k).toString('base64url'))})")


def ga4_sa():
    f = env("GA4_SA_FILE")
    if f and pathlib.Path(f).exists():
        return json.loads(pathlib.Path(f).read_text(encoding="utf-8"))
    if GA4_ENC.exists():
        return json.loads(crypt("dec", GA4_ENC.read_bytes()))
    return None


def ga4_import(arq):
    sa = json.loads(pathlib.Path(arq).read_text(encoding="utf-8"))
    mini = {k: sa[k] for k in ("client_email", "private_key", "token_uri")}
    GA4_ENC.parent.mkdir(exist_ok=True)
    GA4_ENC.write_bytes(crypt("enc", json.dumps(mini).encode()))
    print("ok: chave do GA4 cifrada em", GA4_ENC.relative_to(ROOT))


def ga4_token(sa):
    agora = int(time.time())
    pl = {"iss": sa["client_email"], "scope": "https://www.googleapis.com/auth/analytics.readonly",
          "aud": sa.get("token_uri") or "https://oauth2.googleapis.com/token", "iat": agora, "exp": agora + 3000}
    r = subprocess.run([node_bin(), "-e", _JWT_JS], input=json.dumps({"k": sa["private_key"], "h": {"alg": "RS256", "typ": "JWT"}, "p": pl}).encode(),
                       capture_output=True)
    if r.returncode: raise RuntimeError("falha ao assinar o token do GA4")
    body = urllib.parse.urlencode({"grant_type": "urn:ietf:params:oauth:grant-type:jwt-bearer", "assertion": r.stdout.decode()}).encode()
    d = json.loads(urllib.request.urlopen(urllib.request.Request(pl["aud"], data=body), timeout=60).read())
    return d["access_token"]


def ga4_report(tok, de, ate, dims, mets, eventos=None):
    """runReport paginado. Devolve [[dims...] + [métricas...]] com a data em AAAA-MM-DD."""
    url = f"https://analyticsdata.googleapis.com/v1beta/properties/{GA4_PROP}:runReport"
    out, off = [], 0
    while True:
        body = {"dateRanges": [{"startDate": de, "endDate": ate}], "dimensions": [{"name": d} for d in dims],
                "metrics": [{"name": m} for m in mets], "limit": 100000, "offset": off}
        if eventos: body["dimensionFilter"] = {"filter": {"fieldName": "eventName", "inListFilter": {"values": eventos}}}
        req = urllib.request.Request(url, data=json.dumps(body).encode(), headers={"Authorization": "Bearer " + tok, "Content-Type": "application/json"})
        for tent in range(3):
            try:
                d = json.loads(urllib.request.urlopen(req, timeout=120).read()); break
            except urllib.error.HTTPError as e:
                if e.code in (400, 401, 403) or tent == 2: raise
                time.sleep(5 * (tent + 1))
        for r in d.get("rows") or []:
            dv = [x.get("value", "") for x in r["dimensionValues"]]
            if dims[0] == "date": dv[0] = f"{dv[0][:4]}-{dv[0][4:6]}-{dv[0][6:]}"
            out.append(dv + [float(x.get("value") or 0) for x in r["metricValues"]])
        off += 100000
        if off >= int(d.get("rowCount") or 0): return out


def ga4_host(h):
    h = (h or "").lower()
    if h.startswith("www."): h = h[4:]
    if h.endswith(".translate.goog"): h = h.split(".translate.goog")[0].replace("-", ".")
    return h


def sync_ga4(old):
    """Sessões e eventos por dia × origem/UTM/página. Incremental: refaz os 4 últimos dias (o GA4 ainda consolida)."""
    old = old or {}
    sa = ga4_sa()
    if not sa: return {**old, "erro": "sem a chave do GA4"}
    hoje = datetime.now(BRT).date()
    tem = old.get("v") == 2 and old.get("t")   # v2 (27/11/2026): página de entrada com origem/mídia (o filtro de canal vale nela)
    since = GA4_DESDE if not tem else (hoje - timedelta(days=4)).isoformat()
    D7 = ["date", "sessionSource", "sessionMedium", "sessionCampaignName", "sessionManualAdContent", "sessionManualTerm", "hostName", "deviceCategory"]
    try:
        tok = ga4_token(sa)
        T = ga4_report(tok, since, hoje.isoformat(), D7, ["sessions", "engagedSessions", "newUsers", "userEngagementDuration"])
        E = ga4_report(tok, since, hoje.isoformat(), D7 + ["eventName"], ["eventCount"], GA4_EVENTOS)
        DL = ["date", "hostName", "landingPage", "sessionSource", "sessionMedium"]
        L = ga4_report(tok, since, hoje.isoformat(), DL, ["sessions", "engagedSessions", "newUsers", "userEngagementDuration"])
        LE = ga4_report(tok, since, hoje.isoformat(), DL + ["eventName"], ["eventCount"], GA4_EVENTOS)
        try:
            req = urllib.request.Request(f"https://analyticsadmin.googleapis.com/v1beta/properties/{GA4_PROP}/keyEvents", headers={"Authorization": "Bearer " + tok})
            chave = sorted(k["eventName"] for k in json.loads(urllib.request.urlopen(req, timeout=60).read()).get("keyEvents") or [])
        except Exception:
            chave = old.get("key_events") or []
    except Exception as e:
        return {**old, "erro": f"falha ao consultar o GA4 ({getattr(e, 'code', None) or type(e).__name__})"}
    ev = {n: i for i, n in enumerate(GA4_EVENTOS)}
    t = {}
    for r in T:
        k = "|".join(r[:8]); t[k] = [int(r[8]), int(r[9]), int(r[10]), int(round(r[11])), 0, 0]
    for r in E:
        k = "|".join(r[:8]); x = t.setdefault(k, [0, 0, 0, 0, 0, 0]); x[4 + ev[r[8]]] += int(r[9])
    lp = {}
    for r in L:
        k = "|".join(r[:5]); lp[k] = [int(r[5]), int(r[6]), int(r[7]), int(round(r[8])), 0, 0]
    for r in LE:
        k = "|".join(r[:5]); x = lp.setdefault(k, [0, 0, 0, 0, 0, 0]); x[4 + ev[r[5]]] += int(r[6])
    velho_t = {k: v for k, v in (old.get("t") or {}).items() if tem and k[:10] < since}
    velho_lp = {k: v for k, v in (old.get("lp") or {}).items() if tem and k[:10] < since}
    return {"v": 2, "t": {**velho_t, **t}, "lp": {**velho_lp, **lp}, "key_events": chave, "erro": None,
            "atualizado_em": datetime.now(BRT).strftime("%Y-%m-%dT%H:%M:%S-03:00")}


def ga4_payload(g, midia=None):
    """Tabelas compactas (strings num dicionário `s`, linhas com índices). Hosts de teste (localhost, previews) saem.
    t:  [dia, origem, mídia, campanha, conteúdo(criativo), termo(público), host, dispositivo, sessões, engajadas, novos, seg_engajado, inícios_form, leads]
    lp: [dia, host, página, origem, mídia, sessões, engajadas, novos, seg_engajado, inícios_form, leads]  (páginas com < 15 sessões no total viram '(outras páginas)')
    meta: investimento Meta B2C por dia e campanha + visitas à página e leads (para custo por lead do site)."""
    if not g or not g.get("t"):
        return {"t": [], "lp": [], "s": [], "erro": (g or {}).get("erro") or "sem dados", "atualizado_em": (g or {}).get("atualizado_em")}
    S, ix = [], {}
    def si(x):
        if x not in ix: ix[x] = len(S); S.append(x)
        return ix[x]
    t = []
    for k in sorted(g["t"]):
        d = k.split("|"); h = ga4_host(d[6])
        if GA4_HOST_DEV.search(h): continue
        t.append([d[0]] + [si(x) for x in d[1:6]] + [si(h), si(d[7])] + g["t"][k])
    tot = Counter()
    lead_pg = Counter()
    for k, v in g["lp"].items():
        d = k.split("|"); tot[(ga4_host(d[1]), d[2])] += v[0]; lead_pg[(ga4_host(d[1]), d[2])] += v[5]
    lp, agg = [], {}
    for k in sorted(g["lp"]):
        d = k.split("|"); h = ga4_host(d[1])
        if GA4_HOST_DEV.search(h): continue
        pg = d[2] if tot[(h, d[2])] >= 15 or lead_pg[(h, d[2])] else "(outras páginas)"
        a = agg.setdefault((d[0], h, pg, d[3], d[4]), [0, 0, 0, 0, 0, 0])
        for i, v in enumerate(g["lp"][k]): a[i] += v
    for (dia, h, pg, src, med), v in sorted(agg.items()): lp.append([dia, si(h), si(pg), si(src), si(med)] + v)
    meta = {"camps": [], "dias": []}
    if midia and midia.get("dias"):
        ci = {}
        for key in sorted(midia["dias"]):
            day, cid = key.split("|"); v = midia["dias"][key]
            if day < GA4_DESDE: continue
            gr = grupo_midia(midia["nomes"].get(cid, ""))
            if gr is None or not v[0]: continue
            if cid not in ci: ci[cid] = len(meta["camps"]); meta["camps"].append({"nome": midia["nomes"].get(cid, cid), "grupo": gr})
            meta["dias"].append([day, ci[cid], v[0], v[2], v[3], v[6] if len(v) > 6 else 0, v[7] if len(v) > 7 else 0])
    return {"s": S, "t": t, "lp": lp, "meta": meta, "desde": GA4_DESDE, "key_events": g.get("key_events") or [],
            "eventos": GA4_EVENTOS, "atualizado_em": g.get("atualizado_em"), "erro": g.get("erro")}


IG_SEG_DESDE = "2026-11-01"   # campanhas de seguidores: a 1ª começou em dez/2026; a releitura é barata (1 chamada por vez)
IG_SEG_USER = (("gabriel", "gabriel.meupatrimonio"), ("renan", "renanlimacfp"), ("rede", "rede.meupatrimonio"),
               ("nacional", "meupatrimonio.nacional"), ("meu patrim", "meupatrimonio.nacional"))


def ig_seg_user(nome):
    """Perfil do Instagram a que uma campanha de seguidores pertence (pelo nome: '[B2C] Gabriel - Seguidores IG - Perfil')."""
    n = (nome or "").lower()
    for chave, user in IG_SEG_USER:
        if chave in n: return user
    return None


def sync_ig_seg(old):
    """Campanhas da Meta com intenção de SEGUIDORES (objetivo Engajamento > Perfil do Instagram): investimento, impressões,
    alcance e visitas ao perfil por dia. A Meta não informa quantos seguidores cada anúncio trouxe; o painel cruza essas
    visitas com os novos seguidores do perfil (API do Instagram). SOMENTE LEITURA."""
    old = old or {}
    tok = meta_token()
    if not tok: return {**old, "erro": "sem token da Meta"}
    ate = datetime.now(BRT).strftime("%Y-%m-%d")
    try:
        camps = {c["id"]: c for c in meta_get(f"{META_ACCOUNT}/campaigns", tok, limit=200, fields="id,name,objective,effective_status,created_time")
                 if re.search(r"seguidor", c.get("name") or "", re.I)}
        rows = meta_get(f"{META_ACCOUNT}/insights", tok, level="campaign", time_increment=1, limit=500,
                        time_range=json.dumps({"since": IG_SEG_DESDE, "until": ate}),
                        filtering=json.dumps([{"field": "campaign.name", "operator": "CONTAIN", "value": "Seguidores"}]),
                        fields="campaign_id,campaign_name,spend,impressions,reach,inline_link_clicks,results")
    except Exception as e:
        return {**old, "erro": f"falha ao consultar a Meta ({getattr(e, 'code', None) or type(e).__name__})"}
    por = {}
    for r in rows:
        cid = r.get("campaign_id")
        c = camps.get(cid) or {"name": r.get("campaign_name")}
        visitas = 0
        for x in r.get("results") or []:
            if x.get("indicator") == "profile_visit_view":
                visitas += sum(int(float(v.get("value") or 0)) for v in x.get("values") or [])
        d = por.setdefault(cid, {"id": cid, "nome": c.get("name"), "user": ig_seg_user(c.get("name")), "status": c.get("effective_status"),
                                 "criada": (c.get("created_time") or "")[:10], "dias": []})
        d["dias"].append([r["date_start"], int(round(float(r.get("spend") or 0) * 100)), int(r.get("impressions") or 0),
                          int(r.get("reach") or 0), visitas, int(r.get("inline_link_clicks") or 0)])
    for cid, c in camps.items():   # campanha criada e ainda sem veiculação também aparece (status)
        por.setdefault(cid, {"id": cid, "nome": c.get("name"), "user": ig_seg_user(c.get("name")), "status": c.get("effective_status"),
                             "criada": (c.get("created_time") or "")[:10], "dias": []})
        por[cid]["status"] = c.get("effective_status")
    for c in por.values(): c["dias"].sort()
    # 15/12/2026 (pedido do usuário "teve campanha de seguidor usando os conteúdos"): desempenho por CRIATIVO.
    # Os criativos são publicações de ANÚNCIO (media_product_type AD, "dark post"): reaproveitam o vídeo de um reel
    # do feed, mas a Meta trata como post separado — por isso não entram nos números do post orgânico nem nas médias
    # por post, só nos totais diários do perfil (balde AD).
    img_old = {a["id"]: a.get("img") for c in (old.get("camps") or []) for a in (c.get("ads") or []) if a.get("img")}
    try:
        crs = {a["id"]: (a.get("creative") or {}) for a in meta_get(f"{META_ACCOUNT}/ads", tok, limit=300,
               fields="id,creative{instagram_permalink_url,effective_instagram_media_id,thumbnail_url}")}
        ar = meta_get(f"{META_ACCOUNT}/insights", tok, level="ad", time_increment=1, limit=500,
                      time_range=json.dumps({"since": IG_SEG_DESDE, "until": ate}),
                      filtering=json.dumps([{"field": "campaign.name", "operator": "CONTAIN", "value": "Seguidores"}]),
                      fields="ad_id,ad_name,campaign_id,spend,impressions,reach,results,actions,video_play_actions")
    except Exception:
        ar, crs = [], {}
    ads = {}
    for r in ar:
        c = por.get(r.get("campaign_id"))
        if not c: continue
        act = {a["action_type"]: int(float(a["value"])) for a in r.get("actions") or []}
        vis = 0
        for x in r.get("results") or []:
            if x.get("indicator") == "profile_visit_view":
                vis += sum(int(float(v.get("value") or 0)) for v in x.get("values") or [])
        k = (r.get("campaign_id"), r.get("ad_id"))
        a = ads.get(k)
        if a is None:
            cr = crs.get(r.get("ad_id")) or {}
            img = img_old.get(r.get("ad_id"))
            if img is None and cr.get("thumbnail_url"):
                img = ig_foto(cr["thumbnail_url"], lado=160)
            a = ads[k] = {"id": r.get("ad_id"), "nome": r.get("ad_name"), "perma": cr.get("instagram_permalink_url"),
                          "media_id": cr.get("effective_instagram_media_id"), "img": img, "dias": []}
            c.setdefault("ads", []).append(a)
        # [dia, investimento ¢, impressões, alcance, visitas ao perfil, plays, curtidas, comentários, compart., salvos]
        a["dias"].append([r["date_start"], int(round(float(r.get("spend") or 0) * 100)), int(r.get("impressions") or 0),
                          int(r.get("reach") or 0), vis, sum(int(float(x["value"])) for x in r.get("video_play_actions") or []),
                          act.get("onsite_conversion.post_net_like", act.get("post_reaction", 0)),
                          act.get("onsite_conversion.post_net_comment", act.get("comment", 0)),
                          act.get("post", 0), act.get("onsite_conversion.post_net_save", 0)])
    for c in por.values():
        for a in c.setdefault("ads", []): a["dias"].sort()
        c["ads"].sort(key=lambda a: -sum(x[1] for x in a["dias"]))
    return {"camps": sorted((c for c in por.values() if c["user"]), key=lambda c: c["criada"]), "erro": None,
            "atualizado_em": datetime.now(BRT).strftime("%Y-%m-%dT%H:%M:%S-03:00")}


def sync_ig_ads(old):
    """Lado PAGO das publicações do Instagram usadas em anúncio ("usar publicação existente" no Gerenciador).
    Soma todos os anúncios que apontam para o mesmo post (effective_instagram_media_id); o ig_payload junta com o
    post orgânico para o painel separar total × pago × orgânico. Dark posts (criativo que só existe como anúncio)
    têm um ID próprio que não bate com post nenhum do perfil e ficam de fora na junção. SOMENTE LEITURA."""
    old = old or {}
    tok = meta_token()
    if not tok: return {**old, "erro": "sem token da Meta"}
    try:
        ads = meta_get(f"{META_ACCOUNT}/ads", tok, limit=250, fields="id,creative{effective_instagram_media_id}")
        rows = meta_get(f"{META_ACCOUNT}/insights", tok, level="ad", limit=500, date_preset="maximum",
                        fields="ad_id,spend,impressions,reach,actions,video_play_actions")
    except Exception as e:
        return {**old, "erro": f"falha ao consultar a Meta ({getattr(e, 'code', None) or type(e).__name__})"}
    ad2post = {a["id"]: (a.get("creative") or {}).get("effective_instagram_media_id") for a in ads}
    posts = {}
    for r in rows:
        mid = ad2post.get(r.get("ad_id"))
        if not mid: continue
        act = {a["action_type"]: int(float(a["value"])) for a in r.get("actions") or []}
        p = posts.setdefault(mid, {"inv": 0, "reach": 0, "impr": 0, "vv": 0, "likes": 0, "com": 0, "shares": 0, "saves": 0, "ads": 0})
        p["inv"] += int(round(float(r.get("spend") or 0) * 100))          # centavos, como no resto do painel
        p["reach"] += int(r.get("reach") or 0); p["impr"] += int(r.get("impressions") or 0)
        p["vv"] += sum(int(float(a["value"])) for a in r.get("video_play_actions") or [])
        p["likes"] += act.get("onsite_conversion.post_net_like", act.get("post_reaction", 0))   # líquido (desconta descurtidas)
        p["com"] += act.get("onsite_conversion.post_net_comment", act.get("comment", 0))
        p["shares"] += act.get("post", 0)
        p["saves"] += act.get("onsite_conversion.post_net_save", act.get("onsite_conversion.post_save", 0))
        p["ads"] += 1
    return {"posts": posts, "erro": None, "atualizado_em": datetime.now(BRT).strftime("%Y-%m-%dT%H:%M:%S-03:00")}


# ---------------------------------------------------------------- MP PRO (Kiwify + Meta Perpétuo, SOMENTE LEITURA)
KIWIFY_API = "https://public-api.kiwify.com/v1"
MPPRO_PRODUTO = "5243d100-6347-11f1-9029-d1b5a9444144"   # MP PRO (club, R$ 49/mês, Janela Fundadora)
FORMACAO_PRODUTO = "a35d7750-16fb-11f1-834f-21c1163effb3"  # MP PRO - Formação de Consultores de Investimentos (venda avulsa)
FORMACAO_DESDE = "2026-03-01"
MPPRO_DESDE = "2026-07-01"
KIWIFY_ENV = pathlib.Path(os.environ.get("LOCALAPPDATA", "")) / "hermes" / "profiles" / "apine" / ".env"


def kiwify_cfg(name):
    v = env(name)
    if v: return v
    if KIWIFY_ENV.exists():
        for l in KIWIFY_ENV.read_text(encoding="utf-8", errors="replace").splitlines():
            if l.startswith(name + "="): return l.split("=", 1)[1].strip().strip('"').strip("'")


def kiwify_get(path, tok, **q):
    url = KIWIFY_API + path + "?" + urllib.parse.urlencode(q)
    for tent in range(4):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "mp-dashboard/1.0", "Authorization": "Bearer " + tok,
                                                       "x-kiwify-account-id": kiwify_cfg("KIWIFY_ACCOUNT_ID")})
            return json.loads(urllib.request.urlopen(req, timeout=90).read())
        except urllib.error.HTTPError as e:
            if e.code in (400, 401, 403, 404) or tent == 3: raise
            time.sleep(8 * (tent + 1))
        except Exception:
            if tent == 3: raise
            time.sleep(8 * (tent + 1))


_KIW_TOK = {}


def kiwify_token():
    """Token OAuth da Kiwify, reaproveitado no mesmo processo (a Kiwify devolve 429 se pedir token a cada consulta)."""
    if _KIW_TOK.get("exp", 0) > time.time(): return _KIW_TOK["tok"]
    cid, sec = kiwify_cfg("KIWIFY_CLIENT_ID"), kiwify_cfg("KIWIFY_CLIENT_SECRET")
    if not (cid and sec and kiwify_cfg("KIWIFY_ACCOUNT_ID")): raise RuntimeError("sem credenciais da Kiwify")
    body = urllib.parse.urlencode({"client_id": cid, "client_secret": sec}).encode()
    for tent in range(3):
        try:
            r = json.loads(urllib.request.urlopen(urllib.request.Request(KIWIFY_API + "/oauth/token", data=body, method="POST",
                headers={"User-Agent": "mp-dashboard/1.0", "Content-Type": "application/x-www-form-urlencoded"}), timeout=60).read())
            break
        except urllib.error.HTTPError as e:
            if e.code != 429 or tent == 2: raise
            time.sleep(20 * (tent + 1))
    _KIW_TOK.update(tok=r["access_token"], exp=time.time() + min(int(r.get("expires_in") or 3600), 3600) - 120)
    return _KIW_TOK["tok"]


def kiwify_sales(produto=MPPRO_PRODUTO, desde=MPPRO_DESDE):
    """Todos os pedidos de um produto (padrão: MP PRO). Janelas de 90 dias; end_date é EXCLUSIVO (a próxima janela começa nele)."""
    tok = kiwify_token()
    ini, fim, out = datetime.fromisoformat(desde).date(), datetime.now(BRT).date() + timedelta(days=2), {}
    while ini < fim:
        e = min(ini + timedelta(days=90), fim); page = 1
        while True:
            d = kiwify_get("/sales", tok, start_date=ini.isoformat(), end_date=e.isoformat(), product_id=produto,
                           page_size=100, page_number=page, view_full_sale_details="true").get("data") or []
            for x in d: out[x["id"]] = x
            if len(d) < 100: break
            page += 1; time.sleep(0.7)
        ini = e
    return list(out.values())


def _brt(ts):
    return datetime.fromisoformat(ts.replace("Z", "+00:00")).astimezone(BRT).strftime("%Y-%m-%dT%H:%M:%S") if ts else None


def _mes_seguinte(day):
    y, m, d = int(day[:4]), int(day[5:7]) + 1, int(day[8:10])
    if m > 12: y, m = y + 1, 1
    ult = (datetime(y + (m == 12), m % 12 + 1, 1) - timedelta(days=1)).day
    return f"{y:04d}-{m:02d}-{min(d, ult):02d}"


def _bruto(x):
    """Preço do produto (sem os juros do parcelamento, que o comprador paga à Kiwify): bruto − taxa = líquido."""
    pg = x.get("payment") or {}
    return int(pg.get("product_base_price") or pg.get("charge_amount") or 0)


SB_URL, SB_KEY = "https://cxbgpbibbxfhvdfhyvpx.supabase.co", "sb_publishable_-BoisE7eh2RStAF9m5H1Ug_MYPKiNa1"


def mppro_sb_token():
    """Token de leitura do status oficial no Supabase: derivado da PAINEL_SENHA (já existe no Actions, sem mexer no workflow).
    O hash dele fica em private.painel_tokens (ops/kiwify_webhook_setup.py setup); trocar a senha exige rodar o setup de novo."""
    s = env("PAINEL_SENHA")
    return hashlib.sha256(("mppro-oficial|" + s).encode()).hexdigest() if s else None


def mppro_status_oficial():
    """Status OFICIAL das assinaturas (webhook da Kiwify -> Supabase; a API pública não expõe assinaturas).
    Devolve [{email_hash, status, canceled_at, access_until, ...}] ou None se indisponível (o painel cai na regra dos pagamentos)."""
    tok = mppro_sb_token()
    if not tok: return None
    try:
        req = urllib.request.Request(SB_URL + "/rest/v1/rpc/mppro_assinaturas_painel", data=b"{}", method="POST",
            headers={"apikey": SB_KEY, "Content-Type": "application/json", "x-painel-token": tok, "User-Agent": "mp-dashboard/1.0"})
        return json.loads(urllib.request.urlopen(req, timeout=60).read())
    except Exception:
        return None


def _dia_brt(ts):
    return _brt(ts)[:10] if ts else None


def mppro_oficial(sales, oficial):
    """Por cliente (índice igual ao de mppro_pedidos): [status, nº assinaturas ativas, cancelada em, acesso até].
    status: ativo | pendente (cobrança recusada, aguardando) | cancelou | encerrada. Só hash do e-mail é cruzado."""
    if oficial is None: return None
    por = {}
    for s in oficial: por.setdefault(s["email_hash"], []).append(s)
    out, vistos = {}, []
    for x in sorted(sales, key=lambda x: (_brt(x.get("approved_date") if x.get("status") != "refused" else x.get("created_at")) or _brt(x.get("created_at")) or "", x["id"])):
        if x.get("status") not in ("paid", "refunded", "refused", "waiting_payment"): continue
        c = x["customer"]; key = (c.get("email") or c.get("id") or "").strip().lower()
        if key not in vistos: vistos.append(key)
    for ci, key in enumerate(vistos):
        ss = por.get(hashlib.sha256(key.encode()).hexdigest())
        if not ss: continue
        at = [s for s in ss if s["status"] == "active"]; pe = [s for s in ss if s["status"] == "waiting_payment"]
        ult = max(ss, key=lambda s: s.get("canceled_at") or s.get("access_until") or "")
        st = "ativo" if at else "pendente" if pe else "cancelou"
        out[ci] = [st, len(at), _dia_brt(ult.get("canceled_at")) if not at and not pe else None,
                   _dia_brt((pe[0] if pe and not at else ult).get("access_until")) if not at else None]
    return out


def mppro_pedidos(sales, avulsas=()):
    """Pedidos -> payload. Assinatura reconstruída por cliente (a API não expõe assinaturas): um pagamento novo
    entra na assinatura cujo último pagamento foi há 20+ dias (a de vencimento mais antigo); senão abre outra
    assinatura (cliente com duas assinaturas paralelas). E-mail só serve de chave e NÃO vai para o payload."""
    cli, nomes, pedidos, subs, nsub = {}, [], [], {}, 0
    rows = []
    for x in sales:
        st = x.get("status")
        if st not in ("paid", "refunded", "refused", "waiting_payment"): continue
        ts = _brt(x.get("approved_date") if st != "refused" else x.get("created_at")) or _brt(x.get("created_at"))
        rows.append((ts, x))
    rows.sort(key=lambda r: (r[0], r[1]["id"]))
    for ts, x in rows:
        c = x["customer"]
        key = (c.get("email") or c.get("id") or "").strip().lower()
        if key not in cli: cli[key] = len(nomes); nomes.append(None)
        ci = cli[key]; nomes[ci] = sem_pii((c.get("name") or "").strip()) or "(sem nome)"
        st, sub = {"waiting_payment": "waiting"}.get(x["status"], x["status"]), -1   # waiting = cobrança em andamento (Pix)
        if st in ("paid", "refunded"):
            day = ts[:10]
            cand = [s for s in subs.setdefault(ci, []) if (datetime.fromisoformat(day) - datetime.fromisoformat(s[1])).days >= 20]
            if cand:
                s = min(cand, key=lambda s: (_mes_seguinte(s[1]), s[0])); s[1] = day; sub = s[0]
            else:
                sub = nsub; subs[ci].append([nsub, day]); nsub += 1
        pg = x.get("payment") or {}
        pedidos.append([ts, ci, sub, st, "pix" if "pix" in (x.get("payment_method") or "") else "cartao",
                        _bruto(x), int(pg.get("fee") or 0), int(x.get("net_amount") or pg.get("net_amount") or 0),
                        x.get("card_rejection_reason") or None, _brt(x.get("refunded_at"))])
    # Formação de Consultores: venda avulsa (não é assinatura) -> só soma na receita
    av = []
    for x in avulsas:
        if x.get("status") not in ("paid", "refunded"): continue
        c = x["customer"]; key = (c.get("email") or c.get("id") or "").strip().lower()
        if key not in cli: cli[key] = len(nomes); nomes.append((c.get("name") or "").strip() or "(sem nome)")
        pg = x.get("payment") or {}
        av.append([_brt(x.get("approved_date") or x.get("created_at")), cli[key], x["status"],
                   "pix" if "pix" in (x.get("payment_method") or "") else "cartao", _bruto(x), int(pg.get("fee") or 0),
                   int(x.get("net_amount") or pg.get("net_amount") or 0), _brt(x.get("refunded_at")), int(x.get("installments") or 1)])
    av.sort(key=lambda r: r[0])
    return {"clientes": nomes, "pedidos": pedidos, "avulsos": av}


def eh_perpetuo(nome):
    return bool(re.search(r"mp\s*pro", nome or "", re.I) and re.search(r"perp[eé]tuo", nome or "", re.I))


def mppro_payload(midia, old):
    """MP PRO = Kiwify (vendas/assinantes) + Meta só das campanhas 'MP PRO ... Perpétuo'. Falha numa fonte mantém o último dado."""
    out = dict(old or {})
    try:
        vendas = kiwify_sales()
        out.update(mppro_pedidos(vendas, kiwify_sales(FORMACAO_PRODUTO, FORMACAO_DESDE))); out["erro_kiwify"] = None
        of = mppro_oficial(vendas, mppro_status_oficial())
        if of is not None:   # se o Supabase falhar, mantém o último status oficial conhecido
            out["oficial"] = {str(k): v for k, v in of.items()}
            out["oficial_em"] = datetime.now(BRT).strftime("%Y-%m-%dT%H:%M:%S-03:00")
        out["kiwify_em"] = datetime.now(BRT).strftime("%Y-%m-%dT%H:%M:%S-03:00")
    except Exception as e:
        out["erro_kiwify"] = f"falha ao consultar a Kiwify ({getattr(e, 'code', None) or type(e).__name__})"
    camps, idx, dias = [], {}, []
    for key in sorted((midia or {}).get("dias") or {}):
        day, cid = key.split("|")
        nome = midia["nomes"].get(cid, "")
        v = midia["dias"][key]
        if not eh_perpetuo(nome) or not any(v): continue
        if cid not in idx:
            idx[cid] = len(camps); camps.append({"id": cid, "nome": nome, "status": (midia.get("status") or {}).get(cid)})
        dias.append([day, idx[cid]] + (list(v) + [0, 0, 0])[:6])
    out["midia"] = {"camps": camps, "dias": dias, "atualizado_em": (midia or {}).get("atualizado_em"), "erro": (midia or {}).get("erro")}
    out.setdefault("clientes", []); out.setdefault("pedidos", []); out.setdefault("avulsos", [])
    return out


# ---------------------------------------------------------------- Instagram (Meta Graph API, SOMENTE LEITURA)
IG_CONTAS = [("17841444843479536", "meupatrimonio.nacional", "Meu Patrimônio"),
             ("17841435917222082", "rede.meupatrimonio", "Rede Meu Patrimônio"),
             ("17841425597508477", "gabriel.meupatrimonio", "Gabriel · Meu Patrimônio"),
             ("17841407560835140", "renanlimacfp", "Renan Lima")]
IG_SEM_PERMISSAO = []                          # perfis visíveis no Business sem insights liberados
IG_DESDE = "2025-09-01"      # a Meta só tem visualizações/interações diárias a partir do fim de ago/2025
IG_FU_DESDE = "2025-10-30"   # seguiram × deixaram de seguir: a Meta só tem a partir desta data (antes vem vazio = desconhecido, não zero)
IG_DIA = ["reach", "views", "accounts_engaged", "total_interactions", "likes", "comments", "shares", "saves", "reposts",
          "profile_links_taps", "website_clicks"]
IG_ORG = ["views", "reach", "total_interactions", "likes", "comments", "shares", "saves"]   # aceitam breakdown=media_product_type
IG_BACKFILL_DIAS = int(os.environ.get("IG_BACKFILL", "300"))
IG_POSTS_POR_EXEC = int(os.environ.get("IG_POSTS", "150"))                         # dias novos por conta por execução (o resto entra nas próximas)


class _Limite(Exception):
    pass


def ig_get(path, tok, uso, **q):
    q["access_token"] = tok
    url = META_API + path + "?" + urllib.parse.urlencode(q)
    for tent in range(3):
        try:
            r = urllib.request.urlopen(urllib.request.Request(url, headers={"User-Agent": "mp-dashboard/1.0"}), timeout=60)
            h = r.headers.get("x-business-use-case-usage")
            if h:
                try:
                    for v in json.loads(h).values():
                        for x in v: uso[0] = max(uso[0], x.get("call_count", 0), x.get("total_time", 0), x.get("total_cputime", 0))
                except Exception: pass
            return json.loads(r.read())
        except urllib.error.HTTPError as e:
            body = e.read().decode(errors="replace")
            if '"code":4' in body or '"code":17' in body or '"code":32' in body or '"code":613' in body: raise _Limite()
            if e.code in (400, 401, 403) or tent == 2: raise
            time.sleep(4 * (tent + 1))
        except Exception:
            if tent == 2: raise
            time.sleep(4 * (tent + 1))


def ig_foto(url, limite=160000, lado=112):
    """Foto do perfil embutida como data URI (o link do CDN da Meta expira; o perfil é público). Reduz para
    lado×lado px com Pillow quando disponível (fica ~4 KB); sem Pillow, guarda o arquivo original até `limite`."""
    if not url: return None
    try:
        r = urllib.request.urlopen(urllib.request.Request(url, headers={"User-Agent": "mp-dashboard/1.0"}), timeout=30)
        tipo = (r.headers.get("Content-Type") or "image/jpeg").split(";")[0].strip()
        b = r.read(limite * 4 + 1)
        if not tipo.startswith("image/"): return None
        try:
            from PIL import Image
            import io
            im = Image.open(io.BytesIO(b)).convert("RGB")
            im.thumbnail((lado, lado))
            buf = io.BytesIO(); im.save(buf, "JPEG", quality=85, optimize=True)
            b, tipo = buf.getvalue(), "image/jpeg"
        except Exception:
            pass
        if len(b) > limite or tipo not in ("image/jpeg", "image/png", "image/webp"): return None
        return f"data:{tipo};base64," + base64.b64encode(b).decode()
    except Exception:
        return None


def _meia_noite(day):
    return int(datetime.fromisoformat(day).replace(tzinfo=BRT).timestamp())


def sync_instagram(old):
    """Totais diários (dia de Brasília), seguidores e posts com insights. Incremental: refaz os 3 últimos dias e
    completa o histórico aos poucos; posts recentes têm os números atualizados com mais frequência."""
    old = old or {}
    tok = meta_token()
    if not tok: return {**old, "erro": "sem token da Meta"}
    agora = datetime.now(BRT); hoje = agora.date(); uso = [0]
    contas = old.get("contas") or {}
    erro = None
    try:
        for cid, user, nome in IG_CONTAS:
            c = contas.setdefault(cid, {"dias": {}, "seg": {}, "novos": {}, "posts": {}})
            c.setdefault("org", {}); c.setdefault("fu", {})
            c["user"], c["nome"] = user, nome
            pf = ig_get(cid, tok, uso, fields="followers_count,follows_count,media_count,profile_picture_url")
            c["seguidores"], c["seguindo"], c["midias"] = pf.get("followers_count"), pf.get("follows_count"), pf.get("media_count")
            arq = (pf.get("profile_picture_url") or "").split("?")[0].rsplit("/", 1)[-1]
            if arq and (arq != c.get("foto_arq") or not c.get("foto")):   # só baixa quando a foto do perfil muda
                foto = ig_foto(pf.get("profile_picture_url"))
                if foto: c["foto"], c["foto_arq"] = foto, arq   # falhou: fica a anterior (ou as iniciais no painel)
            c["seg"][hoje.isoformat()] = c["seguidores"]
            # stories: a Meta só lista os que estão no ar (24 h). Cada leitura guarda os que encontrar e atualiza
            # os números enquanto estão ativos; o histórico começa no 1º dia em que o painel passou a ler stories.
            c.setdefault("stories", {}); c.setdefault("stories_desde", hoje.isoformat())
            st = ig_get(f"{cid}/stories", tok, uso, fields="id,timestamp,media_type", limit=100)
            for m in st.get("data") or []:
                ts = datetime.fromisoformat(m["timestamp"].replace("+0000", "+00:00")).astimezone(BRT)
                so = c["stories"].setdefault(m["id"], {})
                so.update(ts=ts.strftime("%Y-%m-%dT%H:%M:%S"), tipo=m.get("media_type"))
                try:
                    r = ig_get(f"{m['id']}/insights", tok, uso, metric="reach,views,replies,shares,total_interactions,navigation")
                    so["ins"] = {x["name"]: (x.get("values") or [{}])[0].get("value") for x in r.get("data") or []}
                except urllib.error.HTTPError:
                    pass
            # novos seguidores por dia (a Meta só guarda os últimos 30 dias)
            fc = ig_get(f"{cid}/insights", tok, uso, metric="follower_count", period="day",
                        since=_meia_noite((hoje - timedelta(days=29)).isoformat()), until=_meia_noite(hoje.isoformat()))
            for v in ((fc.get("data") or [{}])[0].get("values") or []):
                d = (datetime.fromisoformat(v["end_time"].replace("+0000", "+00:00")) - timedelta(days=1)).date().isoformat()
                c["novos"][d] = v.get("value")
            # totais por dia: refaz os 3 últimos e completa o histórico do mais recente para o mais antigo
            alvo, d = [], hoje
            while d.isoformat() >= IG_DESDE:
                k = d.isoformat()
                if (hoje - d).days <= 2 or k not in c["dias"] or k not in c["org"] or k not in c["fu"]: alvo.append(k)
                d -= timedelta(days=1)
            recentes = [k for k in alvo if (hoje - datetime.fromisoformat(k).date()).days <= 2]
            alvo = recentes + [k for k in alvo if k not in recentes][:IG_BACKFILL_DIAS]

            def um_dia(k):
                fim = min(_meia_noite((datetime.fromisoformat(k) + timedelta(days=1)).date().isoformat()), int(agora.timestamp()))
                velho = (hoje - datetime.fromisoformat(k).date()).days > 2
                # seguiram × deixaram de seguir no dia (permite reconstruir o total de seguidores em qualquer data)
                if velho and k in c["fu"]:
                    fu = c["fu"][k]
                else:
                    r = ig_get(f"{cid}/insights", tok, uso, metric="follows_and_unfollows", period="day", metric_type="total_value",
                               breakdown="follow_type", since=_meia_noite(k), until=fim)
                    b = {y["dimension_values"][0]: y["value"] for x in r.get("data") or [] for bb in (x.get("total_value") or {}).get("breakdowns") or []
                         for y in bb.get("results") or []}
                    fu = [b.get("FOLLOWER", 0), b.get("NON_FOLLOWER", 0)]
                if velho and k in c["dias"] and k in c["org"]:
                    return k, c["dias"][k], c["org"][k], fu
                if k in c["dias"] and velho:
                    vals = dict(zip(IG_DIA, c["dias"][k]))          # totais já lidos; falta só a separação orgânico × anúncio
                else:
                    r = ig_get(f"{cid}/insights", tok, uso, metric=",".join(IG_DIA), period="day", metric_type="total_value",
                               since=_meia_noite(k), until=fim)
                    vals = {x["name"]: (x.get("total_value") or {}).get("value") for x in r.get("data") or []}
                # mesma janela quebrada por tipo de conteúdo: o balde "AD" é o que veio de anúncio pago
                o = ig_get(f"{cid}/insights", tok, uso, metric=",".join(IG_ORG), period="day", metric_type="total_value",
                           breakdown="media_product_type", since=_meia_noite(k), until=fim)
                org = {}
                for x in o.get("data") or []:
                    tv = x.get("total_value") or {}
                    org[x["name"]] = {"_total": tv.get("value"), **{y["dimension_values"][0]: y["value"]
                                      for b in tv.get("breakdowns") or [] for y in b.get("results") or []}}
                return k, [vals.get(m) for m in IG_DIA], org, fu
            for i0 in range(0, len(alvo), 24):          # lotes de 24 dias, 6 chamadas simultâneas; para se a Meta apertar
                if uso[0] > 70 and i0: break
                with ThreadPoolExecutor(6) as ex:
                    for k, v, org, fu in ex.map(um_dia, alvo[i0:i0 + 24]): c["dias"][k] = v; c["org"][k] = org; c["fu"][k] = fu
            # posts (feed e reels) desde IG_DESDE
            after, fim_lista = None, False
            while not fim_lista:
                q = dict(fields="id,timestamp,media_type,media_product_type,permalink,caption,like_count,comments_count,media_url,thumbnail_url", limit=50)
                if after: q["after"] = after
                r = ig_get(f"{cid}/media", tok, uso, **q)
                for m in r.get("data") or []:
                    ts = datetime.fromisoformat(m["timestamp"].replace("+0000", "+00:00")).astimezone(BRT)
                    if ts.date().isoformat() < IG_DESDE: fim_lista = True; break
                    po = c["posts"].setdefault(m["id"], {})
                    po.update(ts=ts.strftime("%Y-%m-%dT%H:%M:%S"), tipo=m.get("media_product_type") if m.get("media_product_type") == "REELS" else m.get("media_type"),
                              link=m.get("permalink"), leg=re.sub(r"\s+", " ", (m.get("caption") or "")).strip()[:140],
                              likes=m.get("like_count"), com=m.get("comments_count"),
                              img=m.get("thumbnail_url") or m.get("media_url"))   # capa p/ prévia; link assinado da Meta, renovado a cada leitura
                after = ((r.get("paging") or {}).get("cursors") or {}).get("after") if (r.get("paging") or {}).get("next") else None
                if not after: fim_lista = True
            # collabs: quem aceitou o convite tem o post no próprio perfil (o Business Suite conta como post dele também)
            def col_de(mid):
                try: r = ig_get(f"{mid}/collaborators", tok, uso, fields="username,invite_status")
                except urllib.error.HTTPError: return mid, None
                return mid, [x.get("username") for x in r.get("data") or [] if x.get("invite_status") == "Accepted"]
            fcol = []
            for mid, po in c["posts"].items():
                idade = (agora - datetime.fromisoformat(po["ts"]).replace(tzinfo=BRT)).days
                cu = po.get("col_upd")
                if not cu or (idade <= 14 and cu[:10] < hoje.isoformat()): fcol.append(mid)
            if uso[0] <= 75 and fcol:
                with ThreadPoolExecutor(6) as ex:
                    for mid, cl in ex.map(col_de, fcol[:150]):
                        if cl is not None: c["posts"][mid]["col"] = cl; c["posts"][mid]["col_upd"] = agora.strftime("%Y-%m-%dT%H:%M:%S")
            fila = []
            for mid, po in c["posts"].items():
                idade = (agora - datetime.fromisoformat(po["ts"]).replace(tzinfo=BRT)).total_seconds() / 3600
                ult = po.get("upd"); desde_ult = (agora - datetime.fromisoformat(ult).replace(tzinfo=BRT)).total_seconds() / 3600 if ult else 1e9
                if (idade <= 14 * 24 and desde_ult >= 2) or (idade <= 90 * 24 and desde_ult >= 24) or desde_ult >= 24 * 7:
                    fila.append((desde_ult < 1e9, -idade, mid))
            fila = [m for *_, m in sorted(fila)][:IG_POSTS_POR_EXEC]   # nunca lidos primeiro, depois os mais recentes

            def um_post(mid):
                po = c["posts"][mid]
                met = "reach,views,likes,comments,shares,saved,total_interactions" + (",ig_reels_avg_watch_time" if po["tipo"] == "REELS" else "")
                try:
                    r = ig_get(f"{mid}/insights", tok, uso, metric=met)
                except urllib.error.HTTPError:
                    try: r = ig_get(f"{mid}/insights", tok, uso, metric="reach,likes,comments,shares,saved,total_interactions")
                    except urllib.error.HTTPError: return mid, None
                return mid, {x["name"]: (x.get("values") or [{}])[0].get("value") for x in r.get("data") or []}
            if uso[0] <= 80:
                with ThreadPoolExecutor(6) as ex:
                    for mid, ins in ex.map(um_post, fila):
                        if ins is not None: c["posts"][mid]["ins"] = ins; c["posts"][mid]["upd"] = agora.strftime("%Y-%m-%dT%H:%M:%S")
    except _Limite:
        erro = "limite de chamadas da Meta atingido; completa na próxima atualização"
    except Exception as e:
        erro = f"falha ao consultar o Instagram ({getattr(e, 'code', None) or type(e).__name__})"
    return {"contas": contas, "erro": erro, "atualizado_em": agora.strftime("%Y-%m-%dT%H:%M:%S-03:00")}


def ig_seguidores_por_dia(c):
    """Seguidores no FIM de cada dia: parte do total atual e volta no tempo descontando o saldo diário
    (seguiram − deixaram de seguir). Para onde faltar o saldo de algum dia, para (não inventa)."""
    fu, v, out = c.get("fu") or {}, c.get("seguidores"), []
    for k in sorted(c["dias"], reverse=True):
        if v is None: break
        out.append([k, v])
        f = fu.get(k) if k >= IG_FU_DESDE else None
        v = None if f is None else v - (f[0] - f[1])
        if v is not None and v < 0: break      # saldo da Meta não fecha (ex.: antes de o perfil existir): não inventa
    return sorted(out)


def ig_payload(ig, ads=None, seg=None):
    out = {"contas": [], "seg_ads": {"camps": (seg or {}).get("camps") or [], "erro": (seg or {}).get("erro"), "atualizado_em": (seg or {}).get("atualizado_em")}, "erro": (ig or {}).get("erro"), "atualizado_em": (ig or {}).get("atualizado_em"), "sem_permissao": IG_SEM_PERMISSAO}
    todas = ((ig or {}).get("contas") or {})
    pagos = ((ads or {}).get("posts") or {})
    bs = ig_bs_load()
    for cid, user, nome in IG_CONTAS:
        c = ((ig or {}).get("contas") or {}).get(cid)
        if not c: continue
        dias = []
        for k, v in sorted(c["dias"].items()):
            org = (c.get("org") or {}).get(k)
            f = (c.get("fu") or {}).get(k) if k >= IG_FU_DESDE else None
            linha = [k] + list(v) + [f[0] if f else c["novos"].get(k)]          # 12 = começaram a seguir no dia
            if org is None:
                linha += [None] * 15
            else:
                def organico(m):
                    b = org.get(m) or {}
                    if m == "reach":      # alcance não soma: alcance orgânico ≈ soma dos tipos não pagos, limitada ao total
                        if not any(t != "_total" for t in b) and b.get("_total"): return None   # Meta ainda sem a quebra (antes de 05/11/2025)
                        n = sum(val for t, val in b.items() if t not in ("AD", "_total"))
                        return min(n, b.get("_total") or n)
                    return (b.get("_total") or 0) - (b.get("AD") or 0)
                linha += [organico(m) for m in IG_ORG] + [(org.get("views") or {}).get("STORY") or 0, (org.get("views") or {}).get("AD") or 0]
                linha += [(org.get(m) or {}).get("AD") or 0 for m in IG_ORG if m != "views"]   # 22-27: reach, inter, likes, comments, shares, saves de anúncio
            linha.append(f[1] if f else None)                                                    # 28 = deixaram de seguir no dia
            dias.append(linha)
        posts = []
        for mid, po in sorted(c["posts"].items(), key=lambda x: x[1]["ts"]):
            i = po.get("ins") or {}
            g = pagos.get(mid)   # post que virou anúncio: [investimento ¢, alcance, impressões, views de vídeo, curtidas, coment., compart., salvos, nº de anúncios]
            posts.append([po["ts"], po.get("tipo"), po.get("link"), po.get("leg"), i.get("reach"), i.get("views"),
                          i.get("likes", po.get("likes")), i.get("comments", po.get("com")), i.get("shares"), i.get("saved"),
                          i.get("total_interactions"), i.get("ig_reels_avg_watch_time"), po.get("img"),
                          [g["inv"], g["reach"], g["impr"], g["vv"], g["likes"], g["com"], g["shares"], g["saves"], g["ads"]] if g else None])
        out["contas"].append({"id": cid, "user": user, "nome": nome, "foto": c.get("foto"), "seguidores": c.get("seguidores"), "seguindo": c.get("seguindo"),
                              "midias": c.get("midias"), "seg": ig_seguidores_por_dia(c),
                              "dias": dias, "posts": posts, "stories_desde": c.get("stories_desde"),
                              # posts de OUTRO perfil nosso em que este entrou como colaborador (aceito): [data, dono, link]
                              "colab": sorted([po["ts"], o.get("user"), po.get("link")] for ocid, o in todas.items() if ocid != cid
                                              for po in (o.get("posts") or {}).values() if user in (po.get("col") or [])),
                              "bs": bs.get(user),
                              "stories": [[so["ts"], so.get("tipo"), (so.get("ins") or {}).get("reach"), (so.get("ins") or {}).get("views"),
                                           (so.get("ins") or {}).get("replies"), (so.get("ins") or {}).get("total_interactions")]
                                          for so in sorted((c.get("stories") or {}).values(), key=lambda x: x["ts"])]})
    return out


PIPEDRIVE_INTERVALO_MIN = 60      # leads do Pipedrive: no máximo 1 leitura por hora (cota diária da API)


PIPEDRIVE_DIAS = range(0, 5)                 # segunda (0) a sexta (4)
PIPEDRIVE_HORAS = ("07:00", "19:15")          # 7h às 19h (a leitura das 19h roda alguns minutos depois da hora)


def pipedrive_no_horario(agora=None):
    a = (agora or datetime.now(BRT)).astimezone(BRT)
    return a.weekday() in PIPEDRIVE_DIAS and PIPEDRIVE_HORAS[0] <= a.strftime("%H:%M") <= PIPEDRIVE_HORAS[1]


def pipedrive_pular(full=False):
    """Separa as atualizações: o agendamento de hora em hora lê o Pipedrive; publicações pedidas à mão
    (botão "Atualizar agora", mudanças de layout, rodadas locais) só releem Meta, Kiwify e Instagram,
    a não ser que a última leitura do Pipedrive tenha mais de 1 hora. PIPEDRIVE_FORCAR=1 força a leitura."""
    if full or os.environ.get("PIPEDRIVE_FORCAR") == "1" or not CACHE.exists(): return False, ""
    if not pipedrive_no_horario():
        return True, "fora do horário de leitura (segunda a sexta, 7h às 19h)"
    try:
        cache = json.loads(CACHE.read_text(encoding="utf-8"))
        idade = (datetime.now(timezone.utc) - parse_utc(cache["last_run"])).total_seconds() / 60
    except Exception:
        return False, ""
    if not cache.get("per_deal"): return False, ""
    agendado = os.environ.get("GITHUB_EVENT_NAME") == "schedule"
    limite = PIPEDRIVE_INTERVALO_MIN - 5      # disparo do cron-job.org (de hora em hora) e o schedule do GitHub (reserva) não leem 2x
    if idade < limite:
        return True, f"última leitura há {idade:.0f} min (Pipedrive só de hora em hora)"
    return False, ""


def pipedrive_bloqueado():
    """1 chamada leve: se o Pipedrive já responde 429 (limite diário), não vale gastar 15 min em novas tentativas."""
    for tent in range(2):
        try:
            urllib.request.urlopen(urllib.request.Request("https://api.pipedrive.com/v1/users/me?api_token=" + token(),
                                                          headers={"User-Agent": "mp-dashboard/1.0"}), timeout=30)
            return False
        except urllib.error.HTTPError as e:
            if e.code != 429: return False
            if tent == 0: time.sleep(20)
        except Exception:
            return False
    return True


# ---------------------------------------------------------------- MP HUB (usuários) — fotografia importada à mão
# A API do MP HUB exige login com código por e-mail, então a coleta é feita no navegador logado e importada com
# `python painel.py mphub-import <arquivo.json>`. O arquivo vai CIFRADO (PAINEL_SENHA) para fontes/mphub.enc.json;
# só entram campos sem dado de contato (nada de e-mail, telefone ou IP).
MPHUB_ENC = ROOT / "fontes" / "mphub.enc.json"
MPHUB_CAMPOS = ["id", "nome", "role", "company_nome", "office_nome", "created_at", "last_login_at", "last_login_device",
                "last_login_browser", "cidade", "uf", "perfil_profissional", "instituicao", "pl_aproximado", "tempo_mercado_anos"]


# Rede Meu Patrimônio = equipe MP + escritórios parceiros da rede (planilha "Parceiros b2b", 30/10/2026).
# Escritórios/domínios ficam aqui (dado de empresa); os NOMES das pessoas da planilha ficam cifrados em REDE_ENC.
REDE_ESCRITORIOS = {"ellevate": "Ellevate Assessoria de Investimento", "elleven": "Ellevate Assessoria de Investimento",
                    "eternion": "HC Educação Financeira (Eternion)", "hc educacao": "HC Educação Financeira (Eternion)",
                    "maldi": "Maldi Advisors", "rating a": "Rating A Consultoria", "ratinga": "Rating A Consultoria",
                    "road wealth": "Road Wealth", "roadwealth": "Road Wealth", "trivero": "Trivéro Consultoria",
                    "ullrich": "Ullrich Consultoria"}
REDE_DOMINIOS = {"meupatrimonio.com": "Meu Patrimônio", "ellevencap.com": "Ellevate Assessoria de Investimento",
                 "ellevatecap.com": "Ellevate Assessoria de Investimento", "eternion.com.br": "HC Educação Financeira (Eternion)",
                 "maldiadvisors.com.br": "Maldi Advisors", "ciagroup.com.br": "Maldi Advisors", "ratinga.com.br": "Rating A Consultoria",
                 "roadwealth.com.br": "Road Wealth", "triveroinvest.com.br": "Trivéro Consultoria"}
REDE_ENC = ROOT / "fontes" / "rede_parceiros.enc.json"


def _norm(s):
    return re.sub(r"\s+", " ", re.sub(r"[^a-z0-9 ]", " ", unicodedata.normalize("NFKD", s or "").encode("ascii", "ignore").decode().lower())).strip()


def rede_import(xlsx):
    """Planilha de parceiros da rede -> nomes normalizados (cifrados) e escritório de cada um. E-mail não é guardado."""
    import openpyxl
    ws = openpyxl.load_workbook(xlsx, read_only=True).active
    pessoas = [{"nome": _norm(r[1]), "escritorio": (r[0] or "").strip()} for r in ws.iter_rows(min_row=2, values_only=True) if r and r[0] and r[1]]
    REDE_ENC.write_bytes(crypt("enc", json.dumps({"pessoas": pessoas}, ensure_ascii=False).encode("utf-8")))
    return len(pessoas)


def _rede_pessoas():
    try: return json.loads(crypt("dec", REDE_ENC.read_bytes()))["pessoas"] if REDE_ENC.exists() else []
    except Exception: return []


def mphub_rede(u, pessoas=None):
    """Escritório da Rede MP do usuário (ou None = Externo): equipe MP, e-mail @meupatrimonio.com ou de parceiro,
    instituição informada de um escritório parceiro ou nome na planilha de parceiros."""
    if mphub_e_mp(u) or (u.get("office_nome") or "").strip(): return "Meu Patrimônio"
    dom = (u.get("email_dominio") or "").lower()
    if dom in REDE_DOMINIOS: return REDE_DOMINIOS[dom]
    inst = _norm(u.get("instituicao"))
    for k, nome in REDE_ESCRITORIOS.items():
        if k in inst: return nome
    n = _norm(u.get("nome"))
    for p in (pessoas if pessoas is not None else _rede_pessoas()):
        if n and n == p["nome"]: return p["escritorio"]
    return None


def mphub_import(arq):
    d = json.loads(pathlib.Path(arq).read_text(encoding="utf-8"))
    for u in d["usuarios"]:   # só o DOMÍNIO do e-mail (empresa), nunca o e-mail
        e = (u.get("email") or "").strip().lower()
        u["email_dominio"] = e.split("@")[-1] if "@" in e else None
    us = [{k: u.get(k) for k in MPHUB_CAMPOS + ["email_dominio"]} for u in d["usuarios"]]
    out = {"extraido_em": d["extraido_em"], "usuarios": us, "acessos_24h": d.get("acessos_24h") or []}
    MPHUB_ENC.parent.mkdir(exist_ok=True)
    MPHUB_ENC.write_bytes(crypt("enc", json.dumps(out, ensure_ascii=False).encode("utf-8")))
    return len(us)


def mphub_e_mp(u):
    """É da Meu Patrimônio: vinculado à empresa MP no HUB OU instituição informada = Meu Patrimônio / MP."""
    if (u.get("company_nome") or "").strip(): return True
    n = re.sub(r"[^a-z ]", "", unicodedata.normalize("NFKD", u.get("instituicao") or "").encode("ascii", "ignore").decode().lower()).strip()
    return n == "mp" or "meu patrimonio" in n


def _brt_min(ts):          # MP HUB: data/hora BRT sem segundos (NÃO confundir com _brt da Kiwify)
    if not ts: return None
    return datetime.fromisoformat(ts.replace("Z", "+00:00")).astimezone(BRT).strftime("%Y-%m-%dT%H:%M")


# ---------------------------------------------------------------- MP PRO · engajamento dos alunos (Kiwify, área de membros)
# A Kiwify só mostra o progresso no painel (login). Fotografia manual e SÓ AGREGADA (sem nomes/e-mails), cifrada em fontes/.
# `python painel.py alunos-import <agregado.json>`
ALUNOS_ENC = ROOT / "fontes" / "mppro_alunos.enc.json"


def alunos_import(arq):
    d = json.loads(pathlib.Path(arq).read_text(encoding="utf-8"))
    assert "@" not in json.dumps(d), "o agregado não pode ter e-mail"
    ALUNOS_ENC.parent.mkdir(exist_ok=True)
    ALUNOS_ENC.write_bytes(crypt("enc", json.dumps(d, ensure_ascii=False).encode("utf-8")))
    return d.get("extraido_em")


def alunos_payload():
    if not ALUNOS_ENC.exists(): return None
    try: return json.loads(crypt("dec", ALUNOS_ENC.read_bytes()))
    except Exception: return {"erro": "não foi possível ler a fotografia dos alunos"}


def mphub_payload():
    if not MPHUB_ENC.exists(): return None
    try:
        d = json.loads(crypt("dec", MPHUB_ENC.read_bytes()))
    except Exception:
        return {"erro": "não foi possível ler a fotografia do MP HUB", "usuarios": []}
    us, pessoas = [], _rede_pessoas()
    for u in d["usuarios"]:
        pl = u.get("pl_aproximado")
        us.append([u["id"], sem_pii(u.get("nome") or ""), u.get("role"), u.get("company_nome") or u.get("office_nome"),
                   _brt_min(u.get("created_at")), _brt_min(u.get("last_login_at")), u.get("last_login_device"), u.get("cidade"),
                   (u.get("uf") or "").upper() or None, u.get("perfil_profissional"), float(pl) if pl not in (None, "") else None,
                   u.get("tempo_mercado_anos"), u.get("office_nome"), bool(mphub_rede(u, pessoas)), mphub_rede(u, pessoas)])
    return {"extraido_em": _brt_min(d["extraido_em"]), "usuarios": us, "acessos_24h": d.get("acessos_24h") or []}


# ---------------------------------------------------------------- YouTube (exportação do YouTube Studio, importada à mão)
# `python painel.py youtube-import <zip>`: lê "Dados da tabela.csv" (um vídeo por linha + linha Total) e "Total.csv"
# (duração média por dia) e grava CIFRADO em fontes/youtube.enc.json. Os números são do período do arquivo.
YT_ENC = ROOT / "fontes" / "youtube.enc.json"
YT_CANAL = "Gabriel Liberato · Meu Patrimônio"


def _seg(t):
    if not t: return None
    p = [int(x) for x in str(t).split(":")]
    return sum(v * 60 ** i for i, v in enumerate(reversed(p)))


def youtube_import(arq):
    import csv, io, zipfile
    z = zipfile.ZipFile(arq)
    nomes = {n.lower(): n for n in z.namelist()}
    def ler(chave):
        n = next(v for k, v in nomes.items() if chave in k)
        return list(csv.DictReader(io.StringIO(z.read(n).decode("utf-8-sig"))))
    tab = ler("tabela"); tot = ler("total.csv")
    antigo = json.loads(crypt("dec", YT_ENC.read_bytes())) if YT_ENC.exists() else {}
    num = lambda v, f=float: f(v) if v not in (None, "") else None
    def linha(x):
        pub = x.get("Horário de publicação do vídeo") or ""
        try: pub = datetime.strptime(pub, "%b %d, %Y").date().isoformat()
        except ValueError: pub = None
        return {"id": x["Conteúdo"], "titulo": x.get("Título do vídeo") or "", "publicado": pub, "duracao": num(x.get("Duração"), int),
                "dur_media": _seg(x.get("Duração média da visualização")), "pct_visto": num(x.get("Porcentagem visualizada média (%)")),
                "continuaram": num(x.get("Continuaram assistindo (%)")), "espectadores": num(x.get("Espectadores únicos"), int),
                "alcance": num(x.get("Alcance único"), int), "novos": num(x.get("Novos espectadores"), int),
                "recorrentes": num(x.get("Espectadores recorrentes"), int), "views": num(x.get("Visualizações"), int) or 0,
                "horas": num(x.get("Tempo de exibição (horas)")) or 0, "inscritos": num(x.get("Inscritos"), int) or 0,
                "receita": num(x.get("Receita estimada (USD)")), "impressoes": num(x.get("Impressões de miniaturas"), int) or 0,
                "ctr": num(x.get("Taxa de cliques na miniatura (%)"))}
    total = linha(next(x for x in tab if x["Conteúdo"] == "Total"))
    videos = [linha(x) for x in tab if x["Conteúdo"] != "Total"]
    dias = [[x["Data"], _seg(x.get("Duração média da visualização"))] for x in tot if x.get("Data")]
    de, ate = dias[0][0], dias[-1][0]          # o nome do arquivo traz o dia da exportação; os dados vão até a véspera
    out = {"canal": YT_CANAL, "de": de, "ate": ate, "importado_em": datetime.now(BRT).strftime("%Y-%m-%dT%H:%M"),
           "total": total, "videos": videos, "dias": dias, "diario": antigo.get("diario") or []}
    YT_ENC.parent.mkdir(exist_ok=True)
    YT_ENC.write_bytes(crypt("enc", json.dumps(out, ensure_ascii=False).encode("utf-8")))
    return len(videos), total["views"], de, ate


def youtube_dias_import(arq):
    """Tabela do YouTube Studio agrupada por DATA (Modo avançado › Data), .csv ou .xlsx: 1 linha por dia.
    Mescla com a série já importada (o arquivo novo prevalece nos dias em comum: tem mais colunas e números revisados).
    diario[i] = [data, views, horas, duração média (s), receita, inscritos (saldo), impressões, taxa de cliques (%),
                 inscrições obtidas, inscrições perdidas, novos espectadores, recorrentes, vídeos publicados]"""
    if str(arq).lower().endswith(".csv"):
        import csv
        rd = csv.reader(open(arq, encoding="utf-8-sig")); cab = next(rd); rows = list(rd)
    else:
        import openpyxl
        todas = list(openpyxl.load_workbook(arq, data_only=True).worksheets[0].iter_rows(values_only=True))
        cab = [str(c) for c in todas[0]]; rows = [list(r) for r in todas[1:]]
    def g(r, nome):
        i = next((i for i, n in enumerate(cab) if str(n).strip() == nome), None)
        if i is None: i = next((i for i, n in enumerate(cab) if str(n).startswith(nome)), None)
        v = r[i] if i is not None and i < len(r) else None
        return None if v in (None, "") else v
    tem = lambda nome: any(str(c).strip() == nome or str(c).startswith(nome) for c in cab)
    f = lambda v: float(v) if v is not None else None
    n = lambda v: int(float(v)) if v is not None else None
    z = lambda nome, conv: (conv(g(r, nome)) if g(r, nome) is not None else 0) if tem(nome) else None   # célula vazia = 0 no Studio
    novos = {}
    for r in rows:
        d = str(g(r, "Data") or "")[:10]
        if not re.match(r"\d{4}-\d{2}-\d{2}$", d): continue
        novos[d] = [d, z("Visualizações", n) or 0, z("Tempo de exibição", f) or 0.0, _seg(g(r, "Duração média")), z("Receita", f),
                    z("Inscritos", n), z("Impressões", n), f(g(r, "Taxa de cliques")), z("Inscrições obtidas", n),
                    z("Inscrições perdidas", n), n(g(r, "Novos espectadores")), n(g(r, "Espectadores recorrentes")), z("Vídeos publicados", n)]
    Y = json.loads(crypt("dec", YT_ENC.read_bytes()))
    base = {x[0]: (list(x) + [None] * YT_COLS)[:YT_COLS] for x in Y.get("diario") or []}
    for d, r in novos.items():                 # mantém curtidas/comentários/compartilhamentos que vieram da API
        base[d] = r + (base.get(d) or [None] * YT_COLS)[13:]
    Y["diario"] = [base[k] for k in sorted(base)]
    YT_ENC.write_bytes(crypt("enc", json.dumps(Y, ensure_ascii=False).encode("utf-8")))
    ks = sorted(novos)
    return len(novos), ks[0], ks[-1], len(Y["diario"])


# `python painel.py ig-bs-import <de> <csv...>`: "Principais formatos de conteúdo.csv" do Meta Business Suite
# (Insights › Conteúdo, 1 arquivo por perfil, nome com MP NACIONAL / REDE / Gabriel / Renan). Traz só o TOTAL de stories
# e de posts do período filtrado (de <de> até a hora da exportação = data do arquivo). Grava cifrado em fontes/.
IG_BS_ENC = ROOT / "fontes" / "ig_business_suite.enc.json"
IG_BS_NOMES = {"nacional": "meupatrimonio.nacional", "rede": "rede.meupatrimonio", "gabriel": "gabriel.meupatrimonio", "renan": "renanlimacfp"}


def ig_bs_import(de, arqs):
    import csv, io
    out = ig_bs_load()
    for arq in arqs:
        b = pathlib.Path(arq).read_bytes()
        txt = b.decode("utf-16") if b[:2] in (b"\xff\xfe", b"\xfe\xff") else b.decode("utf-8-sig")
        linhas = [r for r in csv.reader(io.StringIO(txt)) if r and not r[0].startswith("sep=")]
        cab = next(i for i, r in enumerate(linhas) if "Stories" in r)
        val = dict(zip(linhas[cab], linhas[cab + 1]))
        user = next(u for k, u in IG_BS_NOMES.items() if k in pathlib.Path(arq).name.lower())
        ate = datetime.fromtimestamp(pathlib.Path(arq).stat().st_mtime, BRT).strftime("%Y-%m-%dT%H:%M:%S")
        out[user] = {"de": de, "ate_ts": ate, "stories": int(val["Stories"]), "posts": int(val["Posts"]),
                     "importado_em": datetime.now(BRT).strftime("%Y-%m-%dT%H:%M")}
    IG_BS_ENC.parent.mkdir(exist_ok=True)
    IG_BS_ENC.write_bytes(crypt("enc", json.dumps(out, ensure_ascii=False).encode("utf-8")))
    return {u: (v["stories"], v["posts"]) for u, v in out.items()}


def ig_bs_load():
    if not IG_BS_ENC.exists(): return {}
    try: return json.loads(crypt("dec", IG_BS_ENC.read_bytes()))
    except Exception: return {}


# ---------------------------------------------------------------- YouTube (API oficial, coleta diária automática)
# YouTube Analytics API v2 + Data API v3, SOMENTE LEITURA, com a autorização OAuth da conta pedro.cristovam@ (que
# administra o canal do Gabriel). Segredos: YT_CLIENT_ID, YT_CLIENT_SECRET, YT_REFRESH_TOKEN. Coleta 1x por dia, na
# primeira execução a partir das 7h (Brasília); se falhar, tenta de novo na hora seguinte. O YouTube fecha o dia com
# 2-3 dias de atraso: a série vai até o último dia FECHADO que a API entrega, e a cada coleta a série inteira é relida
# (o Google revisa os últimos dias). Impressões, taxa de cliques e receita NÃO saem pela API para conta delegada:
# continuam vindo das exportações manuais (fontes/youtube.enc.json), e os dias da API preservam esses campos.
YT_CANAL_ID = "UCyNEaDK2LrMdO4rwBLutrAg"
YT_HORA = 7
YT_JANELA = 28                     # período dos números por vídeo: 28 dias fechados, como o padrão do YouTube Studio
YT_COLS = 16                       # diario: 13 colunas do Studio + curtidas, comentários, compartilhamentos
YT_ANALYTICS = "https://youtubeanalytics.googleapis.com/v2/reports"
YT_DATA = "https://www.googleapis.com/youtube/v3/"
YT_ORIGENS = {"YT_SEARCH": "Busca do YouTube", "SUBSCRIBER": "Inscritos (feed e notificações)", "RELATED_VIDEO": "Vídeos sugeridos",
              "SHORTS": "Feed de Shorts", "EXT_URL": "Sites e apps externos", "BROWSE": "Recursos de navegação (início)",
              "PLAYLIST": "Playlists", "YT_CHANNEL": "Páginas do canal", "NO_LINK_OTHER": "Direto ou desconhecido",
              "YT_OTHER_PAGE": "Outras páginas do YouTube", "NOTIFICATION": "Notificações", "END_SCREEN": "Telas finais",
              "ANNOTATION": "Cards e anotações", "HASHTAGS": "Hashtags", "SOUND_PAGE": "Páginas de áudio", "ADVERTISING": "Anúncios",
              "SHORTS_CONTENT_LINKS": "Links nos Shorts", "LIVE_REDIRECT": "Redirecionamento de live", "PRODUCT_PAGE": "Páginas de produto",
              "CAMPAIGN_CARD": "Cards de campanha", "VIDEO_REMIXES": "Remixes", "IMMERSIVE_LIVE": "Live imersiva"}
YT_FORMATOS = {"videoOnDemand": "Vídeos", "shorts": "Shorts", "liveStream": "Lives", "posts": "Posts", "story": "Stories", "UNSPECIFIED": "Outros"}


def _iso_dur(s):
    m = re.match(r"P(?:(\d+)D)?T?(?:(\d+)H)?(?:(\d+)M)?(?:(\d+)S)?$", s or "")
    if not m: return None
    d, h, mi, se = (int(x or 0) for x in m.groups())
    return d * 86400 + h * 3600 + mi * 60 + se


YT_OAUTH_ENC = ROOT / "fontes" / "youtube_oauth.enc.json"      # autorização OAuth CIFRADA (como o ga4_sa.enc.json)


def yt_oauth_import(arq):
    """`python painel.py youtube-auth <token.json>`: guarda client_id/secret/refresh_token cifrados em fontes/."""
    t = json.loads(pathlib.Path(arq).read_text(encoding="utf-8"))
    mini = {k: t[k] for k in ("client_id", "client_secret", "refresh_token")}
    YT_OAUTH_ENC.parent.mkdir(exist_ok=True)
    YT_OAUTH_ENC.write_bytes(crypt("enc", json.dumps(mini).encode("utf-8")))
    return "autorização do YouTube gravada (cifrada)"


def yt_token():
    cid, sec, rt = env("YT_CLIENT_ID"), env("YT_CLIENT_SECRET"), env("YT_REFRESH_TOKEN")
    if not (cid and sec and rt) and YT_OAUTH_ENC.exists():
        t = json.loads(crypt("dec", YT_OAUTH_ENC.read_bytes()))
        cid, sec, rt = t["client_id"], t["client_secret"], t["refresh_token"]
    if not (cid and sec and rt): return None
    body = urllib.parse.urlencode({"client_id": cid, "client_secret": sec, "refresh_token": rt, "grant_type": "refresh_token"}).encode()
    return json.loads(urllib.request.urlopen(urllib.request.Request("https://oauth2.googleapis.com/token", data=body), timeout=60).read())["access_token"]


def yt_get(tok, url, **p):
    req = lambda: urllib.request.Request(url + "?" + urllib.parse.urlencode(p), headers={"Authorization": "Bearer " + tok, "User-Agent": "mp-dashboard/1.0"})
    for i in range(4):
        try:
            return json.loads(urllib.request.urlopen(req(), timeout=90).read())
        except urllib.error.HTTPError as e:
            if e.code < 500 or i == 3: raise
        except (urllib.error.URLError, TimeoutError, ConnectionError):
            if i == 3: raise
        time.sleep(3 * (i + 1))


def yt_report(tok, de, ate, metrics, dims=None, **k):
    p = {"ids": "channel==" + YT_CANAL_ID, "startDate": de, "endDate": ate, "metrics": metrics, **k}
    if dims: p["dimensions"] = dims
    return yt_get(tok, YT_ANALYTICS, **p).get("rows") or []


def sync_youtube(old):
    old = old or {}
    agora = datetime.now(BRT); hoje = agora.date().isoformat()
    forcar = os.environ.get("YT_FORCAR") == "1"
    if old.get("diario") and not forcar and not old.get("erro") and (old.get("coletado_dia") == hoje or agora.hour < YT_HORA):
        return old                                       # já coletou hoje (ou ainda não deu 7h): mantém
    if old.get("erro") and old.get("tentado_em", "")[:13] == agora.strftime("%Y-%m-%dT%H") and not forcar:
        return old
    try:
        tok = yt_token()
        if not tok: return {**old, "erro": "sem a autorização do YouTube (fontes/youtube_oauth.enc.json)"}
        ch = (yt_get(tok, YT_DATA + "channels", part="snippet,statistics,contentDetails", id=YT_CANAL_ID).get("items") or [None])[0]
        if not ch: raise RuntimeError("canal não encontrado")
        criado = ch["snippet"]["publishedAt"][:10]
        ontem = (agora.date() - timedelta(days=1)).isoformat()
        DM = "views,estimatedMinutesWatched,averageViewDuration,subscribersGained,subscribersLost,likes,comments,shares"
        dia = yt_report(tok, criado, ontem, DM, "day", sort="day")
        if not dia: raise RuntimeError("série diária vazia")
        # uploads: data de publicação, título e duração de todos os vídeos públicos
        ids, pag = [], None
        while True:
            q = dict(part="contentDetails", playlistId=ch["contentDetails"]["relatedPlaylists"]["uploads"], maxResults=50)
            if pag: q["pageToken"] = pag
            r = yt_get(tok, YT_DATA + "playlistItems", **q)
            ids += [x["contentDetails"]["videoId"] for x in r.get("items") or []]
            pag = r.get("nextPageToken")
            if not pag: break
        ate = dia[-1][0]; de = (date.fromisoformat(ate) - timedelta(days=YT_JANELA - 1)).isoformat()
        VM = "views,estimatedMinutesWatched,averageViewDuration,averageViewPercentage,subscribersGained,subscribersLost,likes,comments,shares"
        pv = {r[0]: r[1:] for r in yt_report(tok, de, ate, VM, "video", sort="-views", maxResults=200)}
        ids += [v for v in pv if v not in ids]
        meta = {}
        for i in range(0, len(ids), 50):
            for x in yt_get(tok, YT_DATA + "videos", part="snippet,contentDetails,statistics", id=",".join(ids[i:i + 50])).get("items") or []:
                meta[x["id"]] = x
        tot = (yt_report(tok, de, ate, "views,estimatedMinutesWatched,averageViewDuration,averageViewPercentage,subscribersGained,subscribersLost") or [[0, 0, None, None, 0, 0]])[0]
        origens = [[YT_ORIGENS.get(t, t.replace("_", " ").title()), int(v), round(m / 60, 1)]
                   for t, v, m in yt_report(tok, de, ate, "views,estimatedMinutesWatched", "insightTrafficSourceType", sort="-views")]
        formatos = [[YT_FORMATOS.get(t, t), int(v), round(m / 60, 1)]
                    for t, v, m in yt_report(tok, de, ate, "views,estimatedMinutesWatched", "creatorContentType", sort="-views")]
    except Exception as e:
        cod = getattr(e, "code", None)
        corpo = ""
        try: corpo = e.read().decode(errors="ignore") if hasattr(e, "read") else ""
        except Exception: pass
        motivo = "a autorização do YouTube expirou ou foi revogada" if "invalid_grant" in corpo else f"falha ao consultar o YouTube ({cod or type(e).__name__})"
        return {**old, "erro": motivo, "tentado_em": agora.strftime("%Y-%m-%dT%H:%M")}
    pub_dia = Counter()
    videos = []
    for vid in ids:
        x = meta.get(vid); m = pv.get(vid) or [0, 0, None, None, 0, 0, 0, 0, 0]
        if not x: continue
        pub = datetime.fromisoformat(x["snippet"]["publishedAt"].replace("Z", "+00:00")).astimezone(BRT).date().isoformat()
        pub_dia[pub] += 1
        videos.append({"id": vid, "titulo": x["snippet"].get("title") or "", "publicado": pub, "duracao": _iso_dur(x["contentDetails"].get("duration")),
                       "dur_media": m[2], "pct_visto": m[3], "views": int(m[0]), "horas": round(m[1] / 60, 2),
                       "inscritos": int(m[4]) - int(m[5]), "curtidas": int(m[6]), "comentarios": int(m[7]), "compart": int(m[8]),
                       "views_total": int((x.get("statistics") or {}).get("viewCount") or 0),
                       "espectadores": None, "alcance": None, "novos": None, "recorrentes": None, "receita": None,
                       "impressoes": None, "ctr": None, "continuaram": None})
    diario = [[d, int(v), round(mi / 60, 2), avd, None, int(g) - int(p), None, None, int(g), int(p), None, None, pub_dia.get(d, 0),
               int(lk), int(cm), int(sh)] for d, v, mi, avd, g, p, lk, cm, sh in dia]
    st = ch.get("statistics") or {}
    return {"coletado_dia": hoje, "coletado_em": agora.strftime("%Y-%m-%dT%H:%M"), "de": de, "ate": ate, "diario": diario, "videos": videos,
            "total": {"views": int(tot[0]), "horas": round(tot[1] / 60, 1), "dur_media": tot[2], "pct_visto": tot[3],
                      "inscritos": int(tot[4]) - int(tot[5]), "espectadores": None, "novos": None, "recorrentes": None, "impressoes": None, "ctr": None},
            "origens": origens, "formatos": formatos,
            "canal_stats": {"inscritos": int(st.get("subscriberCount") or 0), "videos": int(st.get("videoCount") or 0), "views": int(st.get("viewCount") or 0)}}


def youtube_payload(api=None):
    """Junta a API (diária, automática) com as exportações manuais do Studio (impressões, taxa de cliques, receita)."""
    base = None
    if YT_ENC.exists():
        try: base = json.loads(crypt("dec", YT_ENC.read_bytes()))
        except (Exception, SystemExit): base = None      # sem a senha (revisão local): só a API
    if not api or not api.get("diario"):
        if base: return {**base, "fonte": "studio", **({"aviso": api["erro"]} if api and api.get("erro") else {})}
        return {"erro": (api or {}).get("erro") or "não foi possível ler os dados do YouTube"}
    dias = {x[0]: (list(x) + [None] * YT_COLS)[:YT_COLS] for x in (base or {}).get("diario") or []}
    for r in api["diario"]:
        velho = dias.get(r[0]) or [None] * YT_COLS
        dias[r[0]] = [velho[i] if v is None else v for i, v in enumerate(r)]   # API prevalece; campos que ela não tem ficam do Studio
    out = {"canal": YT_CANAL, "fonte": "api", "de": api["de"], "ate": api["ate"], "importado_em": api["coletado_em"],
           "total": api["total"], "videos": api["videos"], "diario": [dias[k] for k in sorted(dias)],
           "dias": [[x[0], x[3]] for x in api["diario"]], "origens": api.get("origens") or [], "formatos": api.get("formatos") or [],
           "canal_stats": api.get("canal_stats")}
    if api.get("erro"): out["aviso"] = api["erro"] + f" · mostrando a coleta de {fdm(api['coletado_em'])}"
    return out


def fdm(ts):
    return f"{ts[8:10]}/{ts[5:7]} às {ts[11:16]}" if ts and len(ts) >= 16 else str(ts)


# ---------------------------------------------------------------- Aplicação Direta (funil B2B - Alpha, pipeline 60)
# TODOS os negócios do funil B2B - Alpha, separados pelo PREFIXO do título (IND, LP_Rede, LP_Consultor, Simulador, ...).
# Formulários de candidatura (LP_Rede = site /rede/, LP_Consultor = LP de recrutamento) gravam as respostas na PESSOA.
# Lê no mesmo ritmo do Pipedrive B2C (1x/hora, dias úteis). Só dados de qualificação: sem e-mail e telefone.
APL_PIPELINE = 60
APL_RX = re.compile(r"^\s*LP_(Rede|Consultor)\s*-\s*(?:\[([A-Z])\]\s*)?(.*)$", re.I)
APL_PREFIXOS = [("IND", r"IND\b"), ("LP_Rede", r"LP_Rede\b"), ("LP_Consultor", r"LP_Consultor\b"), ("Simulador", r"Simulador\b"),
                ("LISTA", r"LISTA\b"), ("APEX", r"APEX\b"), ("FORMS", r"FORMS\b")]
APL_PREF_RX = [(n, re.compile(r"^\s*" + rx, re.I)) for n, rx in APL_PREFIXOS]
APL_PREF_GEN = re.compile(r"^\s*([A-Za-z][A-Za-z_]{1,19})\s+[-—|]\s+\S")   # prefixo novo no padrão "XXX - Nome"
APL_CAMPOS = {"cid": "f454aca8c62d5d0877ce516a6a35aafa1808c822", "uf": "f40ef9ac25754ee8ca6c612bb9a3ae7580b55d47",
              "mk": "3b7a294bd9f61145b4b0765a67b308fd7a4b54eb", "r": "bddde70208ba5363eb2580e2b59a700c4f75a74a",
              "c": "b5f03864f08c2bd59b13299b2f95f931bc092d1f", "p": "6ada68b5a6e257fbbb3a501da847f27da90c2abd",
              "m": "f21e5f985f78b3ceee0af054e7f3534519d59804"}
# Mídia paga: só as campanhas B2B de Aplicação Direta na Meta (nome com "B2B" e "Aplica..."). Leads = os do Pipedrive.
APL_MIDIA_RX = re.compile(r"(?=.*\bB2B\b)(?=.*aplica)", re.I)


def apl_prefixo(title):
    """(prefixo, nome do lead) a partir do título do negócio."""
    t = title or ""
    for n, rx in APL_PREF_RX:
        if rx.match(t):
            if "|" in t: nome = t.split("|", 1)[1]
            else: nome = re.sub(r"^\s*\S+(?:\s+[A-Z]{2,})?\s*[-—]\s*(?:\[[A-Z]\]\s*)?", "", t, count=1) if re.search(r"[-—]", t) else t[rx.match(t).end():]
            return n, nome.strip(" -—|")
    m = APL_PREF_GEN.match(t)
    if m and not m.group(1)[0].islower() and m.group(1).isupper():
        return m.group(1).upper(), t[m.end() - 1:].strip()
    return "Sem prefixo", t.strip()


def sync_aplicacao(old):
    deals = []
    for st in ("open", "lost", "won"):
        cur = None
        while True:
            q = dict(pipeline_id=APL_PIPELINE, status=st, limit=500)
            if cur: q["cursor"] = cur
            d = get("/v2/deals", **q)
            deals += [x for x in d.get("data") or [] if x.get("pipeline_id") == APL_PIPELINE]
            cur = (d.get("additional_data") or {}).get("next_cursor")
            if not cur: break
    stages = [{"id": x["id"], "nome": x["name"]} for x in sorted(get("/v1/stages", pipeline_id=APL_PIPELINE).get("data") or [],
                                                                  key=lambda x: x.get("order_nr") or 0)]
    # respostas do formulário (campos da pessoa): só lê pessoas novas; as já lidas ficam no cache (sem e-mail/telefone)
    pessoas = {int(k): v for k, v in ((old or {}).get("pessoas") or {}).items()}
    novos = sorted({x["person_id"] for x in deals if x.get("person_id")} - set(pessoas))
    for i in range(0, len(novos), 100):
        r = get("/v2/persons", ids=",".join(map(str, novos[i:i + 100])), limit=100)
        for x in r.get("data") or []:
            cf = x.get("custom_fields") or {}
            pessoas[x["id"]] = {k: (lambda v: v.get("value") if isinstance(v, dict) else v)(cf.get(f)) for k, f in APL_CAMPOS.items()}
        for pid in novos[i:i + 100]: pessoas.setdefault(pid, {})
    vivos = {x.get("person_id") for x in deals}
    pessoas = {k: v for k, v in pessoas.items() if k in vivos}
    out, teste = [], 0
    for d in deals:
        title = d.get("title") or ""
        if TEST_RX.search(title) or TEST_RX.search(d.get("lost_reason") or ""):
            teste += 1; continue
        px, nome = apl_prefixo(title); mt = APL_RX.match(title); pv = pessoas.get(d.get("person_id")) or {}
        val = lambda k: pv.get(k)
        cid = (val("cid") or "").split(",")[0].strip()
        certs = [c.strip() for c in (val("c") or "").split(",") if c.strip()]
        mod = (val("m") or "").lower()
        out.append({"id": d["id"], "n": sem_pii(nome) or f"#{d['id']}", "px": px,
                    "o": ("rede" if mt.group(1).lower() == "rede" else "recrutamento") if mt else None, "t": ((mt.group(2) or "").upper() or None) if mt else None,
                    "e": brt(d.get("add_time")), "s": d.get("status"), "sg": d.get("stage_id"),
                    "lr": (d.get("lost_reason") or None) if d.get("status") == "lost" else None,
                    "lt": brt(d.get("lost_time")) if d.get("status") == "lost" else None, "wt": brt(d.get("won_time")) if d.get("status") == "won" else None,
                    "m": "escritorio" if "escrit" in mod else "consultor" if mod else None,
                    "mk": val("mk") or None, "r": val("r") or None, "c": certs, "p": val("p") or None,
                    "uf": (val("uf") or "").upper() or None, "cid": cid or None})
    out.sort(key=lambda x: x["e"] or "")
    return {"leads": out, "stages": stages, "excluidos_teste": teste, "erro": None, "pessoas": {str(k): v for k, v in pessoas.items()},
            "atualizado_em": datetime.now(BRT).strftime("%Y-%m-%dT%H:%M:%S")}


def aplicacao_midia(m):
    """Investimento, impressões e cliques diários das campanhas B2B de Aplicação Direta (Meta)."""
    if APL_MIDIA_RX is None:
        return {"ativo": False, "campanhas": [], "dias": []}
    m = m or {}; nomes = m.get("nomes") or {}; dia = {}; camps = set()
    for key, v in (m.get("dias") or {}).items():
        day, cid = key.split("|")
        if not APL_MIDIA_RX.search(nomes.get(cid, "")): continue
        camps.add(nomes.get(cid, cid)); a = dia.setdefault(day, [0, 0, 0])
        for i in range(3): a[i] += v[i]
    return {"ativo": True, "campanhas": sorted(camps), "dias": [[k] + v for k, v in sorted(dia.items())], "erro": m.get("erro")}


def aplicacao_payload(cache):
    a = dict(cache.get("aplicacao") or {"leads": [], "stages": [], "erro": "ainda não lido"})
    a.pop("pessoas", None)   # cache interno de respostas por pessoa: não vai para o painel
    a["midia"] = aplicacao_midia(cache.get("midia"))
    return a


def collect(full=False):
    now = datetime.now(timezone.utc)
    erro_pd = None
    pular, motivo = pipedrive_pular(full)
    try:
        if pular:
            cache = json.loads(CACHE.read_text(encoding="utf-8")); n_changed, was_full = 0, False
            print("Pipedrive:", motivo, "— mantendo a leitura de", cache.get("last_run"))
        else:
            if CACHE.exists() and pipedrive_bloqueado(): raise RuntimeError("429 (sondagem)")
            if CACHE.exists(): PD_PRAZO[0] = time.time() + int(os.environ.get("PIPEDRIVE_MAX_S", "360"))
            try: cache, n_changed, was_full = sync(full)
            finally: PD_PRAZO[0] = None
    except Exception as e:                     # Pipedrive fora/limite diário: segue com a última leitura boa
        if not CACHE.exists(): raise
        cache = json.loads(CACHE.read_text(encoding="utf-8"))
        if not cache.get("per_deal"): raise
        n_changed, was_full = 0, False
        erro_pd = "limite diário de consultas do Pipedrive atingido" if "429" in str(e) else "falha de conexão com o Pipedrive"
        print("AVISO Pipedrive:", erro_pd, "— usando a leitura anterior")
    leads, excl = model(cache)
    if (not pular and not erro_pd) or not cache.get("aplicacao"):   # mesmo ritmo do Pipedrive B2C
        try:
            cache["aplicacao"] = sync_aplicacao(cache.get("aplicacao"))
            print("Aplicação Direta:", len(cache["aplicacao"]["leads"]), "candidaturas")
        except Exception as e:
            cache["aplicacao"] = {**(cache.get("aplicacao") or {"leads": [], "stages": []}),
                                  "erro": "limite diário de consultas do Pipedrive atingido" if "429" in str(e) else "falha de conexão com o Pipedrive"}
            print("AVISO Aplicação Direta:", cache["aplicacao"]["erro"])
    cache["midia"] = sync_midia(cache.get("midia"))
    cache["meta_conta"] = sync_meta_conta(cache.get("meta_conta"))
    print("Meta saldo:", cache["meta_conta"].get("erro") or f"lido às {cache['meta_conta']['lido_em'][11:16]}")
    cache["mppro"] = mppro_payload(cache["midia"], cache.get("mppro"))
    cache["ig"] = sync_instagram(cache.get("ig"))
    cache["ig_ads"] = sync_ig_ads(cache.get("ig_ads"))
    cache["ig_seg"] = sync_ig_seg(cache.get("ig_seg"))
    print("Instagram anúncios de seguidores:", cache["ig_seg"].get("erro") or f'{len(cache["ig_seg"]["camps"])} campanha(s)')
    cache["ga4"] = sync_ga4(cache.get("ga4"))
    cache["youtube"] = sync_youtube(cache.get("youtube"))
    print("YouTube:", cache["youtube"].get("erro") or f"coletado em {fdm(cache['youtube'].get('coletado_em'))}, dias fechados até {cache['youtube'].get('ate')}")
    print("GA4:", cache["ga4"].get("erro") or f"{len(cache['ga4'].get('t') or {})} linhas de tráfego")
    if cache["ig_ads"].get("erro"): print("AVISO Instagram impulsionados:", cache["ig_ads"]["erro"])
    else:
        org = {m for c in (cache["ig"].get("contas") or {}).values() for m in (c.get("posts") or {})}
        print("Instagram impulsionados: ", sum(1 for m in cache["ig_ads"].get("posts") or {} if m in org), "post(s) com anúncio ligado")
    tmp = CACHE.with_suffix(".tmp"); tmp.write_text(json.dumps(cache, ensure_ascii=False), encoding="utf-8"); tmp.replace(CACHE)
    snap = {"gerado_em": now.astimezone(BRT).strftime("%Y-%m-%dT%H:%M:%S-03:00"),
            "stages": [{"id": s, "nome": n} for s, n in STAGES],
            "tipos": TYPE_NAMES, "equipe": EQUIPE, "leads": leads, "midia": midia_payload(cache["midia"]), "meta_conta": meta_conta_payload(cache.get("meta_conta")), "mppro": cache["mppro"], "ig": ig_payload(cache["ig"], cache.get("ig_ads"), cache.get("ig_seg")), "ga4": ga4_payload(cache.get("ga4"), cache.get("midia")), "mphub": mphub_payload(), "mppro_alunos": alunos_payload(), "youtube": youtube_payload(cache.get("youtube")), "aplicacao": aplicacao_payload(cache),
            "meta": {"pipeline": "B2C Funil Alpha (45)", "excluidos_teste": excl.get("teste", 0), "excluidos_pgbl": excl.get("pgbl", 0),
                     "coleta": "completa" if was_full else f"incremental ({n_changed} negócios atualizados)",
                     "erro_pipedrive": erro_pd, "pipedrive_em": cache.get("last_run"),
                     "pipedrive_intervalo_min": PIPEDRIVE_INTERVALO_MIN, "pipedrive_janela": "seg a sex, 7h às 19h"}}
    tmp = SNAP.with_suffix(".tmp"); tmp.write_text(json.dumps(snap, ensure_ascii=False, separators=(",", ":")), encoding="utf-8"); tmp.replace(SNAP)
    return snap


def stable_summary(s):
    L = s["leads"]; c = Counter(x["s"] for x in L)
    out = [f"Leads Funil Alpha: {len(L)} | abertos {c['open']} | perdidos {c['lost']} | ganhos {c['won']}"]
    st = Counter(x["sg"] for x in L if x["s"] == "open")
    for sid, n in STAGES: out.append(f"Etapa {n}: {st.get(sid, 0)}")
    cont = sum(1 for x in L if x["k"]); out.append(f"Com contato realizado: {cont} | sem contato: {len(L) - cont}")
    out.append(f"Contatos realizados: {sum(len(x['k']) for x in L)}")
    for k, v in sorted(Counter(x["c"] for x in L).items()): out.append(f"Consultor {k}: {v}")
    for k, v in sorted(Counter(x["lr"] for x in L if x["s"] == "lost").items()): out.append(f"Motivo {k}: {v}")
    return "\n".join(out)


# ---------------------------------------------------------------- build
def env(name):
    if os.environ.get(name): return os.environ[name].strip()
    f = ROOT / ".env"
    if f.exists():
        for l in f.read_text(encoding="utf-8").splitlines():
            if l.startswith(name + "="): return l.split("=", 1)[1].strip()
    return None


def node_bin():
    n = shutil.which("node")
    if n: return n
    for c in (pathlib.Path.home() / "AppData" / "Local" / "hermes" / "tools").glob("node-*/node.exe"):
        return str(c)
    sys.exit("node não encontrado")


def crypt(mode, data):
    """AES-GCM com chave PBKDF2 da PAINEL_SENHA (crypt.js). mode: enc (bytes->json str) | dec (json str->bytes)."""
    pw = env("PAINEL_SENHA")
    if not pw: sys.exit("PAINEL_SENHA ausente")
    r = subprocess.run([node_bin(), str(ROOT / "crypt.js"), mode], input=data, capture_output=True,
                       env={**os.environ, "PAINEL_SENHA": pw})
    if r.returncode: raise RuntimeError(f"falha em crypt {mode}: " + r.stderr.decode(errors="ignore")[-200:])
    return r.stdout


def encrypt(s):
    return crypt("enc", json.dumps(s, ensure_ascii=False).encode("utf-8")).decode()


def template():
    return (HERE / "template.html").read_text(encoding="utf-8")


def build_pages(out=OUT):
    """_site/ = index.html cifrado + assets. Sem botão "Atualizar agora" (atualização automática de hora em hora):
    nenhum token vai mais para o site."""
    s = json.loads(SNAP.read_text(encoding="utf-8"))
    payload = dict(s, refresh=None)
    html = template().replace("/*__DATA__*/null", encrypt(payload))
    assert '"leads"' not in html and "gerado_em" not in html.split("/*__RAW__*/")[0], "dado em texto puro no HTML"
    out = pathlib.Path(out)
    shutil.rmtree(out, ignore_errors=True); out.mkdir(parents=True)
    (out / "index.html").write_text(html, encoding="utf-8")
    shutil.copytree(ASSETS, out / "assets")
    (out / ".nojekyll").write_text("", encoding="utf-8")
    return s


def build_dev(out=None):
    """HTML sem senha e sem criptografia, só para revisão local. NUNCA publicar."""
    s = json.loads(SNAP.read_text(encoding="utf-8"))
    out = pathlib.Path(out) if out else DATA / "dev.html"
    html = template().replace("/*__RAW__*/null", json.dumps(s, ensure_ascii=False))
    html = re.sub(r'<meta http-equiv="Content-Security-Policy"[^>]*>\n', "", html)
    html = html.replace('href="assets/', f'href="{ASSETS.as_uri()}/').replace('src="assets/', f'src="{ASSETS.as_uri()}/')
    html = html.replace("url(assets/", f"url({ASSETS.as_uri()}/")
    out.write_text(html, encoding="utf-8")
    return out


# ---------------------------------------------------------------- nuvem (GitHub Actions)
def verificar_agora(s):
    """Agente de verificação (verificar.py): confere o payload recém-coletado contra as fontes antes de publicar.
    Nunca impede a publicação. Resultado detalhado vai CIFRADO no painel; no log público, só contagens."""
    VERIF_STATUS.unlink(missing_ok=True)
    try:
        import verificar
        cache = json.loads(CACHE.read_text(encoding="utf-8"))
        pd_em = parse_utc(s["meta"].get("pipedrive_em"))
        gerado = datetime.fromisoformat(s["gerado_em"])
        lido = bool(pd_em) and not s["meta"].get("erro_pipedrive") and abs((gerado - pd_em).total_seconds()) < 180   # só quando o Pipedrive foi relido NESTA execução (poupa a cota)
        res, st = verificar.verificar(s, cache.get("verif"), pipedrive_lido=lido)
        s["verificacao"] = res
        cache["verif"] = st
        tmp = CACHE.with_suffix(".tmp"); tmp.write_text(json.dumps(cache, ensure_ascii=False), encoding="utf-8"); tmp.replace(CACHE)
        tmp = SNAP.with_suffix(".tmp"); tmp.write_text(json.dumps(s, ensure_ascii=False, separators=(",", ":")), encoding="utf-8"); tmp.replace(SNAP)
        VERIF_STATUS.write_text(json.dumps({"divergencias": res["divergencias"], "novas": res["novas"]}), encoding="utf-8")
        print(verificar.resumo_publico(res))
    except Exception as e:
        print("verificação: não rodou nesta hora (" + type(e).__name__ + ")")


def verificacao_alerta():
    """Último passo do Actions: falha (o GitHub avisa por e-mail) só quando surgir divergência NOVA."""
    if not VERIF_STATUS.exists(): print("verificação: sem resultado nesta hora"); return
    v = json.loads(VERIF_STATUS.read_text(encoding="utf-8"))
    if v.get("novas"):
        print(f"ALERTA: a verificação automática achou {v['novas']} divergência(s) nova(s) ({v['divergencias']} no total). "
              "Detalhes no painel: botão de verificação ao lado de 'Última atualização' (Ctrl+F5).")
        sys.exit(1)
    print(f"verificação: nenhuma divergência nova ({v.get('divergencias', 0)} já conhecida(s))")


def ci():
    """Execução no Actions. O cache incremental (tem nomes de leads) só existe CIFRADO fora do runner."""
    if CACHE_ENC.exists():
        try:
            CACHE.write_bytes(crypt("dec", CACHE_ENC.read_bytes()))
        except Exception:
            print("cache ilegível; coleta completa")
    s = collect()
    verificar_agora(s)
    CACHE_ENC.parent.mkdir(exist_ok=True)
    CACHE_ENC.write_bytes(crypt("enc", CACHE.read_bytes()))
    build_pages()
    # Logs do Actions são PÚBLICOS: nada de nomes, consultores ou números do negócio aqui.
    print("ok", s["gerado_em"], s["meta"]["coleta"], "| midia:", "ok" if not s["midia"]["erro"] else s["midia"]["erro"],
          "| kiwify:", "ok" if not s["mppro"].get("erro_kiwify") else s["mppro"]["erro_kiwify"],
          "| instagram:", "ok" if not s["ig"].get("erro") else s["ig"]["erro"],
          "| youtube:", (s["youtube"] or {}).get("erro") or (s["youtube"] or {}).get("aviso") or f"ok até {(s['youtube'] or {}).get('ate')}")


def github_token():
    """Credencial do Git Credential Manager, sem prompt (helper 'manager' direto: o seletor gráfico trava)."""
    e = {**os.environ, "GIT_TERMINAL_PROMPT": "0", "GCM_INTERACTIVE": "never"}
    try:
        r = subprocess.run(["git", "-c", "credential.helper=", "-c", "credential.helper=manager", "credential", "fill"],
                           input="protocol=https\nhost=github.com\n\n", capture_output=True, text=True, timeout=30, env=e)
    except (OSError, subprocess.TimeoutExpired):
        return None
    v = dict(l.split("=", 1) for l in r.stdout.splitlines() if "=" in l)
    return v.get("password")


def dispatch():
    """Pede uma atualização à nuvem (o mesmo que o botão do dashboard)."""
    tok = github_token()
    if not tok: sys.exit("sem credencial do GitHub")
    req = urllib.request.Request(f"https://api.github.com/repos/{REPO}/actions/workflows/{WORKFLOW}/dispatches",
                                 data=b'{"ref":"main"}', method="POST",
                                 headers={"Authorization": f"Bearer {tok}", "Accept": "application/vnd.github+json",
                                          "X-GitHub-Api-Version": "2022-11-28", "Content-Type": "application/json",
                                          "User-Agent": "Dashboard-Marketing"})
    with urllib.request.urlopen(req, timeout=30) as r:
        print("ATUALIZACAO_SOLICITADA" if r.status == 204 else f"HTTP {r.status}")


def pages_mode():
    """'workflow' quando o Pages já é publicado pelo Actions; 'legacy' enquanto serve o index.html do branch."""
    tok = github_token()
    if not tok: return "legacy"
    req = urllib.request.Request(f"https://api.github.com/repos/{REPO}/pages", headers={
        "Authorization": f"Bearer {tok}", "Accept": "application/vnd.github+json", "User-Agent": "Dashboard-Marketing"})
    try:
        with urllib.request.urlopen(req, timeout=30) as r: return json.loads(r.read()).get("build_type") or "legacy"
    except (urllib.error.URLError, ConnectionError, TimeoutError):
        return "legacy"


def publish_legacy():
    """Transição: enquanto o Pages ainda serve o branch, coleta aqui e faz push do index.html cifrado."""
    s = collect(); build_pages()
    shutil.copyfile(OUT / "index.html", ROOT / "index.html")
    e = {**os.environ, "GIT_TERMINAL_PROMPT": "0", "GCM_INTERACTIVE": "never"}
    g = lambda *a, t=120: subprocess.run(["git", "-C", str(ROOT), "-c", "credential.helper=", "-c", "credential.helper=manager",
                                          "-c", "user.name=MarketingMPI", "-c", "user.email=MarketingMPI@users.noreply.github.com", *a],
                                         capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=t, env=e)
    g("pull", "--rebase", "--autostash", "origin", "main")
    g("add", "index.html"); g("commit", "-m", f"Atualiza Painel Operacional {s['gerado_em'][:16]}")
    p = g("push", "origin", "HEAD:main", t=240)
    if p.returncode: print("ERRO_PUSH:", (p.stderr or p.stdout)[-300:]); sys.exit(1)
    print("PUBLICADO", s["gerado_em"])


def refresh():
    """Tarefa local: na nuvem só pede a execução; na transição publica daqui."""
    dispatch() if pages_mode() == "workflow" else publish_legacy()


if __name__ == "__main__":
    cmd = sys.argv[1] if len(sys.argv) > 1 else "collect"
    if cmd == "ci": ci()
    elif cmd == "verificacao-alerta": verificacao_alerta()
    elif cmd == "collect": print(stable_summary(collect(full="--full" in sys.argv)))
    elif cmd == "pages": build_pages(); print("ok", OUT)
    elif cmd == "mphub-import": print("ok", mphub_import(sys.argv[2]), "usuários")
    elif cmd == "ga4-import": ga4_import(sys.argv[2])
    elif cmd == "rede-import": print("ok", rede_import(sys.argv[2]), "pessoas da rede")
    elif cmd == "alunos-import": print("ok", alunos_import(sys.argv[2]))
    elif cmd == "youtube-import": print("ok", youtube_import(sys.argv[2]))
    elif cmd == "ig-bs-import": print("ok", ig_bs_import(sys.argv[2], sys.argv[3:]))
    elif cmd == "youtube-dias": print("ok", youtube_dias_import(sys.argv[2]))
    elif cmd == "youtube-auth": print("ok", yt_oauth_import(sys.argv[2]))
    elif cmd == "dev": print("ok", build_dev(sys.argv[2] if len(sys.argv) > 2 else None))
    elif cmd in ("refresh", "publish"): refresh()
    else: sys.exit(__doc__)
