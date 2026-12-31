"""Testes da IA local, com um llama-server de mentira. Rodar: python -m unittest test_ia_local"""
import asyncio
import ctypes
import json
import pathlib
import subprocess
import sys
import tempfile
import time
import unittest
from ctypes import wintypes
from unittest import mock

import ia
import ia_local
import monitor
import motor
import regras
import relatorio
from banco import Banco

PYTHON = getattr(sys, "_base_executable", sys.executable)  # o python do .venv só repassa para este
# Recebe os mesmos argumentos do llama-server. O arquivo do modelo diz como se comportar e "pedidos" guarda o que chegou.
SERVIDOR = r'''
import http.server, json, os, pathlib, sys, time
a = sys.argv
valor = lambda n: a[a.index(n) + 1]
modelo = pathlib.Path(valor("-m"))
jeito = lambda: json.loads(modelo.read_text("utf-8"))
with open(modelo.with_name("ligou"), "a") as f:
    f.write(" ".join(valor(n) for n in ("--device", "-ngl") if n in a) + "\n")
assert (valor("--host"), valor("-t"), valor("-c")) == ("127.0.0.1", "4", "4096")
if jeito().get("nao_abre") or jeito().get("cai_com_placa") and "--device" not in a or os.environ["LLAMA_API_KEY"] in a:
    sys.exit(1)
nasceu = time.time()

class S(http.server.BaseHTTPRequestHandler):
    def responder(self, status, corpo):
        self.send_response(status)
        self.end_headers()
        self.wfile.write(corpo if isinstance(corpo, bytes) else json.dumps(corpo).encode())

    def do_GET(self):
        self.responder(200 if time.time() - nasceu >= jeito().get("carrega", 0) else 503, {})

    def do_POST(self):
        p = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        if self.headers["Authorization"] != "Bearer " + os.environ["LLAMA_API_KEY"]:
            return self.responder(401, {})
        with open(modelo.with_name("pedidos"), "a", encoding="utf-8") as f:
            f.write(json.dumps(p, ensure_ascii=False) + "\n")
        j, texto = jeito(), p["messages"][1]["content"]
        time.sleep(j.get("demora", 0))
        if j.get("cai_lendo"):
            os._exit(1)
        if "status" in j:
            return self.responder(j["status"], j.get("corpo", "").encode())
        padrao = {"categoria": "nenhum"} if "categoria" in p["response_format"]["json_schema"]["schema"]["properties"] else {"destino": "nenhum", "trecho": ""}
        r = next((r for t, r in j.get("respostas", {}).items() if t in texto), padrao)
        r = r if isinstance(r, str) else json.dumps(r)
        self.responder(200, {"choices": [{"finish_reason": j.get("fim", "stop"), "message": {"content": r}}]})

    def log_message(self, *_):
        pass

http.server.ThreadingHTTPServer(("127.0.0.1", int(valor("--port"))), S).serve_forever()
'''
AGORA = int(time.time())


class Base(unittest.TestCase):
    def setUp(self):
        self.pasta = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.dir = pathlib.Path(self.pasta.name)
        (self.dir / "falso.py").write_text(SERVIDOR, "utf-8")
        self.b = Banco(str(self.dir / "monitor.db"))
        self.local = ia_local.Local("x", self.dir / "Modelo-2B.gguf")
        self.local.comando = [PYTHON, "-I", str(self.dir / "falso.py")]
        self.jeito()
        self.m = monitor.Monitor(self.b, None, self.local)
        self.m.avisar = lambda *a, **k: None
        self.m.espera_ia = 60

    def tearDown(self):
        self.local.desligar()
        self.b.c.close()
        self.pasta.cleanup()

    def jeito(self, **k):
        (self.dir / "Modelo-2B.gguf").write_text(json.dumps(k), "utf-8")

    def linhas(self, nome):
        arq = self.dir / nome
        return arq.read_text("utf-8").splitlines() if arq.exists() else []

    def msg(self, i, uid, texto, bot=False):
        regras.processar(self.b, {"id": i, "user_id": uid, "do_bot": bot, "ts": AGORA + i, "texto": texto, "links": [], "midia": False})

    def rodar(self, **k):
        return asyncio.run(self.m.rodar_ia(**k))

    def leituras(self):
        return [tuple(r) for r in self.b.q("SELECT msg_id, categoria, trecho FROM leituras_ia ORDER BY msg_id, categoria")]

    def esperar(self, cond, seg=30):
        fim = time.time() + seg
        while not cond():
            self.assertLess(time.time(), fim, (self.local.situacao, self.local.erro))
            time.sleep(0.05)


class Leitura(Base):
    def test_categorias(self):
        self.msg(1, 5, "Oi, tudo bem?", bot=True)
        self.msg(2, 5, "paguei direto pro João, cpf 123.456.789-00 a@b.com")
        self.msg(3, 5, "e caí em outro grupo")
        self.msg(4, 5, "/start")
        self.msg(5, 6, "gostei muito")
        self.jeito(respostas={"João": {"categoria": "pagar_por_fora"}, "outro grupo": {"categoria": "outro_grupo"}})
        self.assertEqual(self.rodar(), 4)  # um texto do bot e três mensagens
        self.assertEqual(self.rodar(), 0)
        self.assertEqual(self.leituras(), [(2, "pagar_por_fora", "paguei direto pro João, cpf [número] [e-mail]"), (3, "outro_grupo", "e caí em outro grupo")])
        self.assertEqual(len(self.linhas("pedidos")), 4)  # o /start não é perguntado
        self.assertIn(("Indício de pagamento por fora", 1, 5), [(c["tipo"], c["peso"], c["user_id"]) for c in relatorio.casos(self.b)])
        pedidos = "\n".join(self.linhas("pedidos"))
        self.assertIn("João", pedidos)
        self.assertNotIn("123.456", pedidos)
        self.assertNotIn("a@b.com", pedidos)
        p = json.loads(self.linhas("pedidos")[-1])
        self.assertEqual((p["temperature"], p["chat_template_kwargs"], p["response_format"]["type"]), (0, {"enable_thinking": False}, "json_schema"))
        self.assertEqual(self.linhas("ligou"), ["99"])

    def test_texto_do_bot_lido_uma_vez(self):
        fora = "Para pagar R$ {},90 chame @fulano. Pedido {} {}"
        self.msg(12, 2, fora.format(19, "a8f3e1b2c4", "https://t.me/+AbCd1234efgh"), bot=True)
        self.msg(11, 1, fora.format(29, "b7c1d2e3f4", "https://t.me/+ZzYy9876wxyz"), bot=True)
        self.msg(13, 3, "Copie o código Pix: 00020126xyz", bot=True)
        self.jeito(respostas={"@fulano": {"destino": "outra_pessoa", "trecho": "chame @fulano"},
                              "Copie": {"destino": "outra_pessoa", "trecho": "chame outra pessoa"}})
        self.assertEqual(self.rodar(), 2)
        self.assertEqual(self.leituras(), [(11, "pagar_por_fora", "chame @fulano")])
        self.assertNotIn("00020126", "".join(self.linhas("pedidos")))
        self.msg(14, 4, fora.format(39, "c1c1c1c1c1", "https://t.me/+QqQq1111qqqq"), bot=True)
        self.assertEqual((self.rodar(), len(self.linhas("pedidos"))), (0, 2))
        self.msg(15, 4, fora.format(39, "c1c1c1c1c1", "").replace("@fulano", "@fulano2"), bot=True)  # outro contato: lê de novo
        self.assertEqual((self.rodar(), len(self.linhas("pedidos"))), (1, 3))

    def test_cobranca_com_contato_vira_indicio(self):
        """O modelo pequeno às vezes chama de cobrança normal um texto que manda pagar em outro contato."""
        self.msg(1, 1, "Compre com desconto no bot @outro_bot", bot=True)
        self.msg(2, 1, "Pague com o Pix abaixo", bot=True)
        self.jeito(respostas={"Compre": {"destino": "proprio_bot", "trecho": "Compre com desconto no bot @outro_bot"},
                              "Pague": {"destino": "proprio_bot", "trecho": "Pague com o Pix abaixo"}})
        self.rodar()
        self.assertEqual(self.leituras(), [(1, "pagar_por_fora", "Compre com desconto no bot @outro_bot")])

    def test_codigo_do_texto(self):
        c = regras.codigo_do_texto
        self.assertEqual(c("Total: R$ 19,90 às 10:30"), c("Total: R$ 5 às 9:05"))
        self.assertEqual(c("Entre: https://t.me/+AAA"), c("Entre: t.me/joinchat/BBB"))
        self.assertNotEqual(c("Pague em t.me/loja1"), c("Pague em t.me/loja2"))
        self.assertNotEqual(c("Pague para @loja1"), c("Pague para @loja2"))
        self.assertNotEqual(c("Pix: 11999998888"), c("Pix: 21988887777"))
        self.assertNotEqual(c("Pix: 123.456.789-00"), c("Pix: 987.654.321-00"))
        self.assertNotEqual(c("Pix: 1b4e28ba-2fa1-11d2-883f-0016d3cca427"), c("Pix: 6fa459ea-ee8a-3ca4-894e-db77e160355e"))
        self.assertNotEqual(c("Pague em https://wa.me/5511999998888"), c("Pague em https://wa.me/5521988887777"))
        self.assertNotEqual(c("Pague em https://a.com/x"), c("Pague em https://b.com/x"))
        self.assertEqual(c("Pague em https://checkout.stripe.com/c/pay/cs_live_a1"), c("Pague em https://checkout.stripe.com/c/pay/cs_live_b2"))

    def test_falha_nao_perde_a_fila(self):
        for uid in (1, 2, 3):
            self.msg(uid, uid, "já paguei o pix")
        por_ler = lambda: self.b.q("SELECT COUNT(*) FROM mensagens WHERE ia=0")[0][0]
        self.jeito(status=500)
        self.assertEqual((self.rodar(), por_ler(), self.local.situacao), (0, 3, "erro"))
        self.jeito()
        self.assertEqual((self.rodar(), por_ler(), self.local.erro), (2, 1, ""))  # a que falhou espera a vez dela
        self.assertEqual(self.rodar(), 0)
        self.m.adiadas = {k: (n, 0) for k, (n, _) in self.m.adiadas.items()}
        self.assertEqual((self.rodar(), por_ler()), (1, 0))

    def test_resposta_que_nao_serve(self):
        lida = lambda: self.b.q("SELECT ia FROM mensagens ORDER BY id DESC LIMIT 1")[0][0]
        for i, k in enumerate(({"fim": "length", "respostas": {"paguei": {"categoria": "diz_que_pagou"}}},
                               {"respostas": {"paguei": '{"categ'}}, {"respostas": {"paguei": "[]"}}, {"respostas": {"paguei": {"categoria": "inventada"}}},
                               {"status": 400, "corpo": "exceeds the available context size"}), 1):
            self.jeito(**k)
            self.msg(i, i, "já paguei")
            self.assertEqual((self.rodar(), lida(), self.leituras()), (1, 2, []), k)
        self.jeito(status=400, corpo="unknown field")  # pedido recusado por outro motivo não é culpa da conversa
        self.msg(9, 9, "já paguei")
        self.assertEqual((self.rodar(), lida()), (0, 0))

    def test_lote_limitado_e_conversa_comprida(self):
        for uid in range(1, 5):
            self.msg(uid, uid, "bom dia")
        self.assertEqual(self.rodar(limite=3), 3)
        with mock.patch.object(monitor, "TEMPO_IA", -1):
            self.assertEqual(self.rodar(), 0)
        self.assertEqual(self.rodar(), 1)
        for i in range(10, 25):
            self.msg(i, 9, f"n{i} " + "x" * 2000)
        antes = len(self.linhas("pedidos"))
        self.assertEqual((self.rodar(limite=10), self.rodar(limite=10), self.rodar()), (10, 5, 0))  # nenhuma fica para trás
        lidos = [json.loads(l)["messages"][1]["content"] for l in self.linhas("pedidos")[antes:]]
        self.assertEqual({x.split()[3] for x in lidos}, {f"n{i}" for i in range(10, 25)})
        self.assertLess(max(map(len, lidos)), 900)

    def test_uma_resposta_ruim_nao_perde_as_outras(self):
        self.msg(1, 1, "paguei direto pro João")
        self.msg(2, 1, "mensagem ruim")
        self.jeito(respostas={"João": {"categoria": "pagar_por_fora"}, "ruim": "{"})
        self.assertEqual(self.rodar(), 2)
        self.assertEqual((self.leituras(), [r[0] for r in self.b.q("SELECT ia FROM mensagens ORDER BY id")]), ([(1, "pagar_por_fora", "paguei direto pro João")], [1, 2]))


class Servidor(Base):
    def test_achar(self):
        with mock.patch.object(ia_local, "PASTA", self.dir / "IA"):
            self.assertIsNone(ia_local.achar())
            for p in ("bin", "baixados"):
                (self.dir / "IA" / p).mkdir(parents=True)
            for nome in ("bin/llama-server.exe", "baixados/a.gguf", "mmproj-x.gguf", "Modelo.gguf.part", "Modelo.part.gguf"):
                (self.dir / "IA" / nome).write_text("x")
            self.assertIsNone(ia_local.achar())
            (self.dir / "IA/A-4B.gguf").write_text("x" * 50)
            (self.dir / "IA/Z-2B.gguf").write_text("x" * 9)
            self.assertEqual([p.name for p in ia_local.achar()], ["llama-server.exe", "Z-2B.gguf"])
            self.assertIsInstance(monitor.escolher_ia("chave"), ia_local.Local)  # a local vem antes da Anthropic
        with mock.patch.object(ia_local, "PASTA", self.dir / "nada"):
            self.assertIsNone(monitor.escolher_ia(None))

    def test_sem_nada_para_ler_nao_liga(self):
        self.assertEqual((self.rodar(), self.local.situacao, self.linhas("ligou")), (0, "parada", []))

    def test_nao_abre_e_espera_para_tentar(self):
        self.jeito(nao_abre=True)
        self.msg(1, 1, "bom dia")
        self.assertEqual((self.rodar(), self.local.situacao, len(self.linhas("ligou"))), (0, "erro", 2))
        self.rodar()
        self.assertEqual((len(self.linhas("ligou")), self.b.q("SELECT ia FROM mensagens")[0][0]), (2, 0))

    def test_cai_com_a_placa_e_segue_sem_ela(self):
        self.jeito(cai_com_placa=True)
        self.msg(1, 1, "bom dia")
        self.assertEqual((self.rodar(), self.linhas("ligou")), (1, ["99", "none 0"]))
        self.local.desligar()
        self.msg(2, 1, "boa tarde")
        self.assertEqual((self.rodar(), self.linhas("ligou")), (1, ["99", "none 0", "none 0"]))

    def test_cai_lendo(self):
        self.jeito(cai_lendo=True)
        self.msg(1, 1, "bom dia")
        self.assertEqual((self.rodar(), self.b.q("SELECT ia FROM mensagens")[0][0]), (0, 0))
        self.jeito()
        self.m.adiadas.clear()
        self.esperar(lambda: not self.local.viva())
        self.assertEqual((self.rodar(), self.linhas("ligou")), (1, ["99", "none 0"]))

    def test_carregar_nao_segura_o_monitor(self):
        self.jeito(carrega=3)
        self.m.espera_ia = 0.2
        self.msg(1, 1, "bom dia")
        inicio = time.monotonic()
        self.assertEqual((self.rodar(), self.local.situacao), (0, "carregando"))
        self.assertLess(time.monotonic() - inicio, 2)
        self.esperar(lambda: self.local.situacao == "pronta")
        self.assertEqual((self.rodar(), len(self.linhas("ligou"))), (1, 1))

    def test_desliga_sozinha_e_liga_de_novo(self):
        with mock.patch.object(ia_local, "OCIOSA", 1):
            self.msg(1, 1, "bom dia")
            self.assertEqual(self.rodar(), 1)
            self.esperar(lambda: self.local.situacao == "parada")
            self.assertIsNone(self.local.processo)
            self.msg(2, 1, "boa tarde")
            self.assertEqual((self.rodar(), len(self.linhas("ligou"))), (1, 2))
        self.local.desligar()
        self.local.desligar()

    def test_cancelar_no_meio(self):
        self.jeito(demora=60)
        self.msg(1, 1, "bom dia")

        async def roda():
            t = asyncio.create_task(self.m.rodar_ia())
            while self.local.situacao != "lendo":
                await asyncio.sleep(0.05)
            p = self.local.processo
            t.cancel()
            await asyncio.wait({t})
            await asyncio.to_thread(self.local.desligar)
            return p
        inicio = time.monotonic()
        p = asyncio.run(roda())  # só termina quando a thread da pergunta também termina
        self.assertLess(time.monotonic() - inicio, 45)
        self.assertIsNotNone(p.poll())
        self.assertEqual((self.local.situacao, self.b.q("SELECT ia FROM mensagens")[0][0]), ("parada", 0))

    def test_desligar_enquanto_carrega(self):
        self.jeito(carrega=60)
        asyncio.run(self.local.preparar(0.1))
        self.esperar(lambda: self.linhas("ligou"))
        p = self.local.processo
        self.local.desligar()
        self.assertIsNotNone(p.poll())
        self.assertEqual((self.local.situacao, self.local.erro), ("parada", ""))

    def test_filho_morre_com_o_programa(self):
        """Um Python liga um processo inofensivo, prende no grupo e é encerrado à força, sem chance de arrumar nada."""
        codigo = ("import subprocess, sys, time; sys.path.insert(0, sys.argv[1]); import ia_local\n"
                  "p = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(120)'], stdout=subprocess.DEVNULL)\n"
                  "g = ia_local.prender(p); print(p.pid, flush=True); time.sleep(120)")
        pai = subprocess.Popen([PYTHON, "-c", codigo, str(pathlib.Path(ia_local.__file__).parent)], stdout=subprocess.PIPE, text=True)
        k = ctypes.WinDLL("kernel32")
        k.OpenProcess.argtypes, k.OpenProcess.restype = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD], wintypes.HANDLE
        k.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
        k.CloseHandle.argtypes = [wintypes.HANDLE]
        filho = k.OpenProcess(0x100000, False, int(pai.stdout.readline()))  # SYNCHRONIZE
        try:
            self.assertTrue(filho)
            self.assertEqual(k.WaitForSingleObject(filho, 500), 0x102)  # ainda rodando
            pai.kill()
            self.assertEqual(k.WaitForSingleObject(filho, 10000), 0)    # acabou junto com o pai
        finally:
            pai.kill()
            pai.wait()
            pai.stdout.close()
            k.CloseHandle(filho)


class NoPainel(Base):
    def setUp(self):
        super().setUp()
        self.motor = motor.Motor(str(self.dir / "monitor.db"))

    def estado(self):
        return self.motor.estado(self.b)["ia"]

    def test_estado(self):
        with mock.patch.object(ia_local, "achar", return_value=None):
            self.assertEqual(self.estado(), {"ligada": True, "tipo": "nenhuma", "modelo": "", "situacao": "parada", "erro": "", "lidas": 0, "na_fila": 0, "sem_leitura": 0})
        self.motor.achada = (float("-inf"), None)
        for i, (uid, texto) in enumerate(((1, "bom dia"), (1, "boa tarde"), (2, "bom dia"), (3, "bom dia"), (3, "ok obrigado"), (4, "/start"), (5, "oi"))):
            self.msg(i + 1, uid, texto)
        self.b.x("UPDATE mensagens SET ia=1 WHERE user_id=1 OR id=4")
        self.b.x("UPDATE mensagens SET ia=2 WHERE user_id=2")
        with mock.patch.object(ia_local, "achar", return_value=(pathlib.Path("a.exe"), pathlib.Path("Qwen3.5-2B.Q4_K_M.gguf"))) as achar:
            for _ in range(3):
                e = self.estado()
            self.assertEqual(achar.call_count, 1)
            self.assertEqual(e, {"ligada": True, "tipo": "local", "modelo": "Qwen3.5-2B.Q4_K_M", "situacao": "parada", "erro": "", "lidas": 1, "na_fila": 1, "sem_leitura": 1})
            self.assertTrue(asyncio.run(self.motor._ver_ia(None))[1])
        self.motor.m = self.m
        self.local.erro = "A IA local não abriu."
        self.assertEqual((self.estado()["situacao"], self.estado()["erro"]), ("erro", "A IA local não abriu."))
        self.assertEqual(asyncio.run(self.motor._ver_ia(None)), ("A IA local não abriu.", False))

    def test_botao_desliga_no_meio_da_leitura(self):
        self.motor.m = self.m
        self.msg(1, 1, "bom dia")
        self.jeito(demora=60)

        async def roda():
            t = asyncio.create_task(self.m.rodar_ia())
            while self.local.situacao != "lendo":
                await asyncio.sleep(0.05)
            p = self.local.processo
            await asyncio.to_thread(self.motor.ligar_ia, False)
            return p, await t
        p, lidas = asyncio.run(roda())
        self.assertIsNotNone(p.poll())
        e = self.estado()
        self.assertEqual((lidas, e["ligada"], e["situacao"], e["erro"], e["na_fila"], self.m.adiadas), (0, False, "parada", "", 1, {}))
        self.assertEqual((self.local.situacao, self.local.sem_placa, self.rodar(), len(self.linhas("ligou"))), ("parada", False, 0, 1))
        self.assertEqual(asyncio.run(self.motor._ver_ia(None)), ("Desligada em Ajustes", True))
        self.assertFalse(motor.Motor(self.motor.db)._ler("ia_ligada", True))  # vale depois de reabrir
        self.jeito()
        self.motor.ligar_ia(True)
        self.assertEqual((self.rodar(), self.estado()["lidas"], self.linhas("ligou")), (1, 1, ["99", "99"]))

    def test_botao_desliga_enquanto_carrega(self):
        self.motor.m = self.m
        self.msg(1, 1, "bom dia")
        self.jeito(carrega=60)
        self.m.espera_ia = 0.1
        self.rodar()
        self.esperar(lambda: self.linhas("ligou"))
        p = self.local.processo
        self.motor.ligar_ia(False)
        self.assertIsNotNone(p.poll())
        self.m.b.set_meta("ia_ligada", True)  # como se a leitura já tivesse passado da primeira conferência
        self.assertEqual(self.rodar(), 0)
        # o pior instante: o pedido de abrir já saiu quando a IA foi desligada
        self.local.fim, self.local.carregando = ia_local.threading.Event(), True
        self.local._cuidar(self.local.fim)
        self.assertEqual((self.local.situacao, self.local.erro, self.local.processo, len(self.linhas("ligou"))), ("parada", "", None, 1))

    def test_botao_zera_o_erro(self):
        self.motor.m = self.m
        self.msg(1, 1, "bom dia")
        self.jeito(nao_abre=True)
        self.rodar()
        self.assertEqual(self.estado()["situacao"], "erro")
        self.motor.ligar_ia(False)
        self.assertEqual((self.estado()["situacao"], self.estado()["erro"], self.estado()["tipo"]), ("parada", "", "local"))
        self.jeito()
        self.motor.ligar_ia(True)
        self.assertEqual((self.rodar(), self.estado()["erro"]), (1, ""))

    def test_botao_com_a_anthropic(self):
        self.motor.m = self.m
        self.m.ia = "cliente"
        for uid in (1, 2):
            self.msg(uid, uid, "bom dia")

        async def ler(*_):
            self.motor.ligar_ia(False)  # desligaram durante a primeira leitura
            return []
        with mock.patch.object(ia, "ler", ler):
            self.assertEqual((self.rodar(), self.rodar(), self.estado()["na_fila"]), (1, 0, 1))
        self.m.ia = None  # chave recusada: ligar de novo faz outra tentativa
        with mock.patch.object(monitor, "escolher_ia", return_value="outro"):
            self.motor.ligar_ia(True)
        self.assertEqual(self.m.ia, "outro")

    def test_desligar_o_monitor_desliga_a_ia(self):
        import test_motor
        self.msg(1, 1, "bom dia")
        self.jeito(demora=60)
        self.motor.pausa = 0
        self.motor._cliente = lambda env: test_motor.Telegram()
        self.motor._webhook = lambda t: ""
        self.motor.salvar_chaves({"TG_API_ID": "123", "TG_API_HASH": test_motor.HASH, "BOT_TOKEN": test_motor.TOKEN})
        with mock.patch.object(monitor, "escolher_ia", return_value=self.local):
            self.motor.ligar()
            self.esperar(lambda: self.local.situacao == "lendo", 60)
            antes = self.motor.m.copiado
            self.esperar(lambda: self.motor.m.copiado > antes)  # a cópia das mensagens segue enquanto a IA lê
            self.assertEqual(self.local.situacao, "lendo")
            p = self.local.processo
            self.motor.desligar()
        self.motor.laco.call_soon_threadsafe(self.motor.laco.stop)
        self.assertIsNotNone(p.poll())
        self.assertEqual(self.motor.situacao, "desligado")


class SemBibliotecas(unittest.TestCase):
    def test_caminho_local_nao_carrega_anthropic(self):
        codigo = "import sys, ia, ia_local, monitor, motor; print([m for m in ('anthropic', 'pydantic') if m in sys.modules])"
        r = subprocess.run([sys.executable, "-c", codigo], cwd=pathlib.Path(ia.__file__).parent, capture_output=True, text=True, timeout=300)
        self.assertEqual(r.stdout.strip(), "[]", r.stderr)


if __name__ == "__main__":
    unittest.main()
