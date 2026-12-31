"""Painel do monitor: página que roda só neste computador e lê o monitor.db.

  python painel.py      abre o painel no navegador (feche a janela para encerrar)
"""
import hashlib
import json
import pathlib
import re
import secrets
import sqlite3
import tempfile
import time
import urllib.request
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlsplit

import plataforma
import regras
import relatorio
from banco import Banco
from motor import Motor

AQUI = pathlib.Path(__file__).resolve().parent
PORTA = 8765
MARCA = "painel-gestor-roubos-19"
LIMITE_CSV = 50 * 1024 * 1024
OUTRO = "Pix para outro recebedor"


def chave(c: dict) -> str:
    """Identifica o caso entre uma leitura e outra, para lembrar o que já foi conferido."""
    base = json.dumps([c["tipo"], c["user_id"], c["msg_id"], c["ts"], c["prova"]], ensure_ascii=False)
    return hashlib.sha256(base.encode()).hexdigest()[:24]


def dados(b: Banco) -> dict:
    nomes = {r["id"]: r["username"] for r in b.q("SELECT * FROM usuarios")}
    feitos = {r[0] for r in b.q("SELECT chave FROM conferidos")}
    casos = []
    for c in relatorio.casos(b):
        k = chave(c)
        nome = re.split(r" \((?:chave|servidor) ", c["prova"])[0] if c["tipo"] == OUTRO else None
        casos.append({**c, "chave": k, "conferido": k in feitos, "recebedor": nome,
                      "cliente": "@" + nomes[c["user_id"]] if nomes.get(c["user_id"]) else f"ID {c['user_id']}"})
    pagos = relatorio.pagamentos(b)
    for p in pagos:
        p["cliente"] = "@" + nomes[p["user_id"]] if nomes.get(p["user_id"]) else f"ID {p['user_id']}"
    vendas = b.q("SELECT * FROM vendas ORDER BY ts DESC LIMIT 200")
    return {
        "casos": casos,
        "pagamentos": [p for p in pagos if p["pago"]][:1000] + [p for p in pagos if not p["pago"]][:1000],
        "total_pagos": sum(p["pago"] for p in pagos),
        "total_sem": sum(not p["pago"] for p in pagos),
        "total_stripe": sum(bool(p["stripe"]) and p["stripe"]["situacao"] == "pago" for p in pagos),
        "total_sumidas": sum(p["sumidas"] > 0 for p in pagos),
        "valor_pago": round(sum(float(p["valor"]) for p in pagos if p["pago"] and re.fullmatch(r"\d+(\.\d+)?", p["valor"] or "")), 2),
        "conversas": b.q("SELECT COUNT(DISTINCT user_id) FROM mensagens")[0][0],
        "recebedores": relatorio.recebedores(b),
        "minha_lista": b.meta("recebedores", []),
        "avisos": relatorio.avisos(b),
        "vendas": [{"cliente": "@" + v["username"] if v["username"] else (v["telegram_id"] and "ID " + v["telegram_id"]),
                    "txid": v["txid"], "valor": v["valor"], "ts": v["ts"], "arquivo": v["arquivo"]} for v in vendas],
        "total_vendas": b.q("SELECT COUNT(*) FROM vendas")[0][0],
        "mensagens": b.q("SELECT COUNT(DISTINCT id) FROM mensagens")[0][0],
        "bot": b.meta("bot", ""),
        "ligado": time.time() - b.meta("vivo", 0) < 60,
    }


def conversa(b: Banco, uid: int, msg_id: int | None, ts: int, tudo=False) -> list[dict]:
    """Mensagens em volta do caso: 30 até ele e 15 depois. Com `tudo`, a conversa inteira (até 3 mil de cada lado)."""
    campo, ponto = ("id", msg_id) if msg_id is not None else ("ts", ts)
    sql = "SELECT rowid r, * FROM mensagens WHERE user_id=? AND "
    antes = b.q(sql + f"{campo}<=? ORDER BY id DESC, r DESC LIMIT ?", uid, ponto, 3000 if tudo else 30)
    depois = b.q(sql + f"{campo}>? ORDER BY id, r LIMIT ?", uid, ponto, 3000 if tudo else 15)
    saida, vistos = [], set()
    sumiu = relatorio.apagadas(b, uid)
    for m in [*reversed(antes), *depois]:
        saida.append({"id": m["id"], "do_bot": bool(m["do_bot"]), "ts": m["ts"], "texto": m["texto"],
                      "links": [l for l in json.loads(m["links"] or "[]") if re.match(r"(https?://|t\.me/)", l)],
                      "midia": bool(m["midia"]), "editada": m["id"] in vistos, "do_caso": m["id"] == msg_id, "sumiu": sumiu.get(m["id"], {}).get("ts"),
                      "rotina": m["id"] in sumiu and not sumiu[m["id"]]["importante"]})
        vistos.add(m["id"])
    return saida


def aceitar(b: Banco, nome: str, so_este=False):
    """Põe um recebedor na lista dos esperados."""
    nome = nome.strip()[:200]
    if not nome:
        raise ValueError("Este Pix não informa o nome de quem recebe, então não dá para aceitar.")
    # Sem lista, o mais comum valia como esperado: ele entra junto para não virar suspeito.
    lista = b.meta("recebedores", [])
    if not lista and not so_este:
        lista = [r["nome"] for r in relatorio.recebedores(b) if r["ok"] and r["nome"]]
    if nome.casefold() not in {x.casefold() for x in lista}:
        lista.append(nome)
    b.set_meta("recebedores", lista)


def grupo(b: Banco, nome: str, meu: bool):
    """Põe ou tira um grupo da lista e refaz o que dependia dela."""
    nome = nome.strip()[:200]
    if not nome:
        raise ValueError("Escreva o nome do grupo.")
    lista = [g for g in b.meta("meus_grupos", []) if g.casefold() != nome.casefold()] + ([nome] if meu else [])
    b.set_meta("meus_grupos", lista)
    nomes = {g.casefold() for g in lista}
    b.set_meta("ids_grupos", sorted({e["chat_id"] for e in b.q("SELECT DISTINCT chat_id, titulo FROM entradas")
                                     if e["titulo"].casefold() in nomes}))
    b.x("DELETE FROM presenca")


def frase(b: Banco, texto: str, usar: bool):
    """Põe ou tira uma frase de confirmação e relê as conversas guardadas."""
    texto = " ".join(texto.split())[:200]
    if usar and len(texto) < 5:
        raise ValueError("Escreva um pedaço maior da mensagem, com pelo menos 5 letras.")
    lista = [f for f in b.meta("frases", []) if regras.simples(f) != regras.simples(texto)] + ([texto] if usar else [])
    b.set_meta("frases", lista)
    regras.reavaliar(b, forcar=True)


def acao(b: Banco, motor: Motor, rota: str, corpo: bytes, nome_arquivo: str):
    if rota == "/api/vendas":
        nome = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", nome_arquivo).strip(" .")[-120:] or "vendas.csv"
        nome = re.sub(r"(?i)^(con|prn|aux|nul|com\d|lpt\d)(?=\.|$)", r"_\1", nome)  # nomes que o Windows reserva
        with tempfile.TemporaryDirectory() as pasta:
            arq = pathlib.Path(pasta) / nome
            arq.write_bytes(corpo)
            try:
                return relatorio.importar_vendas(b, str(arq))
            except SystemExit as e:
                raise ValueError(str(e)) from None
    p = json.loads(corpo or b"{}")
    if not isinstance(p, dict):
        raise ValueError("Pedido inválido.")
    if rota == "/api/conferir":
        if p["conferido"]:
            b.x("INSERT OR REPLACE INTO conferidos VALUES(?,?)", str(p["chave"]), int(time.time()))
        else:
            b.x("DELETE FROM conferidos WHERE chave=?", str(p["chave"]))
    elif rota == "/api/recebedor":
        if p["esperado"]:
            aceitar(b, str(p["nome"]), bool(p.get("so_este")))
        else:
            b.set_meta("recebedores", [x for x in b.meta("recebedores", [])
                                       if x.casefold() != str(p["nome"]).casefold()])
    elif rota == "/api/grupo":
        grupo(b, str(p["nome"]), bool(p["meu"]))
    elif rota == "/api/frase":
        frase(b, str(p["texto"]), bool(p["usar"]))
    elif rota == "/api/chaves":
        motor.salvar_chaves(p)
    elif rota == "/api/acesso":
        b.set_meta("acesso_feito", True)
    elif rota == "/api/plataforma/entrar":
        motor.plataforma.entrar(str(p["email"]), str(p["senha"]))
    elif rota == "/api/plataforma/sair":
        motor.plataforma.sair()
    elif rota == "/api/checkouts":
        motor.checkouts.ligar(bool(p["ligar"]))
    elif rota == "/api/ia":
        motor.ligar_ia(bool(p["ligar"]))
    elif rota == "/api/ligar":
        motor.ligar()
    elif rota == "/api/desligar":
        motor.desligar()
    elif rota == "/api/verificar":
        return motor.verificar()
    elif rota == "/api/antigas":
        motor.ler_antigas(bool(p["ler"]))
    else:
        raise LookupError("rota")
    return "ok"


def criar_servidor(caminho: str, porta: int = PORTA, motor: Motor | None = None) -> ThreadingHTTPServer:
    motor = motor or Motor(caminho)
    b = Banco(caminho)
    try:
        regras.reavaliar(b)
    except sqlite3.OperationalError:
        pass  # banco ocupado por outra janela: fica para a próxima abertura
    finally:
        b.c.close()
    execucao = secrets.token_hex(8)  # muda a cada abertura: a página antiga percebe e se recarrega
    senha = secrets.token_urlsafe(24)  # só a página aberta por este servidor consegue mudar algo

    class Pedido(BaseHTTPRequestHandler):
        def local(self) -> bool:
            """Recusa outro site que tente chegar aqui usando um endereço próprio."""
            p = self.server.server_port
            return self.headers.get("Host") in (f"127.0.0.1:{p}", f"localhost:{p}")

        def responder(self, codigo, corpo, tipo="application/json; charset=utf-8", extra=()):
            if not isinstance(corpo, bytes):
                corpo = json.dumps(corpo, ensure_ascii=False).encode()
            self.send_response(codigo)
            for k, v in (("Content-Type", tipo), ("Content-Length", str(len(corpo))), ("Cache-Control", "no-store"),
                         ("X-Content-Type-Options", "nosniff"), ("Referrer-Policy", "no-referrer"), *extra):
                self.send_header(k, v)
            self.end_headers()
            self.wfile.write(corpo)

        def tratar(self, fazer):
            if not self.local():
                return self.responder(403, {"erro": "Acesso só por este computador."})
            b = None
            try:
                b = Banco(caminho)
                self.responder(200, fazer(b))
            except ConnectionError:
                pass
            except KeyError:
                self.responder(400, {"erro": "Faltou uma informação no pedido."})
            except LookupError:
                self.responder(404, {"erro": "Não encontrado."})
            except (ValueError, TypeError) as e:
                self.responder(400, {"erro": str(e)})
            except Exception as e:
                self.responder(500, {"erro": "Não deu certo agora. Tente de novo."})
                print("Erro no painel:", type(e).__name__)
            finally:
                if b:
                    b.c.close()

        def relatorio(self):
            b = Banco(caminho)
            try:
                pagina = relatorio.gerar(b)
            finally:
                b.c.close()
            pathlib.Path(caminho).with_name("relatorio.html").write_text(pagina, encoding="utf-8")
            self.responder(200, pagina.encode(), "text/html; charset=utf-8", [
                ("Content-Security-Policy", "default-src 'none'; style-src 'unsafe-inline'; frame-ancestors 'none'")])

        def do_GET(self):
            url = urlsplit(self.path)
            if url.path == "/marca":
                return self.responder(200, MARCA.encode(), "text/plain")
            if url.path == "/" and self.local():
                nonce = secrets.token_urlsafe(16)
                pagina = (AQUI / "painel.html").read_text("utf-8").replace("{{NONCE}}", nonce).replace("{{SENHA}}", senha)
                regra = (f"default-src 'none'; style-src 'nonce-{nonce}'; script-src 'nonce-{nonce}'; "
                         "connect-src 'self'; img-src data:; base-uri 'none'; form-action 'none'; frame-ancestors 'none'")
                return self.responder(200, pagina.encode(), "text/html; charset=utf-8",
                                      [("Content-Security-Policy", regra)])
            if url.path == "/relatorio" and self.local():
                return self.relatorio()
            if url.path == "/api/estado":
                return self.tratar(lambda b: {**motor.estado(b), "execucao": execucao})
            if url.path == "/api/dados":
                return self.tratar(dados)
            if url.path == "/api/plataforma":
                q = {k: v[0] for k, v in parse_qs(url.query).items()}
                return self.tratar(lambda b: plataforma.resumo(b, int(q.get("dias", "30")), q.get("situacao", "")))
            if url.path == "/api/conversa":
                q = {k: v[0] for k, v in parse_qs(url.query).items()}
                return self.tratar(lambda b: conversa(
                    b, int(q.get("uid", "")), int(q["msg"]) if q.get("msg") else None, int(q.get("ts", "0")), q.get("tudo") == "1"))
            self.responder(404, {"erro": "Não encontrado."})

        def do_POST(self):
            tam = self.headers.get("Content-Length", "")
            if not tam.isdigit() or int(tam) > LIMITE_CSV:
                return self.responder(413, {"erro": "Arquivo grande demais (máximo 50 MB)."})
            if not secrets.compare_digest(self.headers.get("X-Painel", "").encode(), senha.encode()):
                falta = int(tam)  # sem ler tudo, o Windows derruba a conexão antes da resposta
                while falta > 0 and (parte := self.rfile.read(min(falta, 65536))):
                    falta -= len(parte)
                return self.responder(403, {"erro": "O programa foi reaberto. Atualize a página."})
            corpo = self.rfile.read(int(tam))
            url = urlsplit(self.path)
            nome = parse_qs(url.query).get("nome", [""])[0]
            self.tratar(lambda b: {"mensagem": acao(b, motor, url.path, corpo, nome)})

        def log_message(self, *a):
            pass

    class Servidor(ThreadingHTTPServer):
        allow_reuse_address = False  # no Windows, True deixaria dois painéis na mesma porta
        daemon_threads = True

    s = Servidor(("127.0.0.1", porta), Pedido)
    s.motor = motor
    return s


def main():
    try:
        s = criar_servidor(str(AQUI / "monitor.db"))
    except OSError:
        try:
            with urllib.request.urlopen(f"http://127.0.0.1:{PORTA}/marca", timeout=3) as r:
                if r.read(100).decode("utf-8", "replace") == MARCA:
                    print("O painel já estava aberto.")
                    webbrowser.open(f"http://127.0.0.1:{PORTA}/")
                    return
        except OSError:
            pass
        s = criar_servidor(str(AQUI / "monitor.db"), 0)
    endereco = f"http://127.0.0.1:{s.server_port}/"
    print("Painel aberto em", endereco)
    print("Deixe esta janela aberta: o monitor funciona dentro dela.")
    print("Para encerrar tudo, feche esta janela.")
    s.motor.retomar()
    s.motor.plataforma.iniciar()
    s.motor.checkouts.iniciar()
    s.motor.provas.iniciar()
    webbrowser.open(endereco)
    try:
        s.serve_forever()
    except KeyboardInterrupt:
        s.motor.desligar(lembrar=False)


if __name__ == "__main__":
    main()
