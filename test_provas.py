"""Testes das provas e das mensagens apagadas. Rodar: python -m unittest test_provas"""
import asyncio
import pathlib
import tempfile
import time
import types as tipos
import unittest
from unittest import mock

import monitor
import painel
import provas
import regras
import relatorio
from banco import Banco

AGORA = int(time.time()) - 86400


class Teste(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.pasta = pathlib.Path(self.tmp.name) / "Provas"
        self.b = Banco(str(pathlib.Path(self.tmp.name) / "t.db"))
        self.b.x("INSERT INTO usuarios VALUES(1,'ana')")
        self.m(1, 1, False, "quero <b>"); self.m(2, 1, True, "Pagamento aprovado"); self.m(3, 2, False, "oi"); self.m(4, 2, True, "menu")
        self.telegram, self.pedidos, self.relogio = {1, 2, 3, 4}, [], int(time.time())

        async def buscar(_, ids):
            self.pedidos.append(list(ids))
            return [tipos.SimpleNamespace(id=i) if i in self.telegram else None for i in ids]
        self.mon = monitor.Monitor(self.b, tipos.SimpleNamespace(get_messages=buscar))

    def tearDown(self):
        self.b.c.close()
        self.tmp.cleanup()

    def m(self, i, uid, bot, texto):
        regras.processar(self.b, {"id": i, "user_id": uid, "do_bot": bot, "ts": AGORA + i, "texto": texto, "links": [], "midia": False})

    def ver(self, passou=0):
        self.relogio += passou
        with mock.patch.object(monitor.time, "time", lambda: self.relogio):
            asyncio.run(self.mon.ver_sumidas())

    def sumidas(self):
        return [r[0] for r in self.b.q("SELECT id FROM vistas WHERE sumiu IS NOT NULL ORDER BY id")]

    def test_so_vale_depois_de_duas_respostas(self):
        self.ver()
        self.telegram -= {2, 4}
        self.ver(100)
        self.assertEqual(self.sumidas(), [])       # ainda não está na hora de perguntar
        self.ver(400); self.assertEqual(self.sumidas(), [])
        self.ver(30); self.assertEqual(self.sumidas(), [])
        self.ver(70); self.assertEqual(self.sumidas(), [2])
        self.ver(2000); self.telegram.add(4); self.ver(70)
        self.assertEqual(self.sumidas(), [2])      # a resposta vazia da 4 era passageira
        self.assertEqual(self.b.q("SELECT suspeita FROM vistas WHERE id=4")[0][0], None)

    def test_tempo_real(self):
        from datetime import datetime, timezone
        from telethon import types
        msgs = {}
        por = lambda i, t: msgs.__setitem__(i, types.Message(id=i, peer_id=types.PeerUser(9), out=True, date=datetime.now(timezone.utc), message=t))
        por(10, "a"); por(12, "c")
        self.mon.cli.get_messages = lambda _, ids: asyncio.sleep(0, [msgs.get(i) for i in ids])
        textos = lambda: [r[0] for r in self.b.q("SELECT texto FROM mensagens WHERE user_id=9 ORDER BY id, rowid")]
        asyncio.run(self.mon.avancar(10))
        self.assertEqual(textos(), ["a", "c"])
        por(11, "b"); por(12, "c2")              # uma chegou atrasada e o bot editou a outra
        asyncio.run(self.mon.revisar())
        self.assertEqual(textos(), ["a", "b", "c", "c2"])
        antes = self.b.c.total_changes
        asyncio.run(self.mon.revisar())
        self.assertEqual(self.b.c.total_changes, antes)  # nada mudou, nada é gravado
        del msgs[11]
        for passou, esperado in ((0, []), (10, []), (70, [11]), (200, [11])):
            with mock.patch.object(monitor.time, "time", lambda: self.relogio + passou):
                asyncio.run(self.mon.revisar())
            self.assertEqual(self.sumidas(), esperado)
        self.assertEqual(textos(), ["a", "b", "c", "c2"])

        async def presa():
            await asyncio.sleep(60)

        async def rodar():
            self.mon.ver_links = presa            # tarefa travada não segura a leitura
            por(13, "obrigado")
            t = asyncio.create_task(self.mon.ciclo())
            await asyncio.sleep(0.5)
            t.cancel()
            await asyncio.gather(t, return_exceptions=True)
        asyncio.run(rodar())
        self.assertEqual(textos()[-1], "obrigado")

    def test_poucos_pedidos_e_ritmo(self):
        from datetime import datetime, timezone
        from telethon import types
        pedidos, existe = [], set(range(1, 6)) | set(range(150, 420))

        async def buscar(_, ids):
            pedidos.append(len(ids))
            return [types.Message(id=i, peer_id=types.PeerUser(9), date=datetime.now(timezone.utc), message=f"m{i}") if i in existe else None for i in ids]
        self.mon.cli.get_messages = buscar
        self.b.set_meta("primeiro_id", 1); self.b.set_meta("ultimo_id", 3)
        ultimo = lambda: self.b.meta("ultimo_id")
        asyncio.run(self.mon.avancar())
        self.assertEqual((ultimo(), pedidos), (5, [20]))        # uma mensagem nova não custa um segundo pedido
        self.b.set_meta("ultimo_id", 60)
        asyncio.run(self.mon.avancar()); self.assertEqual(ultimo(), 60)
        asyncio.run(self.mon.olhar_longe()); self.assertEqual(ultimo(), 419)  # pula o buraco e segue até o fim
        self.assertLessEqual(max(pedidos), 100)
        self.assertEqual(self.b.q("SELECT COUNT(DISTINCT id) FROM mensagens WHERE id BETWEEN 150 AND 419")[0][0], 270)

        async def ritmo(demora):
            relogio, dormidas = [0], []
            async def tarefa(*_):
                relogio[0] += demora
                return True
            async def dormir(s):
                dormidas.append(s)
                if len(dormidas) == 4:
                    raise asyncio.CancelledError
            with mock.patch.object(self.mon, "tentar", tarefa), mock.patch.object(monitor.asyncio, "sleep", dormir), \
                    mock.patch.object(monitor.time, "monotonic", lambda: relogio[0]):
                try:
                    await self.mon.tempo_real()
                except asyncio.CancelledError:
                    return dormidas
        d = asyncio.run(ritmo(15))
        self.assertEqual((d, d[-1]), (sorted(d), 8))
        d = asyncio.run(ritmo(0.1))
        self.assertTrue(2 <= d[-1] < d[0] < 8)

    def test_copia_diaria(self):
        pasta = self.pasta.parent / "Copias"
        pasta.mkdir()
        for d in range(1, 21):
            (pasta / f"2020-01-{d:02}.db").write_text("x")
        self.assertTrue(provas.copiar_banco(self.b, pasta))
        self.assertFalse(provas.copiar_banco(self.b, pasta))
        arqs = sorted(pasta.iterdir())
        self.assertEqual(len(arqs), provas.COPIAS)
        c = Banco(str(arqs[-1]))
        self.assertEqual(c.q("SELECT COUNT(*) FROM mensagens")[0][0], 4)
        c.c.close()

    def test_aviso_do_telegram(self):
        self.mon.apagadas([2, 999])
        self.assertEqual(self.sumidas(), [2])

    def test_casos_e_tela(self):
        self.mon.apagadas([1])
        self.assertEqual(relatorio.casos(self.b), [])  # apagar uma mensagem comum não vira caso
        self.mon.apagadas([2, 3, 4])
        self.assertEqual([(c["tipo"], c["user_id"]) for c in relatorio.casos(self.b)], [("Confirmação de pagamento apagada do Telegram", 1)])
        d = painel.dados(self.b)
        self.assertEqual((d["total_sumidas"], d["pagamentos"][0]["sumidas"]), (1, 2))
        self.assertTrue(all(x["sumiu"] for x in painel.conversa(self.b, 1, 2, 0, True)))

    def test_menu_trocado_nao_conta_como_apagada(self):
        for i, bot, t in ((10, False, "/start"), (11, True, "Language / Idioma:"), (12, True, "Finish the payment through the link below"),
                          (13, True, "What do you want to access?"), (14, False, "oi")):
            self.m(i, 7, bot, t)
        self.mon.apagadas([10, 11, 12, 13])
        self.assertEqual(relatorio.casos(self.b), [])  # tirar o menu de acesso não é apagar a confirmação
        d = painel.dados(self.b)
        self.assertEqual((d["total_pagos"], d["total_sumidas"]), (2, 0))
        e = provas.Guarda(str(self.pasta.parent / "t.db")).estado(self.b)
        self.assertEqual((e["menus"], e["sumidas"]), (4, 0))
        self.assertEqual([x["rotina"] for x in painel.conversa(self.b, 7, 13, 0, True)], [True, True, True, True, False])
        self.mon.apagadas([14])                        # agora a conversa inteira de quem pagou sumiu
        self.assertEqual([c["tipo"] for c in relatorio.casos(self.b)], ["Conversa de quem pagou foi apagada"])

    def test_guarda_sem_passar_por_cima(self):
        self.assertEqual(provas.guardar(self.b, self.pasta), 1)
        [a] = self.pasta.glob("*/*.html")
        texto = a.read_text("utf-8")
        self.assertEqual(a.parent.name, "1 ana")
        self.assertIn("quero &lt;b&gt;", texto); self.assertIn("o bot confirmou", texto); self.assertNotIn("menu", texto)
        self.assertEqual(provas.guardar(self.b, self.pasta), 0)
        self.mon.apagadas([2])
        real = time.time
        with mock.patch.object(provas.time, "time", lambda: real() + 700):
            self.assertEqual(provas.guardar(self.b, self.pasta), 1)
            self.assertEqual(provas.guardar(self.b, self.pasta), 0)
        arqs = sorted(self.pasta.glob("*/*.html"))
        self.assertEqual((len(arqs), arqs[0].read_text("utf-8")), (2, texto))
        self.assertIn("SUMIU DO TELEGRAM", arqs[1].read_text("utf-8"))
        self.assertEqual(provas.conferir(self.pasta), [])
        a.write_text(texto.replace("aprovado", "negado"), "utf-8")
        self.assertEqual(provas.conferir(self.pasta), ["1 ana/" + a.name])

    def test_limpar_nao_apaga_quem_teve_checkout(self):
        self.b.x("UPDATE mensagens SET ts=1000")
        self.b.x("INSERT INTO checkouts(id,user_id,msg_id,ts) VALUES('cs_live_x',2,4,1000)")
        self.assertEqual(self.b.limpar(1), 0)


if __name__ == "__main__":
    unittest.main()
