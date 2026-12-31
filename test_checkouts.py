"""Testes do verificador de checkouts, sem abrir a Stripe. Rodar: python -m unittest test_checkouts"""
import pathlib
import tempfile
import time
import unittest
from unittest import mock

import checkouts
import painel
import regras
import relatorio
from banco import Banco

H = 3600
ABERTA = "<p>Loja</p><p>R$58.45</p><p>Powered by <b>Stripe</b></p>"
FECHADA = "<h1>You’re all done here</h1><p>You’ve either completed your payment or this checkout session has timed out.</p>"
CASCA = "<script>x='You’re all done here'</script><h1>Something went wrong</h1>"


class Teste(unittest.TestCase):
    def setUp(self):
        self.pasta = tempfile.TemporaryDirectory()
        self.db = str(pathlib.Path(self.pasta.name) / "t.db")
        self.b, self.v = Banco(self.db), checkouts.Verificador(self.db)
        self.paginas, self.abertos, self.n = {}, [], 0

        def abrir(url):
            self.abertos.append(url)
            return self.paginas.get(checkouts.LINK.search(url).group(1), ABERTA)
        self.v.abrir = abrir

    def tearDown(self):
        self.b.c.close()
        self.pasta.cleanup()

    def bot(self, uid, horas, texto="", cs=None, do_bot=True):
        self.n += 1
        links = [f"https://checkout.stripe.com/g/pay/{cs}#fid%2Fa"] if cs else []
        regras.processar(self.b, {"id": self.n, "user_id": uid, "do_bot": do_bot, "ts": int(time.time() - horas * H),
                                  "texto": texto, "links": links, "midia": False})

    def sit(self):
        agora = int(time.time())
        return {c["id"]: checkouts.situacao(c, agora) for c in self.b.q("SELECT * FROM checkouts")}

    def test_le_a_pagina(self):
        self.assertEqual([checkouts.interpretar(p) for p in (ABERTA, FECHADA, CASCA, "")],
                         [("aberto", "R$58.45"), ("fechado", ""), ("outro", ""), ("outro", "")])

    def test_pago_so_antes_do_prazo(self):
        for uid, horas, cs in ((1, 14, "cs_live_pago"), (2, 5, "cs_live_aberto"), (3, 30, "cs_live_velho"), (4, .01, "cs_live_novo")):
            self.bot(uid, horas, cs=cs)
        self.bot(5, 1, cs="cs_live_docliente", do_bot=False)
        self.paginas["cs_live_pago"] = FECHADA
        while self.v.um():
            pass
        self.assertEqual(self.sit(), {"cs_live_pago": "pago", "cs_live_aberto": "aberto", "cs_live_velho": "sem_saber", "cs_live_novo": "na_fila"})
        self.assertEqual(self.abertos, ["https://checkout.stripe.com/g/pay/cs_live_pago#fid%2Fa", "https://checkout.stripe.com/g/pay/cs_live_aberto#fid%2Fa"])

    def test_link_repetido_conta_do_primeiro_envio(self):
        self.bot(1, 2, cs="cs_live_x")
        self.v.um()
        self.bot(1, 23.8, cs="cs_live_x")  # a leitura das antigas acha o envio original depois
        checkouts.anotar_novos(self.b)
        self.b.x("UPDATE checkouts SET fechado=?", int(time.time()))
        self.assertEqual(self.sit(), {"cs_live_x": "sem_saber"})

    def test_quando_confere_de_novo(self):
        t = 1_000_000
        c = lambda aberto=None, tentou=None: {"ts": t, "aberto": aberto and t + aberto, "fechado": None, "tentou": tentou and t + tentou}
        vez = lambda c, h: checkouts.na_vez(c, int(t + h * H))
        self.assertEqual([vez(c(), h) for h in (.1, .2, 23.4, 23.6)], [False, True, True, False])
        self.assertEqual([vez(c(aberto=700), h) for h in (.5, 1.1)], [False, True])
        self.assertEqual([vez(c(aberto=9 * H), h) for h in (12, 22.1)], [False, True])
        self.assertFalse(vez(c(tentou=int(1.9 * H)), 2))
        self.assertEqual([checkouts.situacao(c(aberto=a), t + 30 * H) for a in (9 * H, int(22.1 * H))], ["sem_saber", "nao_pago"])

    def test_falhas_pausa_e_navegador(self):
        for i in range(4):
            self.bot(i, 3, cs=f"cs_live_{i}")
            self.paginas[f"cs_live_{i}"] = CASCA
        self.assertEqual([self.v.um() for _ in range(3)], [True, True, False])
        self.assertIn("não mostrou", self.v.erro)
        self.v.ligar(False)
        self.assertFalse(self.v.um())
        self.assertEqual((len(self.abertos), self.v.estado(self.b)["pausado"], self.v.erro), (3, True, ""))
        with mock.patch.object(checkouts, "navegador", return_value=None), self.assertRaises(FileNotFoundError):
            checkouts.abrir("https://checkout.stripe.com/x")

    def test_painel_e_casos(self):
        self.bot(1, 10, cs="cs_live_a"); self.bot(1, 9, "Pagamento aprovado"); self.bot(1, 5, cs="cs_live_b")
        self.bot(2, 6, cs="cs_live_c"); self.bot(2, 4, cs="cs_live_d")
        for cs in ("cs_live_a", "cs_live_c"):
            self.paginas[cs] = FECHADA
        while self.v.um():
            pass
        d = painel.dados(self.b)
        self.assertEqual({(p["user_id"], p["pago"]): p["stripe"]["situacao"] for p in d["pagamentos"]},
                         {(1, True): "pago", (1, False): "aberto", (2, False): "pago"})
        self.assertEqual(d["total_stripe"], 2)
        tipo = "Checkout pago sem confirmação do bot"
        achados = lambda: [c["user_id"] for c in relatorio.casos(self.b) if c["tipo"] == tipo]
        self.assertEqual(achados(), [])  # o monitor ainda não leu as conversas depois do pagamento
        self.b.set_meta("vivo", int(time.time()) + 1000)
        self.assertEqual(achados(), [2])
        painel.acao(self.b, mock.Mock(checkouts=self.v), "/api/checkouts", b'{"ligar":false}', "")
        self.assertTrue(self.v.estado(self.b)["pausado"])


if __name__ == "__main__":
    unittest.main()
