"""Guarda a conversa de cada cliente que pagou em arquivos separados, dentro da pasta Provas.

Nada é regravado: quando a conversa muda, nasce um arquivo novo. O registro.txt anota o código (SHA-256) de cada
arquivo e cada linha depende da anterior, então dá para notar se alguém mexer em um deles depois."""
import hashlib
import html
import json
import pathlib
import re
import sqlite3
import threading
import time
from datetime import datetime

import relatorio
from banco import Banco
from plataforma import PAGAS

COPIAS = 14  # quantas cópias diárias do banco ficam
INTERVALO, ESPERA = 60, 600  # uma conversa em andamento ganha no máximo um arquivo a cada 10 minutos
NA_STRIPE = {"pago": "concluído (pago)", "aberto": "aberto, não pago", "na_fila": "ainda não conferido",
             "nao_pago": "venceu sem pagamento até a última conferência", "sem_saber": "prazo vencido, sem como saber"}
hora = lambda ts: datetime.fromtimestamp(ts).astimezone().strftime("%d/%m/%Y %H:%M:%S (UTC%z)")
sha = lambda dados: hashlib.sha256(dados).hexdigest()


def pagantes(pagamentos: list[dict]) -> dict:
    """Quem pagou, segundo o bot, a Stripe ou a plataforma."""
    saida = {}
    for p in pagamentos:
        motivos = (["o bot confirmou"] if p["pago"] else []) + (
            ["checkout pago na Stripe"] if p["stripe"] and p["stripe"]["situacao"] == "pago" else []) + (
            ["venda paga na plataforma"] if p["plataforma"] and p["plataforma"]["status"] in PAGAS else [])
        if motivos:
            saida.setdefault(p["user_id"], []).append((p, motivos))
    return saida


def documento(b: Banco, uid: int, nome: str, pagos: list) -> tuple[str, str]:
    """A página da conversa (sem a hora em que foi gerada) e o código do conteúdo."""
    e = lambda x: html.escape(str(x))
    linhas, vistos = [], set()
    sumidas = {r["id"]: r for r in b.q("SELECT v.* FROM vistas v JOIN mensagens m ON m.id=v.id WHERE m.user_id=? AND v.sumiu IS NOT NULL", uid)}
    for m in b.q("SELECT rowid r, * FROM mensagens WHERE user_id=? ORDER BY id, r", uid):
        obs = "versão editada" if m["id"] in vistos else ""
        if m["id"] in sumidas:
            s = sumidas[m["id"]]
            obs += (" | " if obs else "") + f"SUMIU DO TELEGRAM. Vi que não existia mais em {hora(s['sumiu'])}" + (
                f"; ainda existia em {hora(s['visto'])}" if s["visto"] else "")
        vistos.add(m["id"])
        links = "".join(f"<br><small>Link: {e(l)}</small>" for l in json.loads(m["links"] or "[]"))
        linhas.append(f"<tr><td>{m['id']}<td>{hora(m['ts'])}<td>{'Bot' if m['do_bot'] else 'Cliente'}<td><pre>{e(m['texto'])}</pre>{links}"
                      f"{'<br><small>(foto ou arquivo, não guardado)</small>' if m['midia'] else ''}<td>{e(obs)}</tr>")
    itens = "".join(f"<li>{hora(p['ts'])}: {e(', '.join(motivos))}</li>" for p, motivos in pagos)
    ck = "".join(f"<li>{e(c['id'])}: enviado em {hora(c['ts'])}, {e(situacao)}</li>" for c, situacao in _checkouts(b, uid))
    corpo = (f"<h1>Conversa do bot @{e(b.meta('bot', ''))} com {e('@' + nome if nome else 'cliente sem usuário')}</h1>"
             f"<p>ID do Telegram: {uid}. Mensagens guardadas: {len(vistos)}. Já sumiram do Telegram: {len(sumidas)}.</p>"
             f"<h2>Sinais de pagamento</h2><ul>{itens}</ul>" + (f"<h2>Checkouts da Stripe</h2><ul>{ck}</ul>" if ck else "")
             + f"<h2>Mensagens</h2><table><tr><th>Número<th>Data<th>De<th>Texto<th>Observação</tr>{''.join(linhas)}</table>")
    return corpo, sha(corpo.encode())


def _checkouts(b, uid):
    import checkouts
    for c in b.q("SELECT * FROM checkouts WHERE user_id=? ORDER BY ts", uid):
        s = checkouts.situacao(c, int(time.time()))
        visto = c["fechado"] or c["aberto"]
        yield c, NA_STRIPE[s] + (f", página vista em {hora(visto)}" if visto else "")


def guardar(b: Banco, pasta: pathlib.Path) -> int:
    """Escreve as conversas pagas que são novas ou mudaram. Devolve quantos arquivos criou."""
    nomes = {r["id"]: r["username"] for r in b.q("SELECT * FROM usuarios")}
    feitas = {r["user_id"]: r for r in b.q("SELECT * FROM provas")}
    agora, novos = int(time.time()), 0
    for uid, pagos in pagantes(relatorio.pagamentos(b)).items():
        antes = feitas.get(uid)
        if antes and agora - antes["ts"] < ESPERA:
            continue
        corpo, codigo = documento(b, uid, nomes.get(uid) or "", pagos)
        if antes and antes["codigo"] == codigo and (pasta / antes["arquivo"]).exists():
            continue
        apelido = re.sub(r"\W", "", nomes.get(uid) or "")
        sub = pasta / (f"{uid} {apelido}".strip())
        sub.mkdir(parents=True, exist_ok=True)
        arq = sub / datetime.fromtimestamp(agora).strftime("%Y-%m-%d %Hh%Mm%Ss.html")
        dados = ("<!doctype html><html lang=pt-BR><meta charset=utf-8><title>Conversa guardada</title><style>body{font:14px sans-serif;margin:24px}"
                 "table{border-collapse:collapse;width:100%}td,th{border:1px solid #999;padding:6px;text-align:left;vertical-align:top}"
                 "pre{white-space:pre-wrap;overflow-wrap:anywhere;font:inherit;margin:0}small{overflow-wrap:anywhere}</style>"
                 f"{corpo}<p>Arquivo gerado em {hora(agora)} pelo Gestor de roubos, com as mensagens lidas do Telegram.</p></html>").encode()
        with open(arq, "xb") as f:  # "x": nunca passa por cima de um arquivo que já existe
            f.write(dados)
        nome = arq.relative_to(pasta).as_posix()
        registro = pasta / "registro.txt"
        ultima = registro.read_text("utf-8").splitlines()[-1] if registro.exists() and registro.stat().st_size else ""
        with open(registro, "a", encoding="utf-8", newline="\n") as f:
            f.write(f"{hora(agora)}\t{nome}\t{sha(dados)}\t{sha((ultima + nome + sha(dados)).encode())}\n")
        b.x("INSERT OR REPLACE INTO provas VALUES(?,?,?,?)", uid, codigo, agora, nome)
        novos += 1
    return novos


def conferir(pasta: pathlib.Path) -> list[str]:
    """Arquivos que sumiram ou foram mexidos depois de guardados."""
    registro, ruins, ultima = pasta / "registro.txt", [], ""
    for linha in registro.read_text("utf-8").splitlines() if registro.exists() else []:
        partes = linha.split("\t")
        if len(partes) != 4 or partes[3] != sha((ultima + partes[1] + partes[2]).encode()):
            ruins.append("registro.txt")
            break
        arq = pasta / partes[1]
        if not arq.exists() or sha(arq.read_bytes()) != partes[2]:
            ruins.append(partes[1])
        ultima = linha
    return ruins


def copiar_banco(b: Banco, pasta: pathlib.Path) -> bool:
    """Uma cópia por dia do banco com todos os chats, pagos ou não."""
    arq = pasta / f"{datetime.now():%Y-%m-%d}.db"
    if arq.exists():
        return False
    pasta.mkdir(exist_ok=True)
    parcial = pasta / "copiando.tmp"
    parcial.unlink(missing_ok=True)
    c = sqlite3.connect(parcial)
    try:
        b.c.backup(c)
    finally:
        c.close()
    parcial.replace(arq)
    for velha in sorted(pasta.glob("????-??-??.db"))[:-COPIAS]:
        velha.unlink()
    return True


class Guarda:
    def __init__(self, caminho_db: str):
        self.db, self.erro, self.linha = caminho_db, "", None
        self.pasta = pathlib.Path(caminho_db).resolve().parent / "Provas"

    def iniciar(self):
        if self.linha is None:
            self.linha = threading.Thread(target=self._vigiar, daemon=True)
            self.linha.start()

    def _vigiar(self):
        while True:
            self.um()
            time.sleep(INTERVALO)

    def um(self):
        b = None
        try:
            b = Banco(self.db)
            guardar(b, self.pasta)
            copiar_banco(b, self.pasta.parent / "Copias")
            self.erro = ""
        except Exception:
            self.erro = "Não consegui gravar nas pastas Provas e Copias. Veja se há espaço no disco. Tento de novo em um minuto."
        finally:
            if b:
                b.c.close()

    def estado(self, b: Banco) -> dict:
        um, foram = lambda sql: b.q(sql)[0][0], relatorio.apagadas(b).values()
        return {"clientes": um("SELECT COUNT(*) FROM provas"), "erro": self.erro, "pasta": str(self.pasta),
                "conferidas": um("SELECT COUNT(*) FROM vistas WHERE visto IS NOT NULL"),
                "menus": sum(not a["importante"] for a in foram),
                "sumidas": sum(a["importante"] for a in foram)}
