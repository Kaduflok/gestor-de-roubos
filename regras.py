"""Regras fixas: Pix, links de convite e sinais de pagamento em cada mensagem."""
import hashlib
import html
import re
import unicodedata
import urllib.request

import pix
from banco import Banco

LINK = re.compile(r"(?:https?://)?(?:www\.)?(?:t|telegram)\.me/(\+[\w-]+|joinchat/[\w-]+|[A-Za-z]\w{3,31})", re.I)
IGNORAR = {"share", "proxy", "addstickers", "addemoji", "setlanguage", "joinchat"}
CONFIRMOU = re.compile(
    r"(pagamento|pix|compra|assinatura|pedido)\W+(?:\w+\W+){0,3}?(aprovad|confirmad|recebid|identificad|compensad|conclu[ií]d)"
    r"|(pagamento|pix|compra)\W+(?:\w+\W+){0,2}?(realizad|efetuad|processad)[oa]\W+com\s+sucesso"
    r"|\b(confirmamos|recebemos|identificamos|aprovamos)[^\w.!?\n]+(?:\w+[^\w.!?\n]+){0,2}?(pagamento|pix|compra)"
    r"|obrigad[oa]\s+pel[oa]\s+(?:seu\s+|sua\s+)?(pagamento|pix|compra|assinatura)"
    # inglês
    r"|(thank\s+you|thanks)\s+for\s+(?:your\s+|the\s+)?(payment|purchase|subscribing)"
    r"|(payment|purchase)\W+(?:\w+\W+){0,3}?(approved|confirmed|received|successful|completed)"
    r"|\b(received|confirmed)\s+your\s+payment|access\W+(?:\w+\W+){0,2}?granted"
    # espanhol
    r"|gracias\s+por\s+(?:tu\s+|su\s+|el\s+|la\s+)?(pago|compra|suscripci[oó]n)"
    r"|\b(pago|compra)\W+(?:\w+\W+){0,3}?(aprobad|confirmad|recibid|exitos|acreditad)"
    r"|\b(recibimos|confirmamos|hemos\s+recibido)\s+(?:tu|su|el)\s+pago|acceso\W+(?:\w+\W+){0,2}?(liberad|concedid)"
    r"|acesso\W+(?:\w+\W+){0,2}?liberad", re.I)
# Valem para a frase toda antes da confirmação: "quando cair, pagamento aprovado"
ESPERA = re.compile(r"\b(aguardando|assim que|ap[oó]s|quando|depois|at[eé]|when|once|after|if|until|waiting|pending"
                    r"|cuando|despu[eé]s|hasta|esperando|una vez)\b", re.I)
# Valem só no mesmo trecho entre vírgulas: "não se preocupe, pagamento aprovado" é uma confirmação
NEGACAO = re.compile(r"\b(n[aã]o|ainda|se|será|ser|é|precisa|nenhuma?|nunca|jamais|sem|not|never|without|will|must|si|a[uú]n|ning[uú]n|nunca"
                     r"|for\s+(?:aprovad|confirmad|recebid|identificad|compensad|liberad|conclu[ií]d)\w*"
                     r"|no\s+(?:se|ha|hemos|fue|est[aá]|pudo|payment|purchase|(?:recibid|aprobad|confirmad|acreditad)\w*))\b"
                     r"|n['’]t\b", re.I)
# Depois da confirmação, no mesmo trecho: "acesso liberado após o pagamento" é propaganda
CONDICAO = re.compile(r"\b(ap[oó]s|depois|assim que|mediante|quando|na hora|em (?:minutos|segundos)|after|once|when|upon|instantly"
                      r"|despu[eé]s|cuando|al instante)\b", re.I)
AGRADECE = re.compile(r"obrigad|thank|gracias", re.I)
DINHEIRO = re.compile(r"(?:\b(?:de|of|por)\s+)?(?:R\$|US\$|[$€£]|\bBRL|\bUSD|\bEUR)\s*\d+(?:[.,]\d+)*", re.I)
# a plataforma só pergunta isto depois de pago, quando o plano dá acesso a mais de um grupo
ESCOLHE_ACESSO = re.compile(r"^\W*(what do you want to access|a qu[eé] deseas acceder|(?:o )?que (?:voc[eê] )?(?:deseja|quer) acessar)\W*$", re.I)
FIM_DE_FRASE, VIRGULA = re.compile(r"[.!?\n]"), re.compile(r"[,;:]")
VERSAO_CONFIRMOU = 5  # mudou a regra acima: aumente, e as conversas guardadas são relidas
PAGUEI = re.compile(r"\b(j[aá]\s+)?(paguei|fiz o (pix|pagamento)|pix feito|t[aá] pago|segue o comprovante"
                    r"|i(?:'ve| have)?\s+(?:already\s+)?paid|payment\s+(?:done|sent)|(?:ya\s+)?pagu[eé]|hice\s+el\s+pago)\b", re.I)
NAO_PAGUEI = re.compile(r"\bn(?:[aã]o|em)\s+(?:\w+\s+){0,2}(paguei|fiz)\b", re.I)


def normalizar_link(caminho: str) -> str | None:
    if not caminho.isascii():
        return None  # endereço do Telegram não tem acento
    if caminho.lower().startswith("joinchat/"):
        return "t.me/+" + caminho.split("/", 1)[1]
    if caminho.startswith("+"):
        # t.me/+5511999999999 é telefone, não convite
        return None if caminho[1:].isdigit() else "t.me/" + caminho
    return None if caminho.lower() in IGNORAR else "t.me/" + caminho.lower()


def simples(texto: str) -> str:
    """Tira letras enfeitadas (𝗣𝗮𝗴𝗼), maiúsculas e espaços repetidos."""
    return " ".join(unicodedata.normalize("NFKC", texto).casefold().split())


def codigo_do_texto(texto: str) -> str:
    """O mesmo para cópias do mesmo texto do bot com outro valor, código ou convite. Outro @contato já é outro texto."""
    def link(m):
        achado = LINK.match(m.group(0))
        contato = achado and normalizar_link(achado.group(1))
        if contato and "+" not in contato:
            return contato
        dono = re.match(r"(?:https?://)?([^/?#\s]+)", m.group(0), re.I).group(1)  # outro site já é outro texto
        numero = re.search(r"\d{10,}", m.group(0)) if re.search(r"wa\.me|whatsapp", dono, re.I) else None
        return f"<link {dono} {numero.group(0) if numero else ''}>"
    t = re.sub(r"000201\S.*", "<pix>", unicodedata.normalize("NFKC", texto))
    t = re.sub(r"(?:https?://|\b(?:www\.)?(?:t|telegram)\.me/)\S+", link, t, flags=re.I)
    # telefone, CPF, CNPJ e chave aleatória podem ser chave Pix: trocou, é outro texto
    t = re.sub(r"(?<![@/\w])(?:[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}|\+?\d[\d .()/-]{8,}\d)(?!\w)",
               lambda m: "chave_" + "".join(chr(97 + int(c, 16)) for c in re.findall(r"[0-9a-f]", m.group(0).lower())) if len(re.findall(r"\d", m.group(0))) >= 10 else m.group(0), t, flags=re.I)
    # números soltos e códigos misturados com letras; nome depois de @ ou / fica como está
    t = re.sub(r"(?<![@/\w])(?:\d[\d.,:/-]*\b|(?=[a-z-]*\d)[\w-]{8,})", "0", t, flags=re.I)
    return hashlib.sha256(simples(t).encode()).hexdigest()


def menu_de_acesso(texto: str) -> bool:
    """A pergunta "O que você deseja acessar?": só vem depois de pago, mas é um menu, e o bot pode tirar da tela."""
    return bool(ESCOLHE_ACESSO.match(unicodedata.normalize("NFKC", texto)))


def confirmou(texto: str, frases=()) -> bool:
    """O bot disse que o pagamento foi confirmado? Com frases informadas, só elas valem."""
    if frases:
        t = simples(texto)
        return any(simples(f) in t for f in frases)
    if menu_de_acesso(texto):
        return True
    texto = DINHEIRO.sub("", unicodedata.normalize("NFKC", texto))  # "pagamento de R$ 19,90 aprovado"
    for m in CONFIRMOU.finditer(texto):
        antes = FIM_DE_FRASE.split(texto[:m.start()])[-1]
        if ESPERA.search(antes + m.group(0)) or NEGACAO.search(VIRGULA.split(antes)[-1] + m.group(0)):
            continue
        if not AGRADECE.match(m.group(0)):
            resto = texto[m.end():]
            fim = FIM_DE_FRASE.search(resto)
            if (fim and fim.group(0) == "?") or CONDICAO.search(VIRGULA.split(resto[:fim.start()] if fim else resto)[0]):
                continue
        return True
    return False


def reavaliar(b: Banco, forcar=False):
    """Procura de novo a confirmação nas mensagens guardadas, quando a regra ou as frases mudam."""
    if not forcar and b.meta("versao_confirmou") == VERSAO_CONFIRMOU:
        return
    frases = b.meta("frases", [])
    achadas = [(m["user_id"], "bot_confirmou", m["id"], m["ts"])
               for m in b.q("SELECT id, user_id, ts, texto FROM mensagens WHERE do_bot=1") if confirmou(m["texto"], frases)]
    with b.c:
        b.c.execute("DELETE FROM sinais WHERE tipo='bot_confirmou'")
        b.c.executemany("INSERT OR IGNORE INTO sinais VALUES(?,?,?,?)", achadas)
    b.set_meta("versao_confirmou", VERSAO_CONFIRMOU)


def processar(b: Banco, m: dict) -> bool:
    """Grava a mensagem e os sinais que ela traz. False se já era conhecida."""
    if not b.salvar_mensagem(m):
        return False
    chave = (m["id"], m["user_id"], m["ts"])
    if m["do_bot"]:
        for p in pix.extrair("\n".join([m["texto"], *m["links"]])):
            b.x("INSERT OR IGNORE INTO pix VALUES(?,?,?,?,?,?,?,?)", *chave,
                p["destino"], p["nome"], p["valor"], p["txid"], p["codigo"])
        for achado in LINK.findall("\n".join([m["texto"], *m["links"]])):
            if link := normalizar_link(achado):
                b.x("INSERT OR IGNORE INTO links VALUES(?,?,?,?)", link, *chave)
        if confirmou(m["texto"], b.meta("frases", [])):
            sinal(b, m, "bot_confirmou")
    else:
        if PAGUEI.search(m["texto"]) and not NAO_PAGUEI.search(m["texto"]):
            sinal(b, m, "cliente_diz_que_pagou")
        recente = b.q("SELECT 1 FROM pix WHERE user_id=? AND msg_id<? AND ts>? LIMIT 1",
                      m["user_id"], m["id"], m["ts"] - 86400)
        if m["midia"] and recente:
            sinal(b, m, "mandou_arquivo_apos_pix")
    return True


def sinal(b, m, tipo):
    b.x("INSERT OR IGNORE INTO sinais VALUES(?,?,?,?)", m["user_id"], tipo, m["id"], m["ts"])


def titulo_do_html(pagina: str) -> str | None:
    """Nome do grupo na página pública do convite; None se expirou ou não aparece."""
    m = re.search(r'<div class="tgme_page_title"[^>]*>(.*?)</div>', pagina, re.S)
    if not m:
        return None
    nome = re.sub(r"<i\b.*?</i>", "", m.group(1), flags=re.S)  # selo de verificado
    return html.unescape(re.sub(r"<[^>]+>", "", nome)).strip() or None


def buscar_titulo(link: str) -> str | None:
    pedido = urllib.request.Request("https://" + link, headers={"User-Agent": "Mozilla/5.0"})
    with urllib.request.urlopen(pedido, timeout=15) as r:
        return titulo_do_html(r.read(300_000).decode("utf-8", "replace"))
