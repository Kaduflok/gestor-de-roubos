"""Testes do motor, com um Telegram de mentira. Rodar: python -m unittest test_motor"""
import asyncio
import contextlib
import pathlib
import tempfile
import time
import types as tipos
import unittest
from datetime import datetime, timezone
from unittest import mock

import ia_local
import motor
import painel
import regras
from banco import Banco

HASH = "0123456789abcdef" * 2
TOKEN = "11111111:" + "a" * 35
OUTRO = "22222222:" + "b" * 35


class Telegram:
    """Cliente falso: 250 mensagens antigas."""
    def __init__(self, erro=None):
        self.erro, self.ligado = erro, False

    async def start(self, bot_token):
        if self.erro:
            raise self.erro
        self.ligado = True

    async def disconnect(self):
        self.ligado = False

    async def connect(self):
        self.ligado = True

    def is_connected(self):
        return self.ligado

    async def get_me(self):
        return tipos.SimpleNamespace(username="bot_teste")

    def on(self, *_):
        return lambda f: f

    async def get_messages(self, _, ids):
        from telethon import types
        return [types.Message(id=i, peer_id=types.PeerUser(5), date=datetime.now(timezone.utc), message=f"m{i}")
                if i <= 250 else None for i in ids]


class Teste(unittest.TestCase):
    def setUp(self):
        self.pasta = tempfile.TemporaryDirectory()
        self.dir = pathlib.Path(self.pasta.name)
        self.m = motor.Motor(str(self.dir / "monitor.db"))
        self.m.pausa = 0
        sem_ia = mock.patch.object(ia_local, "PASTA", self.dir / "sem IA")  # não liga a IA de verdade deste computador
        sem_ia.start()
        self.addCleanup(sem_ia.stop)
        self.clientes, self.webhooks, self.erro = [], ["https://x/1"], None

        def cliente(env):
            self.clientes.append(Telegram(self.erro))
            return self.clientes[-1]
        self.m._cliente = cliente
        self.m._webhook = lambda t: self.webhooks.pop(0) if len(self.webhooks) > 1 else self.webhooks[0]

    def tearDown(self):
        self.m.desligar(lembrar=False)
        if self.m.laco:
            self.m.laco.call_soon_threadsafe(self.m.laco.stop)
        self.pasta.cleanup()

    def chaves(self, **k):
        self.m.salvar_chaves({"TG_API_ID": "123", "TG_API_HASH": HASH, "BOT_TOKEN": TOKEN, **k})

    def esperar(self, cond, seg=20):
        fim = time.time() + seg
        while not cond():
            self.assertLess(time.time(), fim, (self.m.situacao, self.m.erro))
            time.sleep(0.05)

    def estado(self):
        b = Banco(self.m.db)
        try:
            return self.m.estado(b)
        finally:
            b.c.close()

    def test_chaves_erradas_nao_salvam(self):
        for k, v in (("TG_API_ID", "abc"), ("TG_API_HASH", "x"), ("BOT_TOKEN", "123"), ("BOT_TOKEN", ""),
                     ("BOT_TOKEN", TOKEN + "\nX=1"), ("OUTRA", "1"), ("ANTHROPIC_API_KEY", "a b")):
            with self.assertRaises(motor.Falha):
                self.chaves(**{k: v})
        self.assertFalse((self.dir / ".env").exists())
        with self.assertRaises(motor.Falha):
            self.m.ligar()

    def test_estado_nunca_mostra_a_chave(self):
        self.chaves(ANTHROPIC_API_KEY="sk-ant-" + "z" * 30)
        t = repr(self.estado())
        self.assertNotIn(HASH, t)
        self.assertNotIn("aaa", t)
        self.assertNotIn("zzz", t)
        self.assertEqual(self.estado()["chaves"]["BOT_TOKEN"], "aa")
        self.m.salvar_chaves({"ANTHROPIC_API_KEY": ""})
        self.assertNotIn("ANTHROPIC_API_KEY", self.m.env())

    def test_ligar_desligar_e_ler_antigas(self):
        self.chaves()
        self.m.ligar()
        self.esperar(lambda: self.m.situacao == "ligado")
        e = self.estado()
        self.assertEqual((e["bot"], e["conectado"], e["primeira_mensagem"]), ("bot_teste", True, False))
        with self.assertRaises(motor.Falha):
            self.m.ler_antigas(True)
        b = Banco(self.m.db)
        self.esperar(lambda: b.meta("vivo", 0) > 0)
        b.set_meta("primeiro_id", 250)
        self.m.ler_antigas(True)
        self.esperar(lambda: b.meta("historico_ate") is not None)
        self.m.ler_antigas(False)
        self.assertEqual(self.estado()["leitura"]["andando"], False)
        self.m.ler_antigas(True)
        self.esperar(lambda: b.meta("historico_ate") == 1 and not self.estado()["leitura"]["andando"])
        self.assertEqual(b.q("SELECT COUNT(*) FROM mensagens")[0][0], 249)
        self.assertEqual(self.estado()["leitura"]["faltam"], 0)
        self.m.desligar()
        self.assertEqual((self.m.situacao, b.meta("vivo"), b.meta("ligar_sozinho")), ("desligado", 0, False))
        self.assertFalse(self.clientes[0].ligado)
        b.c.close()

    def test_erro_explicado_sem_token(self):
        self.chaves()
        self.erro = RuntimeError("https://api.telegram.org/bot" + TOKEN)
        self.m.ligar()
        self.esperar(lambda: self.m.situacao == "erro")
        self.assertNotIn("aaa", repr(self.estado()))
        self.erro = None
        self.m.ligar()
        self.esperar(lambda: self.m.situacao == "ligado")

    def test_verificar(self):
        self.chaves()
        r = {i["nome"]: i["certo"] for i in self.m.verificar()["itens"]}
        self.assertEqual(r, {"Telegram": True, "Webhook da plataforma": True, "IA": True, "Seus grupos": False})
        self.assertFalse(self.clientes[0].ligado)
        self.webhooks[:] = ["https://x/1", "https://x/2"]
        r = self.m.verificar()["itens"]
        self.assertEqual((r[1]["nome"], r[1]["certo"]), ("Webhook da plataforma", False))
        self.assertNotIn("https://x", repr(self.estado()))
        self.erro = ConnectionError()
        r = self.m.verificar()["itens"]
        self.assertEqual((r[0]["nome"], r[0]["certo"]), ("Telegram", False))

    def test_trocar_de_bot_separa_as_conversas(self):
        self.chaves()
        b = Banco(self.m.db)
        regras.processar(b, {"id": 1, "user_id": 1, "do_bot": False, "ts": 1, "texto": "oi", "links": [], "midia": False})
        b.set_meta("ultimo_id", 1)
        b.set_meta("meus_grupos", ["VIP"])
        (self.dir / "sessao_bot.session").write_text("x")
        self.m.salvar_chaves({"BOT_TOKEN": "11111111:" + "c" * 35})
        self.assertEqual(b.q("SELECT COUNT(*) FROM mensagens")[0][0], 1)
        self.m.salvar_chaves({"BOT_TOKEN": OUTRO})
        self.assertEqual((b.q("SELECT COUNT(*) FROM mensagens")[0][0], b.meta("ultimo_id"), b.meta("meus_grupos")), (0, None, ["VIP"]))
        b.c.close()
        c = Banco(str(self.dir / "monitor do bot 11111111.db"))
        self.assertEqual((c.q("SELECT texto FROM mensagens")[0][0], c.meta("ultimo_id")), ("oi", 1))
        c.c.close()
        self.assertFalse((self.dir / "sessao_bot.session").exists())

    def test_outra_janela(self):
        self.chaves()
        b = Banco(self.m.db)
        b.set_meta("vivo", int(time.time()))
        self.assertEqual(self.estado()["situacao"], "fora")
        with self.assertRaises(motor.Falha):
            self.m.verificar()
        self.m.ligar()
        time.sleep(0.5)
        b.set_meta("vivo", int(time.time()) + 1)
        self.esperar(lambda: self.m.situacao == "erro")
        self.assertIn("outra janela", self.m.erro)
        b.set_meta("vivo", int(time.time()) - motor.VIVO + 3)  # painel fechado à força há pouco
        self.m.ligar()
        self.esperar(lambda: self.m.situacao == "ligado")
        b.c.close()

    def test_retomar(self):
        self.chaves()
        self.m.retomar()
        self.assertEqual(self.m.situacao, "desligado")
        self.m._gravar("ligar_sozinho", True)
        self.m.retomar()
        self.esperar(lambda: self.m.situacao == "ligado")

    def test_troca_que_falha_nao_perde_nada(self):
        self.chaves()
        b = Banco(self.m.db)
        regras.processar(b, {"id": 1, "user_id": 1, "do_bot": False, "ts": 1, "texto": "oi", "links": [], "midia": False})
        quantas = lambda: b.q("SELECT COUNT(*) FROM mensagens")[0][0]
        with open(self.dir / "sessao_bot.session", "w"):  # em uso por outro programa
            with self.assertRaises(motor.Falha):
                self.m.salvar_chaves({"BOT_TOKEN": OUTRO})
        self.assertEqual((quantas(), self.m.env()["BOT_TOKEN"]), (1, TOKEN))
        with mock.patch.object(self.m, "_separar_bot", side_effect=RuntimeError), self.assertRaises(RuntimeError):
            self.m.salvar_chaves({"BOT_TOKEN": OUTRO})
        self.assertEqual((quantas(), self.m.env()["BOT_TOKEN"]), (1, TOKEN))
        self.assertTrue((self.dir / "sessao_bot.session").exists())
        b.set_meta("vivo", int(time.time()))  # outra janela ligada
        self.m.ligar()
        with self.assertRaises(motor.Falha):
            self.m.salvar_chaves({"BOT_TOKEN": OUTRO})
        self.assertEqual((quantas(), self.m.situacao), (1, "ligando"))
        b.c.close()

    def test_erros_no_ciclo(self):
        from telethon import errors
        self.chaves()
        b = Banco(self.m.db)
        b.x("INSERT INTO links VALUES('t.me/promoção',1,1,1)")
        self.m.ligar()
        self.esperar(lambda: b.q("SELECT * FROM titulos"))  # link impossível não derruba nem fica pendente
        self.assertEqual(self.m.situacao, "ligado")
        self.m.desligar()
        (self.dir / "sessao_bot.session").write_text("x")
        ruim = mock.AsyncMock(side_effect=errors.AuthKeyUnregisteredError(None))
        with mock.patch("monitor.Monitor.avancar", ruim):
            self.m.ligar()
            self.esperar(lambda: self.m.situacao == "erro")
        self.assertIn("encerrou", self.m.erro)
        self.assertFalse((self.dir / "sessao_bot.session").exists())
        vezes = []

        async def ciclo(_):
            vezes.append(1)
            if len(vezes) == 1:
                raise asyncio.CancelledError  # a biblioteca cancela pedidos quando a conexão cai
            await asyncio.sleep(60)
        with mock.patch("monitor.Monitor.ciclo", ciclo):
            self.m.ligar()
            self.esperar(lambda: len(vezes) == 2)
            self.assertEqual(self.m.situacao, "ligado")
            self.m.desligar()
        self.assertEqual((self.m.situacao, self.m.erro), ("desligado", ""))
        b.c.close()

    def test_gravacao_em_lote(self):
        b, outro = Banco(self.m.db), Banco(self.m.db)
        with self.assertRaises(RuntimeError), b.junto():
            b.set_meta("a", 1)
            raise RuntimeError
        self.assertIsNone(outro.meta("a"))
        with b.junto():
            b.set_meta("a", 1)
            self.assertIsNone(outro.meta("a"))  # só aparece quando o bloco termina
        b.set_meta("c", 2)
        self.assertEqual((outro.meta("a"), outro.meta("c")), (1, 2))
        b.c.close(); outro.c.close()

    def test_telegram_pede_para_esperar(self):
        import monitor
        from telethon import errors
        b, cli = Banco(self.m.db), Telegram()
        b.set_meta("primeiro_id", 151)
        vezes, normal = [], cli.get_messages

        async def buscar(c, ids):
            vezes.append(1)
            if len(vezes) == 1:
                raise errors.FloodWaitError(None, 0)
            return await normal(c, ids)
        cli.get_messages = buscar
        m = monitor.Monitor(b, cli)
        m.avisar = lambda *a, **k: None
        asyncio.run(m.historico())
        self.assertEqual((b.q("SELECT COUNT(*) FROM mensagens")[0][0], b.meta("historico_ate")), (150, 1))
        b.c.close()

    def test_banco_ocupado_nao_prende_o_estado(self):
        import sqlite3
        self.chaves()
        self.m._gravar("ligar_sozinho", True)
        with mock.patch.object(self.m, "_gravar", side_effect=sqlite3.OperationalError):
            self.m.retomar()
        self.assertEqual(self.m.situacao, "erro")
        self.m.ligar()
        self.esperar(lambda: self.m.situacao == "ligado")

    def test_demora_cancela_de_verdade(self):
        fim = []

        async def lenta():
            try:
                await asyncio.sleep(60)
            finally:
                fim.append(1)
        with self.assertRaises(motor.Falha):
            self.m._pedir(lenta(), 0.2)
        self.assertEqual(fim, [1])

    def test_ia_recusada(self):
        import anthropic
        erro = anthropic.AuthenticationError.__new__(anthropic.AuthenticationError)
        with mock.patch("anthropic.resources.models.AsyncModels.retrieve", side_effect=erro):
            self.assertFalse(asyncio.run(self.m._ver_ia("k"))[1])

    def test_grupos_e_limpeza(self):
        b = Banco(self.m.db)
        b.x("INSERT INTO entradas VALUES(1,77,'VIP',1,'')")
        b.x("INSERT INTO presenca VALUES(1,'fora',1)")
        painel.grupo(b, " vip ", True)
        self.assertEqual((b.meta("ids_grupos"), b.q("SELECT * FROM presenca")), ([77], []))
        painel.grupo(b, "VIP", False)
        self.assertEqual((b.meta("ids_grupos"), b.meta("meus_grupos")), ([], []))
        regras.processar(b, {"id": 1, "user_id": 1, "do_bot": False, "ts": 1, "texto": "oi", "links": [], "midia": False})
        with contextlib.suppress(Exception):  # o painel não apaga mais conversa nenhuma
            painel.acao(b, self.m, "/api/limpar", b'{"dias":90,"confirmado":true}', "")
        self.assertEqual(b.q("SELECT COUNT(*) FROM mensagens")[0][0], 1)
        b.c.close()

    def test_volta_sozinho_quando_a_internet_cai(self):
        self.chaves()
        self.m.nova_tentativa = 0.3
        self.erro = ConnectionError()
        self.m.ligar()
        self.esperar(lambda: len(self.clientes) >= 2)
        self.erro = None
        self.esperar(lambda: self.m.situacao == "ligado")
        self.assertEqual(self.m.erro, "")
        self.m.desligar()
        n = len(self.clientes)
        time.sleep(0.8)
        self.assertEqual((self.m.situacao, len(self.clientes)), ("desligado", n))


if __name__ == "__main__":
    unittest.main()
