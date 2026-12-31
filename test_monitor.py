import asyncio
import json
import threading
import time
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, HTTPServer

import anthropic
import pytest
from telethon import errors, types

import ia
import monitor
import pix
import regras
import relatorio
from banco import Banco

AGORA = int(time.time())


def tlv(i, v):
    return f"{i}{len(v):02d}{v}"


def brcode(nome="MINHA LOJA", chave=None, url=None, valor="29.90", txid="***"):
    conta = tlv("00", "br.gov.bcb.pix") + (tlv("25", url) if url else tlv("01", chave or "loja@x.com"))
    s = (tlv("00", "01") + tlv("26", conta) + tlv("52", "0000") + tlv("53", "986") + tlv("54", valor)
         + tlv("58", "BR") + tlv("59", nome) + tlv("60", "SAO PAULO") + tlv("62", tlv("05", txid)) + "6304")
    return s + pix.crc16(s)


def msg(i, uid, texto, bot=False, ts=None, links=(), midia=False):
    return {"id": i, "user_id": uid, "do_bot": bot, "ts": ts or AGORA - 7200, "texto": texto,
            "links": list(links), "midia": midia}


@pytest.fixture
def b():
    b = Banco(":memory:")
    b.set_meta("meus_grupos", ["VIP da Loja"])
    return b


def tipos(b):
    return [(c["tipo"], c["user_id"]) for c in relatorio.casos(b)]


def test_crc_vetor_padrao():
    assert pix.crc16("123456789") == "29B1"


def test_pix_no_meio_do_texto_e_adulterado():
    c = brcode(url="pix.gw.com/qr/abc", txid="TX123")
    [p] = pix.extrair(f"Copie:\n{c}\nVence em 10 min")
    assert (p["destino"], p["nome"], p["valor"], p["txid"]) == ("servidor pix.gw.com", "MINHA LOJA", "29.90", "TX123")
    assert pix.extrair(c.replace("29.90", "99.90")) == []
    assert pix.extrair(c[:-10]) == [] and pix.extrair("000201") == []


def test_recebedor_diferente_mesmo_se_mensagem_for_editada(b):
    for i in range(1, 6):
        regras.processar(b, msg(i, i, brcode(), bot=True))
    assert tipos(b) == []
    regras.processar(b, msg(3, 3, brcode(nome="OUTRA PESSOA", chave="z@z.com"), bot=True))
    assert tipos(b) == [("Pix para outro recebedor", 3)]
    b.set_meta("recebedores", ["outra pessoa", "MINHA LOJA"])
    assert tipos(b) == []


@pytest.mark.parametrize("t,ok", [
    ("Pagamento aprovado! Bem-vindo", True), ("✅ Seu pagamento foi confirmado", True),
    ("Acesso liberado", True), ("Pagamento ainda não identificado", False),
    ("Assim que o pagamento for confirmado, você recebe o link", False),
    ("Aguardando pagamento ser confirmado", False), ("Não recebemos. Pagamento aprovado!", True)])
def test_confirmacao_do_bot(t, ok):
    assert regras.confirmou(t) is ok


def test_links():
    n = lambda t: [regras.normalizar_link(x) for x in regras.LINK.findall(t)]
    assert n("https://t.me/+AbC-1 http://telegram.me/joinchat/XyZ t.me/Canal_X") == ["t.me/+AbC-1", "t.me/+XyZ", "t.me/canal_x"]
    assert n("t.me/+5511999998888 t.me/share/url?x") == [None, None]
    assert regras.titulo_do_html('<div class="tgme_page_title" dir="auto">\n<span dir="auto">VIP &amp; Cia</span></div>') == "VIP & Cia"
    assert regras.titulo_do_html("<html>") is None


def test_link_de_outro_grupo(b):
    regras.processar(b, msg(1, 7, "entre", True, links=["https://t.me/+meu"]))
    regras.processar(b, msg(2, 8, "entre t.me/+outro", True))
    b.x("INSERT INTO titulos VALUES('t.me/+meu','vip da loja',1),('t.me/+outro','VIP Premium',1)")
    assert tipos(b) == [("Bot mandou link de outro grupo", 8)]


def test_venda_ausente(b, tmp_path):
    for uid in (10, 11, 12):
        regras.processar(b, msg(uid, uid, "Pagamento aprovado", True))
    b.x("INSERT INTO usuarios VALUES(11,'maria')")
    d = lambda ts: datetime.fromtimestamp(ts).strftime("%d/%m/%Y %H:%M")
    f = tmp_path / "v.csv"
    f.write_text(f"Data;ID Telegram;Usuario;Valor\n{d(AGORA - 7300)};10;;29,90\n{d(AGORA - 7100)};;@Maria;29,90\n"
                 f"{d(AGORA - 90000)};99;;1\n{d(AGORA)};98;;1\n", "latin-1")
    assert "4 vendas" in relatorio.importar_vendas(b, str(f))
    relatorio.importar_vendas(b, str(f))
    assert len(b.q("SELECT * FROM vendas")) == 4
    assert tipos(b) == [("Sinal de pagamento sem venda na plataforma", 12)]


def test_csv_sem_colunas(b, tmp_path):
    f = tmp_path / "v.csv"
    f.write_text("a,b\n1,2\n")
    with pytest.raises(SystemExit):
        relatorio.importar_vendas(b, str(f))


def test_relatorio_escapa_html(b):
    regras.processar(b, msg(1, 1, brcode(), True))
    b.x("INSERT INTO leituras_ia VALUES(1,1,?,'outro_grupo','<script>x</script>','')", AGORA)
    h = relatorio.gerar(b)
    assert "<script>" not in h and "&lt;script&gt;" in h


def tg(i, uid, texto, out=False, **k):
    return types.Message(id=i, peer_id=types.PeerUser(uid), date=datetime.now(timezone.utc), message=texto, out=out, **k)


class Falso:
    def __init__(self, msgs=(), dentro=()):
        self.m, self.dentro = {x.id: x for x in msgs}, dentro

    async def get_messages(self, _, ids):
        return [self.m.get(i) for i in ids]

    async def get_entity(self, p):
        return types.Channel(id=p.channel_id, title={1: "VIP da Loja", 2: "Grupo X"}[p.channel_id],
                             photo=types.ChatPhotoEmpty(), date=None)

    async def __call__(self, req):
        if req.participant not in self.dentro:
            raise errors.UserNotParticipantError(None)
        return types.channels.ChannelParticipant(types.ChannelParticipant(req.participant, None), [], [])


def test_captura_enviadas_e_historico(b):
    botoes = types.ReplyInlineMarkup([types.KeyboardButtonRow([
        types.KeyboardButton("Entrar", types.InlineButtonTypeUrl("https://t.me/+zzz")),
        types.KeyboardButton("Copiar", types.InlineButtonTypeCopy(brcode(valor="5.00")))])])
    cli = Falso([tg(1, 5, "antiga"), tg(300, 5, "/start"), tg(301, 5, brcode(), out=True),
                 tg(450, 5, "Acesso liberado", out=True, reply_markup=botoes)])
    m = monitor.Monitor(b, cli)
    asyncio.run(m.avancar(300))
    assert b.meta("ultimo_id") == 301 and len(b.q("SELECT * FROM pix")) == 1
    asyncio.run(m.avancar(450))
    assert b.meta("ultimo_id") == 450 and b.q("SELECT link FROM links")[0][0] == "t.me/+zzz"
    assert b.q("SELECT valor FROM pix WHERE msg_id=450")[0][0] == "5.00"
    asyncio.run(m.historico())
    assert b.q("SELECT texto FROM mensagens WHERE id=1")[0][0] == "antiga"


def test_entradas_e_presenca(b):
    m = monitor.Monitor(b, Falso(dentro=(21,)))
    novo = lambda uid, ch: types.UpdateChannelParticipant(
        ch, datetime.now(timezone.utc), 0, uid, 0, new_participant=types.ChannelParticipant(uid, None))
    asyncio.run(m.entrada(novo(20, 1)))
    asyncio.run(m.entrada(novo(23, 2)))
    for uid in (20, 21, 22):
        regras.processar(b, msg(uid, uid, "Pagamento aprovado", True))
    asyncio.run(m.ver_presenca())
    assert set(tipos(b)) == {("Entrou em grupo que não é seu", 23), ("Sinal de pagamento, mas fora do seu grupo", 22)}


def servidor(resposta, pedidos):
    class H(BaseHTTPRequestHandler):
        def do_POST(self):
            pedidos.append(json.loads(self.rfile.read(int(self.headers["content-length"]))))
            corpo = json.dumps(resposta).encode()
            self.send_response(200)
            self.send_header("content-type", "application/json")
            self.send_header("content-length", str(len(corpo)))
            self.end_headers()
            self.wfile.write(corpo)

        def log_message(self, *a):
            pass
    s = HTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=s.serve_forever, daemon=True).start()
    return s


@pytest.mark.parametrize("parada,n", [("end_turn", 1), ("refusal", 0)])
def test_ia(b, parada, n):
    rel = lambda i, t: {"numero_da_mensagem": i, "categoria": "outro_grupo", "trecho": t, "motivo": "m"}
    texto = json.dumps({"relatos": [rel(2, "caí em outro grupo"), rel(2, "inventado"), rel(1, "Oi")]})
    pedidos = []
    s = servidor({"id": "m", "type": "message", "role": "assistant", "model": ia.MODELO, "stop_reason": parada,
                  "stop_sequence": None, "usage": {"input_tokens": 1, "output_tokens": 1},
                  "content": [{"type": "text", "text": texto}] if n else []}, pedidos)
    regras.processar(b, msg(1, 5, "Oi", True))
    regras.processar(b, msg(2, 5, "paguei e caí em outro grupo, cpf 123.456.789-00 a@b.com"))

    async def roda():
        async with anthropic.AsyncAnthropic(api_key="x", base_url=f"http://127.0.0.1:{s.server_port}") as c:
            m = monitor.Monitor(b, None, c)
            assert await m.rodar_ia() == 1
            assert await m.rodar_ia() == 0
    asyncio.run(roda())
    s.shutdown()
    assert len(b.q("SELECT * FROM leituras_ia")) == n
    p = pedidos[0]
    assert p["model"] == "claude-haiku-5-5" and p["output_config"]["effort"] == "low" and p["output_config"]["format"]
    assert "123.456" not in json.dumps(p) and "a@b.com" not in json.dumps(p)


def test_limpar_preserva_quem_tem_sinal(b):
    velho = AGORA - 100 * 86400
    regras.processar(b, msg(1, 1, "oi", ts=velho))
    regras.processar(b, msg(2, 2, "já paguei", ts=velho))
    assert b.limpar(90) == 1 and b.q("SELECT user_id FROM mensagens")[0][0] == 2
