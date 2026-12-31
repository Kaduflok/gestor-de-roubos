"""Testes do painel. Rodar: python -m unittest test_painel"""
import json
import pathlib
import re
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request

import painel
import regras
import relatorio
from banco import Banco
from pix import crc16

AGORA = int(time.time()) - 7200


def brcode(nome):
    tlv = lambda i, v: f"{i}{len(v):02d}{v}"
    s = (tlv("00", "01") + tlv("26", tlv("00", "br.gov.bcb.pix") + tlv("01", nome + "@x.com")) + tlv("54", "29.90")
         + tlv("59", nome) + tlv("62", tlv("05", "***")) + "6304")
    return s + crc16(s)


class Painel(unittest.TestCase):
    def setUp(self):
        self.pasta = tempfile.TemporaryDirectory()
        self.db = str(pathlib.Path(self.pasta.name) / "t.db")
        b = Banco(self.db)
        for i, (uid, bot, texto) in enumerate([
                (1, 0, "quero"), (1, 1, brcode("LOJA")), (2, 1, brcode("LOJA")), (3, 1, brcode("OUTRO")),
                (3, 0, "<img src=x onerror=alert(1)>"), (4, 1, "Pagamento aprovado")], 1):
            regras.processar(b, {"id": i, "user_id": uid, "do_bot": bool(bot), "ts": AGORA + i, "texto": texto,
                                 "links": [], "midia": False})
        b.c.close()
        self.s = painel.criar_servidor(self.db, 0)
        threading.Thread(target=self.s.serve_forever, daemon=True).start()
        self.base = f"http://127.0.0.1:{self.s.server_port}"
        self.pagina = self.pedir("/")[1]
        self.senha = re.search(r'name="senha" content="([^"]+)"', self.pagina).group(1)

    def tearDown(self):
        self.s.shutdown()
        self.s.server_close()
        self.pasta.cleanup()

    def pedir(self, rota, corpo=None, **cab):
        try:
            with urllib.request.urlopen(urllib.request.Request(self.base + rota, corpo, cab), timeout=10) as r:
                t = r.read().decode()
                return r.status, json.loads(t) if rota.startswith("/api") else t
        except urllib.error.HTTPError as e:
            with e:
                return e.code, json.loads(e.read())

    def enviar(self, rota, corpo):
        corpo = corpo if isinstance(corpo, bytes) else json.dumps(corpo).encode()
        return self.pedir(rota, corpo, **{"X-Painel": self.senha})

    def dados(self):
        return self.pedir("/api/dados")[1]

    def test_casos_iguais_aos_do_relatorio(self):
        b = Banco(self.db)
        self.assertEqual([c["tipo"] for c in self.dados()["casos"]], [c["tipo"] for c in relatorio.casos(b)])
        b.c.close()
        [c] = self.dados()["casos"]
        self.assertEqual((c["recebedor"], c["user_id"], c["conferido"]), ("OUTRO", 3, False))

    def test_pagamentos(self):
        b = Banco(self.db)
        def m(i, uid, bot, texto, ts):
            regras.processar(b, {"id": i, "user_id": uid, "do_bot": bot, "ts": AGORA + ts, "texto": texto, "links": [], "midia": False})
        m(20, 2, True, "✅ 𝗣𝗮𝗴𝗮𝗺𝗲𝗻𝘁𝗼 𝗰𝗼𝗻𝗳𝗶𝗿𝗺𝗮𝗱𝗼!", 20)
        m(21, 2, True, "Acesso liberado", 21)  # mesmo pagamento
        m(22, 1, True, "Assim que o pagamento for confirmado eu aviso", 22)
        m(23, 1, False, "já paguei", 23)
        m(24, 2, True, brcode("LOJA"), 24)
        m(25, 2, True, "Recebemos o seu pagamento", 25)
        d = self.dados()
        self.assertEqual([(p["user_id"], p["msg_id"], p["valor"]) for p in d["pagamentos"] if p["pago"]],
                         [(2, 25, "29.90"), (2, 20, "29.90"), (4, 6, None)])
        self.assertEqual([(p["user_id"], p["texto"]) for p in d["pagamentos"] if not p["pago"]],
                         [(1, "O cliente disse que pagou"), (3, "O bot gerou o Pix")])
        self.assertEqual((d["total_pagos"], d["total_sem"], d["valor_pago"], d["conversas"]), (3, 2, 59.8, 4))
        m(26, 3, True, "Bem-vindo   ao CLUBE, Ana", 26)
        self.assertEqual(self.enviar("/api/frase", {"texto": "oi", "usar": True})[0], 400)
        self.enviar("/api/frase", {"texto": "bem-vindo ao clube", "usar": True})
        self.assertEqual([p["user_id"] for p in self.dados()["pagamentos"] if p["pago"]], [3])
        self.assertEqual(self.pedir("/api/estado")[1]["frases"], ["bem-vindo ao clube"])
        self.enviar("/api/frase", {"texto": "Bem-vindo ao clube", "usar": False})
        self.assertEqual(self.dados()["total_pagos"], 3)
        b.c.close()

    def test_checkout_da_stripe(self):
        b = Banco(self.db)
        link = "https://checkout.stripe.com/c/pay/cs_test_x"
        for i, uid, texto, links in ((30, 8, "Pague aqui", [link]), (31, 9, "Pague: " + link, []),
                                     (32, 9, "Thank you for your payment! Use this link to access the group:", [])):
            regras.processar(b, {"id": i, "user_id": uid, "do_bot": True, "ts": AGORA + i, "texto": texto, "links": links, "midia": False})
        p = {x["user_id"]: x for x in self.dados()["pagamentos"]}
        self.assertEqual((p[8]["pago"], p[8]["checkout"], p[8]["texto"]), (False, True, "O bot mandou o checkout da Stripe"))
        self.assertEqual((p[9]["pago"], p[9]["checkout"], p[9]["valor"]), (True, True, None))
        self.enviar("/api/vendas?nome=v.csv", "Data;ID Telegram\n01/01/2020;1\n01/01/2040;1\n".encode())
        self.assertIn(("Sinal de pagamento sem venda na plataforma", 9), [(c["tipo"], c["user_id"]) for c in self.dados()["casos"]])
        b.c.close()

    def test_textos_de_confirmacao(self):
        for t in ("Pagamento aprovado", "Seu pagamento foi confirmado!", "PIX RECEBIDO ✅", "Compra realizada com sucesso",
                  "Confirmamos o seu pagamento", "Acesso liberado", "Pagamento *aprovado*. Se tiver dúvida, chame",
                  "Obrigado pelo seu pagamento! Use este link para acessar o grupo:",
                  "Thank you for your payment! Use this link to access the group:",
                  "¡Gracias por tu pago! Usa este enlace para acceder al grupo:",
                  "Pagamento no Pix confirmado", "What do you want to access?", "¿A qué deseas acceder?", "O que você deseja acessar?", "Pagamento de R$ 19,90 aprovado",
                  "Seu pagamento no valor de R$ 1.019,90 foi aprovado!", "Your payment of $9.90 has been received",
                  "Seu pagamento foi processado com sucesso", "Pagamento concluído", "Não se preocupe, pagamento aprovado!",
                  "Você é VIP agora, pagamento confirmado", "Obrigado pelo seu pagamento, entre no grupo após ler as regras", "Your payment was received", "Tu pago ha sido aprobado"):
            self.assertTrue(regras.confirmou(t), t)
        for t in ("Pagamento não confirmado", "Quando o pix for recebido, libero", "Se o pagamento for confirmado", "Pagamento for aprovado, libero", "O pagamento é confirmado em minutos",
                  "Seu pagamento será aprovado em breve", "Aguardando pagamento", "O pagamento é realizado via Pix", "Pix gerado",
                  "Your payment was not approved", "Once your payment is confirmed you get the link", "Waiting for payment",
                  "Tu pago no ha sido confirmado", "Cuando tu pago sea confirmado, recibes el enlace", "Payment pending", "Do you want to access the group?", "What do you want to access? Choose a plan",
                  "Acesso liberado na hora após o pagamento", "Pix aprovado na hora, acesso imediato",
                  "Instant access granted after payment", "Acceso liberado después del pago",
                  "Pagamento aprovado? Ainda não recebemos", "Nenhum pagamento foi identificado",
                  "Seu pagamento nunca foi confirmado", "No payment received", "We haven't received your payment",
                  "Pago no recibido", "O pagamento precisa ser aprovado",
                  "Obrigado pelo interesse! Faça o pagamento", "Your payment will be confirmed soon"):
            self.assertFalse(regras.confirmou(t), t)

    def test_conferir_e_voltar(self):
        k = self.dados()["casos"][0]["chave"]
        self.enviar("/api/conferir", {"chave": k, "conferido": True})
        self.assertTrue(self.dados()["casos"][0]["conferido"])
        self.enviar("/api/conferir", {"chave": k, "conferido": False})
        self.assertFalse(self.dados()["casos"][0]["conferido"])

    def test_aceitar_recebedor_mantem_o_que_ja_valia(self):
        self.enviar("/api/recebedor", {"nome": "OUTRO", "esperado": True})
        d = self.dados()
        self.assertEqual((d["minha_lista"], d["casos"]), (["LOJA", "OUTRO"], []))
        self.enviar("/api/recebedor", {"nome": "outro", "esperado": False})
        self.assertEqual(len(self.dados()["casos"]), 1)
        self.assertEqual(self.enviar("/api/recebedor", {"nome": " ", "esperado": True})[0], 400)

    def test_conversa(self):
        ms = self.pedir("/api/conversa?uid=3&msg=4&ts=0")[1]
        self.assertEqual([(m["id"], m["do_caso"]) for m in ms], [(4, True), (5, False)])
        self.assertEqual(len(self.pedir(f"/api/conversa?uid=1&msg=&ts={AGORA + 1}")[1]), 2)
        self.assertEqual(self.pedir("/api/conversa?uid=x")[0], 400)

    def test_tela_nao_espera_a_gravacao(self):
        b = Banco(self.db)
        b.c.execute("BEGIN EXCLUSIVE")
        b.c.execute("INSERT INTO usuarios VALUES(900,'x')")
        t = time.time()
        self.assertEqual(self.pedir("/api/conversa?uid=3&msg=4&ts=0&tudo=1")[0], 200)
        self.assertEqual(self.pedir("/api/dados")[0], 200)
        self.assertLess(time.time() - t, 3)
        b.c.rollback(); b.c.close()

    def test_conversa_inteira(self):
        b = Banco(self.db)
        for i in range(200):
            b.x("INSERT INTO mensagens(id,versao,user_id,do_bot,ts,texto,links,midia) VALUES(?,'v',77,0,?,'oi','[]',0)", 9000 + i, AGORA + i)
        b.c.close()
        rota = f"/api/conversa?uid=77&msg=9100&ts={AGORA}"
        self.assertEqual([len(self.pedir(rota + x)[1]) for x in ("", "&tudo=1")], [45, 200])

    def test_importar_vendas(self):
        cod, r = self.enviar("/api/vendas?nome=..%2F..%2Fv.csv", "Data;ID Telegram;Valor\n30/12/2026;4;29,90\n".encode())
        self.assertEqual((cod, r["mensagem"]), (200, "1 vendas importadas."))
        self.assertEqual(self.dados()["total_vendas"], 1)
        self.assertEqual(self.enviar("/api/vendas?nome=v.csv", b"a,b\n1,2\n")[0], 400)
        self.assertEqual(self.dados()["total_vendas"], 1)

    def test_so_a_propria_pagina_acessa(self):
        self.assertEqual(self.pedir("/api/dados", Host="site-ruim.com")[0], 403)
        self.assertEqual(self.pedir("/", Host="site-ruim.com")[0], 404)
        self.assertEqual(self.pedir("/api/recebedor", b'{"nome":"OUTRO","esperado":true}')[0], 403)
        self.assertEqual(self.pedir("/../.env")[0], 404)
        self.assertEqual(self.dados()["minha_lista"], [])
        self.assertEqual(self.s.server_address[0], "127.0.0.1")

    def test_resposta_chega_mesmo_com_arquivo_grande(self):
        for _ in range(5):
            cod, r = self.pedir("/api/vendas?nome=v.csv", b"x" * 3_000_000, **{"X-Painel": "velha"})
            self.assertEqual((cod, r["erro"]), (403, "O programa foi reaberto. Atualize a página."))

    def test_acesso_feito(self):
        self.assertFalse(self.pedir("/api/estado")[1]["acesso_feito"])
        self.enviar("/api/acesso", {})
        self.assertTrue(self.pedir("/api/estado")[1]["acesso_feito"])

    def test_ligado(self):
        self.assertFalse(self.dados()["ligado"])
        b = Banco(self.db)
        b.set_meta("vivo", int(time.time()))
        b.c.close()
        self.assertTrue(self.dados()["ligado"])

    def test_porta_ocupada_nao_abre_dois(self):
        with self.assertRaises(OSError):
            painel.criar_servidor(self.db, self.s.server_port)


if __name__ == "__main__":
    unittest.main()
