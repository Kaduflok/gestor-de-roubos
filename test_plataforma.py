"""Testes da leitura da plataforma, com uma plataforma de mentira. Rodar: python -m unittest test_plataforma"""
import http.server
import json
import pathlib
import tempfile
import threading
import time
import unittest
from datetime import datetime
from unittest import mock

import plataforma
import painel
import regras
import relatorio
from banco import Banco

AGORA = int(time.time()) - 7200


def v(n, status=5, usuario=None, quando=0, **k):
    return {"dateCreated": datetime.fromtimestamp(AGORA + quando + n).isoformat() + ".1234567", "buyerName": f"C{n}",
            "buyerUsername": usuario, "groupName": "Bot A ", "groupPlanDescription": "Mensal", "sellerAmount": 10.5,
            "status": status, "currencyType": 0, **k}


class Teste(unittest.TestCase):
    def setUp(self):
        self.pasta = tempfile.TemporaryDirectory()
        self.db = str(pathlib.Path(self.pasta.name) / "monitor.db")
        self.l = plataforma.Leitor(self.db)
        self.l.iniciar = lambda: None  # nos testes a leitura é chamada na mão
        self.linhas, self.pedidos = [], []

        def buscar(acesso, caminho, **p):
            self.pedidos.append((acesso, p["days"]))
            i = (p["pageNumber"] - 1) * p["pageSize"]
            return {"purchases": {"transactions": self.linhas[i:i + p["pageSize"]]}}
        self.l.buscar = buscar
        self.l.pedir_acesso = lambda e, s: "acesso-secreto"
        self.b = Banco(self.db)

    def tearDown(self):
        self.b.c.close()
        self.pasta.cleanup()

    def test_acesso_cifrado_e_senha_nao_guardada(self):
        self.l.entrar("a@b.com", "minha-senha")
        self.assertTrue(self.l.ler())
        self.assertEqual(self.pedidos[0], ("acesso-secreto", 365))
        self.b.c.execute("PRAGMA wal_checkpoint")
        for arq in pathlib.Path(self.pasta.name).iterdir():
            for segredo in (b"acesso-secreto", b"minha-senha", b"a@b.com"):
                self.assertNotIn(segredo, arq.read_bytes(), arq.name)
        self.assertNotIn("secreto", repr(self.l.estado(self.b)))

    def test_paginas_mudanca_e_resumo(self):
        self.linhas = [v(n) for n in range(250)]
        self.l.entrar("a@b.com", "s")
        self.l.ler()
        self.linhas[0]["status"], self.linhas[1]["status"], self.linhas[2]["status"] = 3, 4, 77
        self.l.ler()
        self.assertEqual(self.pedidos[-1][1], 7)
        r = plataforma.resumo(self.b, 30, "")
        self.assertEqual((r["geradas"], r["pagas"], len(r["vendas"])), (250, 2, 200))
        self.assertEqual(r["totais"]["aprovada"], {"n": 1, "valor": {"BRL": 10.5}})
        self.assertEqual(r["totais"]["aguardando"], {"n": 247, "valor": {"USD": 2593.5}})
        self.assertEqual([len(plataforma.resumo(self.b, 30, s)["vendas"]) for s in ("pagas", "devolvidas")], [2, 1])

    def test_vencido_fora_do_ar_e_formato(self):
        self.l.entrar("a@b.com", "s")
        for erro, ligada, trecho in ((OSError("Bearer acesso-secreto"), True, "não respondeu"), (KeyError("x"), True, "formato"),
                                     (plataforma.Recusado("O acesso à plataforma venceu. Entre de novo."), False, "venceu")):
            self.l.buscar = mock.Mock(side_effect=erro)
            self.assertFalse(self.l.ler())
            self.assertEqual(self.l.ligada(), ligada)
            self.assertIn(trecho, self.l.erro)
            self.assertNotIn("secreto", self.l.erro)
        self.l.entrar("a@b.com", "s")
        self.assertTrue(self.l.ligada())
        self.l.buscar = lambda *a, **k: {"outra": 1}
        self.assertFalse(self.l.ler())

    def test_trocar_de_conta_e_sair(self):
        self.linhas = [v(1)]
        n = lambda: self.b.q("SELECT COUNT(*) FROM plataforma")[0][0]
        self.l.entrar("a@b.com", "s"); self.l.ler()
        self.l.entrar("A@B.com ", "s")
        self.assertEqual(n(), 1)
        self.l.entrar("c@d.com", "s")
        self.assertEqual(n(), 0)
        antiga = self.l.buscar

        def sair_no_meio(*a, **k):
            r = antiga(*a, **k)
            self.l.sair()
            return r
        self.l.buscar = sair_no_meio
        self.l.ler()
        self.assertEqual((n(), self.l.ligada(), self.l.arquivo.exists()), (0, False, False))

    def test_compara_com_as_conversas(self):
        obrigado = "Obrigado pelo seu pagamento! Use este link para acessar o grupo:"
        for uid, nome in ((1, "ana"), (2, "bia"), (3, "")):
            self.b.x("INSERT INTO usuarios VALUES(?,?)", uid, nome)
            regras.processar(self.b, {"id": uid, "user_id": uid, "do_bot": True, "ts": AGORA + 60, "texto": obrigado, "links": [], "midia": False})
        self.linhas = [v(1, 3, "@Ana"), v(2, 5, "bia"), v(3, 3, "leo", quando=-9 * 86400)]
        self.l.entrar("a@b.com", "s"); self.l.ler()
        p = {x["user_id"]: x["plataforma"] for x in relatorio.pagamentos(self.b)}
        self.assertEqual((p[1]["status"], p[2]["status"], p[3]), ("aprovada", "aguardando", None))
        nao_achei = lambda: [c["user_id"] for c in relatorio.casos(self.b) if "não achei" in c["tipo"]]
        self.assertEqual(nao_achei(), [2])  # quem não tem usuário não dá para comparar
        self.linhas.append(v(4, 3))         # venda paga sem usuário, no mesmo dia: pode ser a da bia
        self.l.ler()
        self.assertEqual(nao_achei(), [])

    def test_liga_pelo_horario_e_acha_venda_sem_chat(self):
        for uid in range(1, 8):
            regras.processar(self.b, {"id": uid * 10, "user_id": uid, "do_bot": True, "ts": AGORA + uid * 100, "texto": "", "links": [], "midia": False})
            self.b.x("INSERT INTO checkouts(id,user_id,msg_id,ts,fechado) VALUES(?,?,?,?,?)", f"cs_live_{uid}", uid, uid * 10, AGORA + uid * 100, AGORA + 900 if uid == 2 else None)
            self.b.x("UPDATE mensagens SET links=? WHERE id=?", f'["https://checkout.stripe.com/c/cs_live_{uid}"]', uid * 10)
        self.linhas = [v(0, 3 if uid == 1 else 5, quando=uid * 100, buyerName=str(uid)) for uid in range(1, 8)] + [v(0, 3, quando=350, buyerName="x")]
        self.l.entrar("a@b.com", "s"); self.l.ler()
        p = {x["user_id"]: x["plataforma"]["status"] for x in relatorio.pagamentos(self.b)}
        self.assertEqual((p[1], p[2], len(p)), ("aprovada", "aguardando", 7))
        self.assertEqual([(c["tipo"], c["user_id"]) for c in relatorio.casos(self.b)], [("Pago na Stripe, mas não na plataforma", 2)])
        achou = lambda: sum("nenhum chat lido" in a for a in relatorio.avisos(self.b))
        self.assertEqual(achou(), 0)  # só depois de ler tudo
        self.b.set_meta("historico_ate", 1)
        self.assertEqual(achou(), 1)

    def test_csv_antigo_nao_desliga_a_comparacao(self):
        self.b.x("INSERT INTO vendas VALUES('99','','','',?,'v.csv')", AGORA - 60 * 86400)
        self.b.x("INSERT INTO usuarios VALUES(2,'bia')")
        regras.processar(self.b, {"id": 2, "user_id": 2, "do_bot": True, "ts": AGORA + 60, "texto": "Pagamento aprovado", "links": [], "midia": False})
        self.linhas = [v(3, 3, "leo", quando=-9 * 86400)]
        self.l.entrar("a@b.com", "s"); self.l.ler()
        self.assertEqual([c["tipo"] for c in relatorio.casos(self.b)], ["Pagamento confirmado que não achei na plataforma"])
        # pagou um checkout e deixou outro aberto mais perto da confirmação
        self.linhas += [v(4, 3, "bia", quando=-3600), v(59, 5, "bia")]
        self.l.ler()
        self.assertEqual(relatorio.casos(self.b), [])
        self.assertEqual(relatorio.pagamentos(self.b)[0]["plataforma"]["status"], "aprovada")

    def test_nome_mudado_nao_conta_em_dobro(self):
        self.linhas = [v(n, 3) for n in range(80)]
        self.l.entrar("a@b.com", "s"); self.l.ler()
        for x in self.linhas:
            x["groupPlanDescription"] = "Mensal VIP"
        self.l.ler()
        self.assertEqual(plataforma.resumo(self.b, 30, "")["geradas"], 80)
        self.linhas = []
        self.l.ler()  # resposta vazia não apaga o que já se sabe
        self.assertEqual(plataforma.resumo(self.b, 30, "")["geradas"], 80)

    def test_falha_ao_entrar_nao_mistura_contas(self):
        self.linhas = [v(1)]
        self.l.entrar("a@b.com", "s"); self.l.ler()
        with mock.patch.object(plataforma, "_cifra", side_effect=OSError), self.assertRaises(OSError):
            self.l.entrar("c@d.com", "s")
        self.assertTrue(self.l.ligada())
        self.assertEqual(self.b.q("SELECT COUNT(*) FROM plataforma")[0][0], 1)
        with mock.patch.object(plataforma.os, "replace", side_effect=OSError), self.assertRaises(OSError):
            self.l.entrar("c@d.com", "s")
        self.assertFalse(self.l.ligada())
        self.assertEqual(self.b.q("SELECT COUNT(*) FROM plataforma")[0][0], 0)

    def test_nao_segue_desvio_nem_mostra_erro_cru(self):
        visto = []

        class H(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                visto.append(self.path)
                self.send_response(302 if "desvio" in self.path else 401)
                self.send_header("Location", "/roubo"); self.send_header("Content-Length", "0"); self.end_headers()

            def do_POST(self):
                self.rfile.read(int(self.headers["Content-Length"])); self.do_GET()

            def log_message(self, *a):
                pass
        s = http.server.HTTPServer(("127.0.0.1", 0), H)
        threading.Thread(target=s.serve_forever, daemon=True).start()
        try:
            with mock.patch.object(plataforma, "BASE", f"http://127.0.0.1:{s.server_port}"):
                with self.assertRaises(OSError):
                    plataforma.buscar("segredo", "/desvio")
                self.assertNotIn("/roubo", visto)
                with self.assertRaisesRegex(plataforma.Recusado, "venceu"):
                    plataforma.buscar("segredo", "/x")
                with self.assertRaisesRegex(plataforma.Recusado, "recusou"):
                    plataforma.pedir_acesso("a", "b")
        finally:
            s.shutdown(); s.server_close()

    def test_endereco(self):
        arq = pathlib.Path(self.pasta.name) / ".env"
        self.assertEqual(plataforma.endereco(arq), "")
        for linha, certo in (("PLATAFORMA_URL=https://x.com/", "https://x.com"), ("PLATAFORMA_URL = https://x.com/api", "https://x.com/api"),
                             ("PLATAFORMA_URL=http://x.com", ""), ("OUTRA=https://x.com", "")):
            arq.write_text("A=1\n" + linha + "\nB=2\n", "utf-8")
            self.assertEqual(plataforma.endereco(arq), certo, linha)
        with mock.patch.object(plataforma, "BASE", ""), self.assertRaisesRegex(plataforma.Recusado, "PLATAFORMA_URL"):
            plataforma.pedir_acesso("a", "b")

    def test_rotas(self):
        m = mock.Mock(plataforma=self.l)
        with self.assertRaises(ValueError):
            painel.acao(self.b, m, "/api/plataforma/entrar", b'{"email":"","senha":""}', "")
        painel.acao(self.b, m, "/api/plataforma/entrar", json.dumps({"email": "a@b.com", "senha": "s"}).encode(), "")
        self.assertTrue(self.l.ligada())
        painel.acao(self.b, m, "/api/plataforma/sair", b"{}", "")
        self.assertFalse(self.l.ligada())
        with self.assertRaises(ValueError):
            plataforma.resumo(self.b, 0, "")


if __name__ == "__main__":
    unittest.main()
