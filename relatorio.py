"""Importa as vendas e monta o relatório de casos para conferir."""
import bisect
import csv
import html
import io
import pathlib
import sys
import time
from collections import Counter, defaultdict
from datetime import datetime

import checkouts
import regras
from plataforma import PAGAS
from banco import Banco

COLUNAS = {
    "telegram_id": ("telegram_id", "telegram id", "id telegram", "id do telegram", "chat_id", "chat id", "user_id"),
    "username": ("username", "usuario", "usuário", "@", "user", "telegram"),
    "txid": ("txid", "id da transação", "id transação", "id transacao", "transaction_id", "transação"),
    "valor": ("valor", "valor pago", "preço", "total", "amount"),
    "data": ("data", "data da venda", "data de pagamento", "pago em", "criado em", "created_at", "date"),
}
FORMATOS = ("%d/%m/%Y %H:%M:%S", "%d/%m/%Y %H:%M", "%d/%m/%Y", "%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%Y-%m-%d")


def _data(t: str) -> int | None:
    t = t.strip().replace(" às ", " ").replace(",", "")
    try:
        return int(datetime.fromisoformat(t.replace("Z", "+00:00")).timestamp())
    except ValueError:
        pass
    for f in FORMATOS:
        try:
            return int(datetime.strptime(t, f).timestamp())
        except ValueError:
            continue
    return None


def importar_vendas(b: Banco, caminho: str) -> str:
    bruto = pathlib.Path(caminho).read_bytes()
    try:
        texto = bruto.decode("utf-8-sig")
    except UnicodeDecodeError:
        texto = bruto.decode("latin-1")
    primeira = texto.split("\n", 1)[0]
    sep = max(";,\t", key=primeira.count)
    leitor = csv.DictReader(io.StringIO(texto), delimiter=sep)
    nomes = {(c or "").strip().lower(): c for c in leitor.fieldnames or []}
    mapa = {k: next((nomes[a] for a in v if a in nomes), None) for k, v in COLUNAS.items()}
    if not mapa["data"] or not (mapa["telegram_id"] or mapa["username"] or mapa["txid"]):
        sys.exit("Não achei as colunas de data e de ID do Telegram, usuário ou txid. "
                 f"Colunas do arquivo: {', '.join(nomes)}. Me mande só essa linha que eu ajusto.")
    linhas, sem_data = [], 0
    for r in leitor:
        v = {k: (r.get(c) or "").strip() if c else "" for k, c in mapa.items()}
        ts = _data(v["data"])
        if ts is None:
            sem_data += 1
            continue
        linhas.append((v["telegram_id"], v["username"].lstrip("@").lower(), v["txid"], v["valor"], ts,
                       pathlib.Path(caminho).name))
    if not linhas:
        sys.exit("Nenhuma venda com data legível. Nada foi importado.")
    with b.c:
        b.c.execute("DELETE FROM vendas WHERE arquivo=?", (linhas[0][5],))
        b.c.executemany("INSERT INTO vendas VALUES(?,?,?,?,?,?)", linhas)
    return f"{len(linhas)} vendas importadas." + (f" {sem_data} linhas sem data foram ignoradas." if sem_data else "")


def recebedores(b: Banco) -> list[dict]:
    linhas = b.q("SELECT destino, nome, COUNT(*) n, COUNT(DISTINCT user_id) clientes, MIN(ts) de, MAX(ts) ate"
                 " FROM pix GROUP BY destino, nome ORDER BY n DESC")
    conhecidos = {r.casefold() for r in b.meta("recebedores", [])}
    saida = []
    for i, l in enumerate(linhas):
        # sem lista informada, o mais comum serve de referência
        ok = l["nome"].casefold() in conhecidos if conhecidos else i == 0
        saida.append({**dict(l), "ok": ok})
    return saida


def ligar_vendas(b: Banco) -> tuple[dict, list]:
    """Vendas da plataforma por cliente, e as que não deu para ligar a nenhum chat.
    A venda nasce no mesmo segundo em que o bot manda o checkout ou o Pix; quando não bate, vale o @usuário."""
    cobrancas = sorted({(r[0], r[1]) for r in b.q("SELECT ts, user_id FROM checkouts UNION SELECT ts, user_id FROM pix")})
    horas = [c[0] for c in cobrancas]
    ids = {r["username"]: r["id"] for r in b.q("SELECT * FROM usuarios WHERE username<>''")}
    por_cliente, soltas, usadas = defaultdict(list), [], set()
    for v in b.q("SELECT * FROM plataforma ORDER BY ts"):
        perto = [c for c in cobrancas[bisect.bisect_left(horas, v["ts"] - 3):bisect.bisect_right(horas, v["ts"] + 3)] if c not in usadas]
        dono = ids.get(v["username"])
        melhor = min(perto, key=lambda c: (c[1] != dono, abs(c[0] - v["ts"])), default=None)
        if melhor and (dono is None or melhor[1] == dono):
            usadas.add(melhor)
            dono = melhor[1]
        if dono is None:
            soltas.append(v)
        else:
            por_cliente[dono].append(v)
    return por_cliente, soltas


def vendas_sem_chat(b: Banco, por_cliente: dict, soltas: list) -> list:
    """Vendas aprovadas dos bots vigiados que caíram no período lido, mas sem o checkout em nenhum chat."""
    if b.meta("historico_ate", 0) != 1:
        return []  # ainda falta ler conversa antiga
    de, ate = b.q("SELECT MIN(ts), MAX(ts) FROM mensagens")[0]
    ligadas = defaultdict(int)
    for lista in por_cliente.values():
        for v in lista:
            ligadas[v["bot"]] += 1
    return [v for v in soltas if v["status"] in PAGAS and ligadas[v["bot"]] >= 5 and de <= v["ts"] <= ate]


def apagadas(b: Banco, uid: int | None = None) -> dict:
    """Mensagens que sumiram do Telegram, por número. `importante` separa o que não faz parte do funcionamento do bot:
    ele mesmo tira o menu de idioma, moeda, plano e a cobrança quando o cliente passa para a etapa seguinte."""
    confirmacoes = {r[0] for r in b.q("SELECT msg_id FROM sinais WHERE tipo='bot_confirmou'")}
    saida = {}
    for m in b.q("SELECT m.id, m.user_id, m.do_bot, m.texto, v.sumiu FROM vistas v JOIN mensagens m ON m.id=v.id"
                 " WHERE v.sumiu IS NOT NULL" + (" AND m.user_id=?" if uid is not None else ""), *([uid] if uid is not None else [])):
        importante = (m["id"] in confirmacoes and not regras.menu_de_acesso(m["texto"])) if m["do_bot"] else not m["texto"].startswith("/")
        antes = saida.get(m["id"])
        saida[m["id"]] = {"user_id": m["user_id"], "ts": m["sumiu"], "importante": importante or bool(antes and antes["importante"]),
                          "confirmacao": m["id"] in confirmacoes and importante or bool(antes and antes["confirmacao"])}
    return saida


def pagamentos(b: Banco) -> list[dict]:
    """Conversa por conversa: cada pagamento que o bot confirmou e cada Pix ou checkout que ficou sem confirmação."""
    frases = b.meta("frases", [])
    passos = [(p["user_id"], p["ts"], p["msg_id"], 0, p) for p in b.q("SELECT * FROM pix")]
    # checkout de cartão: o link não traz valor nem recebedor. Se vier junto com um Pix, vale o Pix.
    passos += [(m["user_id"], m["ts"], m["id"], -1, {"codigo": "", "checkout": True, "valor": None, "nome": None, "ts": m["ts"], "msg_id": m["id"]})
               for m in b.q("SELECT DISTINCT id, user_id, ts FROM mensagens WHERE do_bot=1"
                            " AND (links LIKE '%stripe.com/%' OR texto LIKE '%stripe.com/%')")]
    passos += [(s["user_id"], s["ts"], s["msg_id"], 1, s) for s in b.q(
        "SELECT user_id, tipo, msg_id, ts FROM sinais WHERE tipo<>'mandou_arquivo_apos_pix' UNION"
        " SELECT user_id, 'cliente_diz_que_pagou', msg_id, ts FROM leituras_ia"
        " WHERE categoria IN ('diz_que_pagou','pagou_sem_acesso')")]
    por_cliente = defaultdict(list)
    for p in sorted(passos, key=lambda p: p[:4]):  # no empate, o Pix vem antes: o bot pode editar a mesma mensagem
        por_cliente[p[0]].append(p)
    saida = []
    links = checkouts.por_cliente(b)
    da_conta, _ = ligar_vendas(b)

    quantas = dict(tuple(r) for r in b.q("SELECT user_id, COUNT(DISTINCT id) FROM mensagens GROUP BY user_id"))
    foram = Counter(a["user_id"] for a in apagadas(b).values() if a["importante"])
    guardadas = {r["user_id"]: r["ts"] for r in b.q("SELECT user_id, ts FROM provas")}
    textos = defaultdict(list)
    for r in b.q("SELECT s.msg_id, m.texto FROM sinais s JOIN mensagens m ON m.id=s.msg_id AND m.do_bot=1"
                 " WHERE s.tipo='bot_confirmou' ORDER BY m.rowid DESC"):
        textos[r["msg_id"]].append(r["texto"])

    def na_plataforma(uid, ts, pago):
        """A venda do mesmo cliente mais perto no tempo, até 2 dias. Se o bot confirmou, as pagas vêm antes."""
        perto = [v for v in da_conta.get(uid, []) if abs(v["ts"] - ts) <= 2 * 86400]
        v = min(perto, key=lambda v: (pago and v["status"] not in PAGAS, abs(v["ts"] - ts)), default=None)
        return v and {k: v[k] for k in ("status", "valor", "moeda", "ts")}

    def add(uid, ts, msg_id, pago, pix, texto):
        saida.append(dict(user_id=uid, ts=ts, msg_id=msg_id, pago=pago, texto=texto[:200], mensagens=quantas.get(uid, 0), sumidas=foram.get(uid, 0), prova=guardadas.get(uid),
                          valor=pix["valor"] if pix else None, recebedor=pix["nome"] if pix else None,
                          plataforma=na_plataforma(uid, ts, pago), checkout=bool(pix) and "checkout" in pix.keys()))

    for uid, lista in por_cliente.items():
        pix = disse = ultima = None
        for _, ts, msg_id, _, x in lista:
            if "codigo" in x.keys():
                pix, disse, ultima = x, None, None
            elif x["tipo"] == "cliente_diz_que_pagou":
                disse = x if ultima is None else disse
            elif ultima is None or ts - ultima > 86400:  # "aprovado" e "acesso liberado" seguidos são um pagamento só
                add(uid, ts, msg_id, True, pix, next((t for t in textos[msg_id] if regras.confirmou(t, frases)), ""))
                pix, disse, ultima = None, None, ts
        if pix or disse:
            ref = disse or pix
            add(uid, ref["ts"], ref["msg_id"], False, pix, "O cliente disse que pagou" if disse
                else "O bot mandou o checkout da Stripe" if "checkout" in pix.keys() else "O bot gerou o Pix")
    # cada checkout pertence à primeira confirmação que veio depois dele; se não veio nenhuma, está sem confirmação
    anterior = {}
    for p in sorted(saida, key=lambda p: (p["pago"] is False, p["ts"])):
        meus = [c for c in links.get(p["user_id"], [])
                if c["ts"] > anterior.get(p["user_id"], 0) and (not p["pago"] or c["ts"] <= p["ts"])]
        p["stripe"] = next((c for c in reversed(meus) if c["situacao"] == "pago"), meus[-1] if meus else None)
        if p["pago"]:
            anterior[p["user_id"]] = p["ts"]
    return sorted(saida, key=lambda p: -p["ts"])


def casos(b: Banco) -> list[dict]:
    lista = []

    def add(peso, tipo, uid, ts, msg_id, prova):
        lista.append(dict(peso=peso, tipo=tipo, user_id=uid, ts=ts, msg_id=msg_id, prova=prova))

    for r in recebedores(b):
        if not r["ok"]:
            for p in b.q("SELECT * FROM pix WHERE destino=? AND nome=?", r["destino"], r["nome"]):
                add(1, "Pix para outro recebedor", p["user_id"], p["ts"], p["msg_id"],
                    f"{p['nome']} ({p['destino']}), valor {p['valor'] or 'não informado'}")

    meus = {g.casefold() for g in b.meta("meus_grupos", [])}
    if meus:
        usados = {l[0] for l in b.q("SELECT link, titulo FROM entradas") if l[1].casefold() in meus}
        for l in b.q("SELECT l.*, t.titulo FROM links l JOIN titulos t USING(link) WHERE t.titulo IS NOT NULL"):
            if l["titulo"].casefold() not in meus and l["link"] not in usados:
                add(1, "Bot mandou link de outro grupo", l["user_id"], l["ts"], l["msg_id"],
                    f"{l['titulo']} ({l['link']})")
        for e in b.q("SELECT * FROM entradas"):
            if e["titulo"].casefold() not in meus:
                add(1, "Entrou em grupo que não é seu", e["user_id"], e["ts"], None,
                    f"{e['titulo']} (o seu bot é administrador lá)")

    rotulos = {"outro_grupo": (1, "Cliente relata outro grupo"),
               "outro_recebedor": (1, "Cliente estranhou o recebedor"),
               "pagar_por_fora": (1, "Indício de pagamento por fora"),
               "pagou_sem_acesso": (2, "Cliente diz que pagou e não entrou")}
    for l in b.q("SELECT * FROM leituras_ia"):
        if l["categoria"] in rotulos:
            add(*rotulos[l["categoria"]], l["user_id"], l["ts"], l["msg_id"], f"“{l['trecho']}”")

    # só vale se o monitor leu as conversas depois do pagamento; antes disso a confirmação pode existir e não ter sido lida
    vivo = b.meta("vivo", 0)
    recebidos, lida_em = pagamentos(b), b.meta("plataforma_lida", 0)
    for p in recebidos:
        if (p["stripe"] and p["stripe"]["situacao"] == "pago" and p["plataforma"] and p["plataforma"]["status"] not in PAGAS
                and lida_em > p["stripe"]["visto"] + 3600):
            add(1, "Pago na Stripe, mas não na plataforma", p["user_id"], p["ts"], p["msg_id"],
                "O checkout da Stripe foi concluído e a plataforma ainda mostra a venda sem pagamento")
        if not p["pago"] and p["stripe"] and p["stripe"]["situacao"] == "pago" and vivo > p["stripe"]["visto"] + 900:
            add(1, "Checkout pago sem confirmação do bot", p["user_id"], p["ts"], p["msg_id"],
                "O checkout da Stripe foi concluído, mas o bot não mandou a mensagem de pagamento")

    total = dict(tuple(r) for r in b.q("SELECT user_id, COUNT(DISTINCT id) FROM mensagens GROUP BY user_id"))
    foram, confirmacoes = {}, {}
    for i, a in apagadas(b).items():
        f = foram.setdefault(a["user_id"], {"n": 0, "ts": 0, "msg_id": 0})
        f.update(n=f["n"] + 1, ts=max(f["ts"], a["ts"]), msg_id=max(f["msg_id"], i))
        if a["confirmacao"]:
            confirmacoes[a["user_id"]] = i
    for uid in {p["user_id"] for p in recebidos if p["pago"] or p["stripe"] and p["stripe"]["situacao"] == "pago"
                or p["plataforma"] and p["plataforma"]["status"] in PAGAS} & foram.keys():
        f = foram[uid]  # o bot apagar menus é comum; o que importa é a confirmação ou a conversa toda
        if uid in confirmacoes:
            add(1, "Confirmação de pagamento apagada do Telegram", uid, f["ts"], confirmacoes[uid], "A mensagem existia quando o monitor leu e depois sumiu")
        elif f["n"] == total.get(uid):
            add(1, "Conversa de quem pagou foi apagada", uid, f["ts"], f["msg_id"], f"As {f['n']} mensagens guardadas não estão mais no Telegram")

    pagos = defaultdict(list)
    for s in b.q("SELECT user_id, tipo, msg_id, ts FROM sinais UNION ALL"
                 " SELECT user_id, 'cliente_diz_que_pagou', msg_id, ts FROM leituras_ia"
                 " WHERE categoria IN ('diz_que_pagou','pagou_sem_acesso') ORDER BY ts"):
        pagos[s["user_id"]].append(s)
    presenca = {r["user_id"]: r["situacao"] for r in b.q("SELECT * FROM presenca")}
    vendas = b.q("SELECT * FROM vendas")
    if vendas:
        de, ate = min(v["ts"] for v in vendas), max(v["ts"] for v in vendas)
        por_id, por_user = defaultdict(list), defaultdict(list)
        for v in vendas:
            por_id[v["telegram_id"]].append(v["ts"])
            por_user[v["username"]].append(v["ts"])
        txids = {v["txid"] for v in vendas if v["txid"]}
    nomes = {r["id"]: r["username"] for r in b.q("SELECT * FROM usuarios")}
    da_conta, soltas = ligar_vendas(b)
    pagas = [v["ts"] for l in [*da_conta.values(), soltas] for v in l if v["status"] in PAGAS]
    cobrados = {r[0] for r in b.q("SELECT user_id FROM checkouts UNION SELECT user_id FROM pix")}
    sem_nome = [v["ts"] for v in soltas if not v["username"] and v["status"] in PAGAS]
    primeira, lida = min(pagas, default=0), b.meta("plataforma_lida", 0)
    for uid, sinais in pagos.items():
        if presenca.get(uid) == "fora":
            s = sinais[0]
            add(2, "Sinal de pagamento, mas fora do seu grupo", uid, s["ts"], s["msg_id"], _sinal(s["tipo"]))
        minhas = [v["ts"] for v in da_conta.get(uid, []) if v["status"] in PAGAS]
        datas, tx_na_venda = [], False
        if vendas:
            datas = por_id.get(str(uid), []) + (por_user.get(nomes[uid], []) if nomes.get(uid) else [])
            tx_na_venda = bool({p[0] for p in b.q("SELECT txid FROM pix WHERE user_id=? AND txid<>''", uid)} & txids)
        for s in sinais:
            perto = lambda lista, dias: any(abs(t - s["ts"]) <= dias * 86400 for t in lista)
            if perto(minhas, 2):
                continue
            if vendas and de <= s["ts"] <= ate:
                if not tx_na_venda and not perto(datas, 2):
                    peso = 1 if s["tipo"] == "bot_confirmou" else 2
                    add(peso, "Sinal de pagamento sem venda na plataforma", uid, s["ts"], s["msg_id"], _sinal(s["tipo"]))
                    break
            # Sem @usuário nem cobrança lida, não dá para comparar. Se houver perto uma venda sem usuário e sem chat, pode ser ela.
            elif (s["tipo"] == "bot_confirmou" and (nomes.get(uid) or uid in cobrados) and pagas and primeira <= s["ts"] <= lida
                    and not perto(sem_nome, 1)):
                add(2, "Pagamento confirmado que não achei na plataforma", uid, s["ts"], s["msg_id"],
                    "Nenhuma venda paga deste cliente perto desta data")
                break
    return sorted(lista, key=lambda c: (c["peso"], -c["ts"]))


def _sinal(tipo):
    return {"bot_confirmou": "O bot confirmou o pagamento",
            "cliente_diz_que_pagou": "O cliente disse que pagou",
            "mandou_arquivo_apos_pix": "O cliente mandou foto ou arquivo depois do Pix (pode ser comprovante)"}[tipo]


def avisos(b: Banco) -> list[str]:
    """O que ainda falta para a leitura ficar completa."""
    um = lambda sql: b.q(sql)[0][0]
    lista = []
    if not b.meta("recebedores"):
        lista.append("Você não informou quem deve receber seus Pix, então o recebedor mais comum foi tratado como esperado. Confirme se ele é mesmo o seu.")
    if not b.meta("meus_grupos"):
        lista.append("Seus grupos não foram informados, então os links de grupo não foram conferidos.")
    if not um("SELECT COUNT(*) FROM vendas") and not um("SELECT COUNT(*) FROM plataforma"):
        lista.append("As vendas da plataforma ainda não foram lidas. Entre na sua conta na aba Vendas para comparar com as conversas.")
    for v in vendas_sem_chat(b, *ligar_vendas(b)):
        lista.append(f"A venda aprovada de {datetime.fromtimestamp(v['ts']):%d/%m às %H:%M} está na plataforma, mas nenhum chat lido tem o checkout ou o Pix dela. As mensagens podem ter sido apagadas antes da leitura.")
    if not b.meta("ids_grupos"):
        lista.append("O bot ainda não registrou nenhuma entrada nos seus grupos, então não deu para conferir quem ficou de fora.")
    n = um("SELECT COUNT(DISTINCT l.link) FROM links l LEFT JOIN titulos t USING(link) WHERE t.titulo IS NULL")
    if n:
        lista.append(f"{n} links não mostraram o nome do grupo (convite vencido ou ainda não consultado).")
    n = um("SELECT COUNT(*) FROM mensagens WHERE ia=2 AND do_bot=0")
    if n:
        lista.append(f"{n} mensagens de clientes ficaram sem leitura da IA.")
    return lista


def gerar(b: Banco) -> str:
    e = lambda x: html.escape(str(x))
    dia = lambda ts: datetime.fromtimestamp(ts).strftime("%d/%m/%Y %H:%M")
    nomes = {r["id"]: r["username"] for r in b.q("SELECT * FROM usuarios")}
    quem = lambda u: e("@" + nomes[u] if nomes.get(u) else f"ID {u}")
    um = lambda sql: b.q(sql)[0][0]
    lista = casos(b)

    def tabela(cab, linhas, vazio):
        if not linhas:
            return f"<p class=v>{vazio}</p>"
        return ("<div class=t><table><tr>" + "".join(f"<th>{c}</th>" for c in cab) + "</tr>"
                + "".join("<tr>" + "".join(f"<td>{c}</td>" for c in l) + "</tr>" for l in linhas) + "</table></div>")

    def original(c):
        if c["msg_id"] is None:
            return ""
        v = b.q("SELECT texto FROM mensagens WHERE id=?", c["msg_id"])
        return "".join(f"<details><summary>Mensagem nº {c['msg_id']}</summary><pre>{e(x[0]) or '(sem texto)'}</pre></details>" for x in v)

    t1 = tabela(["Prioridade", "O que apareceu", "Cliente", "Quando", "Evidência"],
                [["Alta" if c["peso"] == 1 else "Média", e(c["tipo"]), quem(c["user_id"]), dia(c["ts"]),
                  e(c["prova"]) + original(c)] for c in lista], "Nenhum caso até agora.")
    t2 = tabela(["Recebedor", "Destino", "Cobranças", "Clientes", "Primeira", "Última", "Situação"],
                [[e(r["nome"]), e(r["destino"]), r["n"], r["clientes"], dia(r["de"]), dia(r["ate"]),
                  "Esperado" if r["ok"] else "<b>Conferir</b>"] for r in recebedores(b)],
                "Nenhum código Pix lido ainda.")
    faltas = avisos(b)
    return f"""<!DOCTYPE html><html lang="pt-BR"><meta charset="utf-8"><meta name="viewport" content="width=device-width">
<title>Casos para conferir</title><style>
body{{font:16px/1.5 system-ui,sans-serif;max-width:1100px;margin:32px auto;padding:0 16px;color:#1d2329}}
h1{{font-size:26px}}h2{{font-size:19px;margin-top:32px}}.t{{overflow-x:auto}}table{{border-collapse:collapse;width:100%}}
th,td{{text-align:left;vertical-align:top;padding:8px;border-bottom:1px solid #d5dae0}}th{{font-size:14px;color:#56606b}}
pre{{white-space:pre-wrap;overflow-wrap:anywhere}}.v{{color:#56606b}}td{{overflow-wrap:anywhere}}</style>
<h1>{len(lista)} casos para conferir</h1>
<p>Gerado em {dia(time.time())}. {um("SELECT COUNT(DISTINCT id) FROM mensagens")} mensagens de {um("SELECT COUNT(DISTINCT user_id) FROM mensagens")} clientes lidas.
Cada caso é um indício, não uma prova de desvio. Confirme com o comprovante do cliente e o extrato do gateway.</p>
{"<ul>" + "".join(f"<li>{e(a)}</li>" for a in faltas) + "</ul>" if faltas else ""}
<h2>Casos</h2>{t1}<h2>Quem recebe os seus Pix</h2>{t2}</html>"""
