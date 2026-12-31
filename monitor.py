"""Gestor de roubos: lê as conversas do SEU bot sem enviar nada e sem mexer no webhook.

  python monitor.py configurar            pede as chaves e os nomes dos seus grupos
  python monitor.py verificar             testa a conexão e confere que o webhook não mudou
  python monitor.py monitorar             fica acompanhando (deixe a janela aberta)
  python monitor.py historico             lê as mensagens antigas do bot
  python monitor.py vendas arquivo.csv    importa a exportação de vendas da plataforma
  python monitor.py relatorio             gera relatorio.html
  python monitor.py limpar 90             apaga conversas sem nenhum sinal com mais de 90 dias
"""
import asyncio
import functools
import getpass
import http.client
import json
import os
import pathlib
import sys
import time
import urllib.error
import urllib.request

from telethon import TelegramClient, errors, events, functions, types

import ia_local
import regras
import relatorio
from banco import Banco

AQUI = pathlib.Path(__file__).resolve().parent
LOTE = 100
TEMPO_IA = 60  # segundos por vez para a IA local: convites e presença esperam na mesma fila


def ler_env() -> dict:
    arq = AQUI / ".env"
    if not arq.exists():
        sys.exit("Falta configurar. Rode: python monitor.py configurar")
    pares = (l.split("=", 1) for l in arq.read_text("utf-8").splitlines() if "=" in l)
    return {k.strip(): v.strip() for k, v in pares}


def configurar(b):
    print("As chaves ficam só neste computador, no arquivo .env. Nunca mande para ninguém.")
    env = {
        "TG_API_ID": input("api_id (my.telegram.org): ").strip(),
        "TG_API_HASH": getpass.getpass("api_hash (não aparece ao colar): ").strip(),
        "BOT_TOKEN": getpass.getpass("Token do bot de vendas (não aparece): ").strip(),
        "ANTHROPIC_API_KEY": getpass.getpass("Chave da IA Anthropic (Enter = sem IA): ").strip(),
    }
    if not env["TG_API_ID"].isdigit() or ":" not in env["BOT_TOKEN"]:
        sys.exit("api_id deve ser número e o token do bot tem ':' no meio. Nada foi salvo.")
    grupos = input("Nome exato dos SEUS grupos/canais, separados por ; : ").split(";")
    receb = input("Nomes de quem deve receber seus Pix, separados por ; (Enter = não sei): ").split(";")
    arq = AQUI / ".env"
    fd = os.open(arq, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write("\n".join(f"{k}={v}" for k, v in env.items() if v) + "\n")
    b.set_meta("meus_grupos", [g.strip() for g in grupos if g.strip()])
    b.set_meta("recebedores", [r.strip() for r in receb if r.strip()])
    print("Salvo. Agora rode: python monitor.py verificar")


def traduzir(msg) -> dict | None:
    """Mensagem do Telegram -> formato do monitor. Só conversas privadas com o bot."""
    if not isinstance(msg, types.Message) or not isinstance(msg.peer_id, types.PeerUser):
        return None
    links = [e.url for e in msg.entities or [] if isinstance(e, types.MessageEntityTextUrl)]
    for linha in getattr(msg.reply_markup, "rows", None) or []:
        for bt in linha.buttons:
            # botão de link ou botão "copiar código"
            acao = getattr(bt, "type", bt)
            links += [v for v in (getattr(acao, "url", None), getattr(acao, "copy_text", None)) if v]
    return {"id": msg.id, "user_id": msg.peer_id.user_id, "do_bot": bool(msg.out),
            "ts": int(msg.date.timestamp()), "texto": msg.message or "", "links": links,
            "midia": isinstance(msg.media, (types.MessageMediaPhoto, types.MessageMediaDocument))}


def escolher_ia(chave):
    """A IA deste computador vem primeiro. Sem ela, a da Anthropic, se houver chave."""
    if achada := ia_local.achar():
        return ia_local.Local(*achada)
    if not chave:
        return None
    import anthropic  # demora a carregar em disco lento
    return anthropic.AsyncAnthropic(api_key=chave)


class Monitor:
    avisar = staticmethod(print)  # o painel troca por silêncio: escrever na janela pode travar o laço

    def __init__(self, b: Banco, cli, cliente_ia=None):
        self.b, self.cli, self.ia = b, cli, cliente_ia
        self.trava = asyncio.Lock()
        self.espera_ia = 20  # segundos esperando o modelo abrir; depois disso ele segue abrindo sozinho
        self.adiadas = {}  # leituras que falharam: (quantas vezes, quando tentar de novo)
        self.lendo_ia = False
        self.pausa = 2.5  # segundos entre as buscas
        self.copiado = time.time()  # última vez em que o Telegram respondeu com as mensagens novas

    def guardar(self, msg):
        m = traduzir(msg)
        if not m:
            return
        quem = getattr(msg, "chat", None)
        if quem is not None:
            self.b.x("INSERT OR REPLACE INTO usuarios VALUES(?,?)", m["user_id"],
                     (getattr(quem, "username", None) or "").lower())
        regras.processar(self.b, m)

    async def pegar(self, ids):
        """Mensagens com estes números que ainda existem."""
        return [msg for msg in await self.cli.get_messages(None, ids=list(ids)) if msg]

    async def avancar(self, ate=0, frente=20, atras=0):
        """Busca pelo número as mensagens novas, inclusive as que o próprio bot enviou.
        O Telegram limita os pedidos, então cada um leva só o necessário: `frente` números novos e `atras` já vistos."""
        async with self.trava:
            ultimo = self.b.meta("ultimo_id")
            if ultimo is None:
                if not ate:
                    return
                ultimo = ate - 1
                self.b.set_meta("primeiro_id", ate)
            while True:
                de, fim = max(self.b.meta("primeiro_id", 1), ultimo + 1 - atras) if atras else ultimo + 1, ultimo + frente
                achados = await self.pegar(range(de, fim + 1))
                novos = [msg for msg in achados if msg.id > ultimo]
                if atras:
                    self.conferir_recentes(de, ultimo, [msg for msg in achados if msg.id <= ultimo])
                novo = max((msg.id for msg in novos), default=min(ate, fim))
                if novo <= ultimo:
                    break
                ultimo = novo
                with self.b.junto():
                    for msg in novos:
                        self.guardar(msg)
                    self.b.set_meta("ultimo_id", ultimo)
                if ultimo < fim and ultimo >= ate:
                    break  # o resto deste pedido já veio vazio
                frente, atras = LOTE, 0  # tem mais: segue em lotes grandes

    async def ver_sumidas(self, quais=(0, 1)):
        """Pergunta de novo ao Telegram por mensagens já guardadas, para saber quais foram apagadas.
        Só vale depois de duas respostas vazias com um minuto entre elas."""
        grupos = ((" AND (m.user_id IN (SELECT user_id FROM sinais) OR m.user_id IN (SELECT user_id FROM checkouts))", 300), ("", 1800))
        for filtro, folga in (grupos[i] for i in quais):
            agora = int(time.time())
            ids = [r[0] for r in self.b.q(
                "SELECT DISTINCT m.id FROM mensagens m LEFT JOIN vistas v ON v.id=m.id WHERE v.sumiu IS NULL"
                " AND COALESCE(v.visto,0)<? AND COALESCE(v.suspeita,0)<?" + filtro +
                " ORDER BY COALESCE(v.visto,0), m.id DESC LIMIT ?", agora - folga, agora - 60, LOTE)]
            if not ids:
                continue
            self.anotar_vistas(ids, await self.pegar(ids))

    async def revisar(self):
        """Pede de novo as últimas mensagens junto com as novas."""
        await self.avancar(atras=LOTE - 20)

    def conferir_recentes(self, de, ate, achados):
        """Pega a mensagem que falhou na primeira vez, a que o bot editou e a que já sumiu."""
        if de > ate:
            return
        guardadas = {r[0] for r in self.b.q(
            "SELECT DISTINCT m.id FROM mensagens m LEFT JOIN vistas v ON v.id=m.id WHERE v.sumiu IS NULL AND m.id BETWEEN ? AND ?", de, ate)}
        suspeitas = {r[0] for r in self.b.q("SELECT id FROM vistas WHERE suspeita IS NOT NULL AND sumiu IS NULL AND id BETWEEN ? AND ?", de, ate)}
        # só grava o que mudou: isto roda a cada poucos segundos
        self.anotar_vistas((guardadas - {msg.id for msg in achados}) | suspeitas, achados)

    def anotar_vistas(self, ids, achados):
        """Guarda as versões novas do que veio e anota quais destes números não existem mais."""
        existem, agora = {msg.id: msg for msg in achados}, int(time.time())
        novas = []
        for msg in achados:
            m = traduzir(msg)
            if m and not any(r["texto"] == m["texto"] and sorted(json.loads(r["links"])) == sorted(m["links"])
                             for r in self.b.q("SELECT texto, links FROM mensagens WHERE id=?", msg.id)):
                novas.append(msg)
        if not ids and not novas:
            return
        with self.b.junto():
            for msg in novas:
                self.guardar(msg)
            for i in ids:
                if i in existem:
                    self.b.x("INSERT INTO vistas(id,visto) VALUES(?,?) ON CONFLICT(id) DO UPDATE SET visto=excluded.visto, suspeita=NULL", i, agora)
                else:
                    self.b.x("INSERT INTO vistas(id,suspeita) VALUES(?,?) ON CONFLICT(id) DO UPDATE SET"
                             " sumiu=CASE WHEN excluded.suspeita-suspeita>=60 THEN excluded.suspeita END,"
                             " suspeita=COALESCE(suspeita,excluded.suspeita)", i, agora)

    def apagadas(self, ids):
        """O próprio Telegram avisou que estas mensagens foram apagadas."""
        with self.b.junto():
            for i in ids:
                self.b.x("INSERT INTO vistas(id,sumiu) SELECT ?,? WHERE EXISTS(SELECT 1 FROM mensagens WHERE id=?)"
                         " ON CONFLICT(id) DO UPDATE SET sumiu=COALESCE(sumiu,excluded.sumiu)", i, int(time.time()), i)

    async def historico(self):
        topo = self.b.meta("historico_ate") or self.b.meta("primeiro_id")
        if not topo:
            sys.exit("Rode 'monitorar', mande /start no seu bot e depois rode 'historico'.")
        while topo > 1:
            baixo = max(1, topo - LOTE)
            try:
                achados = await self.pegar(range(baixo, topo))
            except errors.FloodWaitError as e:
                await asyncio.sleep(e.seconds + 1)  # o Telegram pediu para ir mais devagar
                continue
            topo = baixo
            with self.b.junto():
                for msg in achados:
                    self.guardar(msg)
                self.b.set_meta("historico_ate", topo)
            self.avisar(f"\rFaltam {topo - 1} mensagens antigas   ", end="", flush=True)
            await asyncio.sleep(0.3)
        self.avisar("\nHistórico lido.")

    async def entrada(self, u):
        """Alguém entrou em um grupo ou canal onde o bot é administrador."""
        dentro = (types.ChannelParticipantLeft, types.ChannelParticipantBanned)
        if not u.new_participant or isinstance(u.new_participant, dentro):
            return
        if u.prev_participant and not isinstance(u.prev_participant, dentro):
            return
        titulo = getattr(await self.cli.get_entity(types.PeerChannel(u.channel_id)), "title", "")
        link = (getattr(u.invite, "link", "") or "").replace("https://", "")
        self.b.x("INSERT OR IGNORE INTO entradas VALUES(?,?,?,?,?)", u.user_id, u.channel_id,
                 titulo, int(u.date.timestamp()), link)
        if titulo.casefold() in {g.casefold() for g in self.b.meta("meus_grupos", [])}:
            self.b.set_meta("ids_grupos", sorted({*self.b.meta("ids_grupos", []), u.channel_id}))

    async def ver_links(self):
        """Olha o nome do grupo de cada convite enquanto ele ainda está válido."""
        pend = self.b.q("SELECT DISTINCT link FROM links WHERE link NOT IN"
                        " (SELECT link FROM titulos) LIMIT 20")
        for (link,) in pend:
            try:
                titulo = await asyncio.to_thread(regras.buscar_titulo, link)
            except (urllib.error.URLError, OSError):
                return  # sem internet ou bloqueado: tenta de novo na próxima volta
            except (ValueError, http.client.HTTPException):
                titulo = None  # endereço impossível de abrir: não insiste
            self.b.x("INSERT OR REPLACE INTO titulos VALUES(?,?,?)", link, titulo, int(time.time()))
            await asyncio.sleep(1)

    async def ver_presenca(self):
        """Quem teve pagamento confirmado há mais de 1 hora está mesmo no seu grupo?"""
        grupos, inicio = self.b.meta("ids_grupos", []), self.b.meta("inicio", 0)
        if not grupos:
            return
        pend = self.b.q(
            "SELECT DISTINCT user_id FROM sinais WHERE ts>=? AND ts<?"
            " AND user_id NOT IN (SELECT user_id FROM presenca)", inicio, int(time.time()) - 3600)
        for (uid,) in pend[:20]:
            entrou = self.b.q(
                f"SELECT 1 FROM entradas WHERE user_id=? AND chat_id IN ({','.join('?' * len(grupos))})",
                uid, *grupos)
            situacao = "entrou" if entrou else "fora"
            for g in [] if entrou else grupos:
                try:
                    r = await self.cli(functions.channels.GetParticipantRequest(types.PeerChannel(g), uid))
                    if not isinstance(r.participant, (types.ChannelParticipantLeft, types.ChannelParticipantBanned)):
                        situacao = "entrou"
                        break
                except errors.UserNotParticipantError:
                    continue
                except (errors.RPCError, ValueError):
                    situacao = "não deu para conferir"
            self.b.x("INSERT OR REPLACE INTO presenca VALUES(?,?,?)", uid, situacao, int(time.time()))

    async def rodar_ia(self, limite=20) -> int:
        """Lê conversas com texto novo do cliente. Devolve quantas leu."""
        if not self.ia or not self.b.meta("ia_ligada", True):
            return 0
        self.lendo_ia = True
        try:
            return await (self.ler_na_local if isinstance(self.ia, ia_local.Local) else self.ler_na_anthropic)(limite)
        finally:
            self.lendo_ia = False

    def por_ler(self, limite):
        """Clientes com texto novo, e o número da última mensagem de cada um."""
        return self.b.q(
            "SELECT user_id, MAX(id) m FROM mensagens WHERE ia=0 AND do_bot=0 AND length(texto)>3"
            " AND texto NOT LIKE '/%' GROUP BY user_id ORDER BY m LIMIT ?", limite)

    def conversa(self, uid, ultimo) -> list[dict]:
        linhas = self.b.q("SELECT id, do_bot, texto FROM mensagens WHERE user_id=? AND id<=?"
                          " AND texto<>'' ORDER BY id DESC LIMIT 15", uid, ultimo)
        # versões editadas repetem o número; fica uma só por mensagem
        return list({l["id"]: dict(l) for l in reversed(linhas)}.values())

    def guardar_relatos(self, relatos):
        for r in relatos or []:
            self.b.x("INSERT OR IGNORE INTO leituras_ia SELECT id,user_id,ts,?,?,? FROM mensagens"
                     " WHERE id=? LIMIT 1", r.categoria, r.trecho, r.motivo, r.numero_da_mensagem)

    def guardar_leitura(self, uid, ultimo, relatos):
        with self.b.junto():
            self.guardar_relatos(relatos)
            self.b.x("UPDATE mensagens SET ia=? WHERE user_id=? AND id<=?",
                     2 if relatos is None else 1, uid, ultimo)

    def textos_do_bot(self) -> tuple[list, int]:
        """Textos do bot ainda não lidos, um de cada: (código, número da mensagem mais antiga, texto). E até onde olhou."""
        ate, topo = self.b.meta("textos_bot_ate", 0), self.b.q("SELECT COALESCE(MAX(rowid),0) FROM mensagens")[0][0]
        if ate == topo:
            return [], topo
        lidos = {r[0] for r in self.b.q("SELECT codigo FROM textos_bot")}
        novos = {}
        for m in self.b.q("SELECT texto, MIN(id) id FROM mensagens WHERE do_bot=1 AND rowid>? AND length(texto)>3"
                          " GROUP BY texto ORDER BY id", ate if ate < topo else 0):
            codigo = regras.codigo_do_texto(m["texto"])
            if codigo not in lidos:
                novos.setdefault(codigo, (codigo, m["id"], m["texto"]))
        if not novos:
            self.b.set_meta("textos_bot_ate", topo)
        return list(novos.values()), topo

    async def ler_na_local(self, limite) -> int:
        """Primeiro os textos do bot, que são poucos; depois cada mensagem dos clientes. O que falha fica na fila."""
        import ia
        agora = time.monotonic()
        livre = lambda chave: self.adiadas.get(chave, (0, 0))[1] <= agora
        textos, topo = self.textos_do_bot()
        fila = [t for t in textos if livre(t[0])]
        fila += [tuple(c) for c in self.b.q(
            "SELECT rowid, id, texto FROM mensagens WHERE ia=0 AND do_bot=0 AND length(texto)>3 AND texto NOT LIKE '/%'"
            " ORDER BY id DESC LIMIT ?", limite + len(self.adiadas)) if livre(c[0])]
        # sem nada para ler, nem liga o modelo
        if not fila or not await self.ia.preparar(self.espera_ia):
            return 0
        prazo, lidas, textos_lidos = time.monotonic() + TEMPO_IA, 0, 0
        for chave, numero, texto in fila[:limite]:
            do_bot = isinstance(chave, str)  # o texto do bot é guardado pelo código; o do cliente, pela linha no banco
            if time.monotonic() > prazo:
                break
            try:
                relatos = await (ia.ler_texto_do_bot if do_bot else ia.ler_do_cliente)(self.ia, numero, texto)
            except ia_local.Interrompida:
                break  # desligaram a IA agora: esta leitura continua na fila, sem espera
            except ia_local.Falha as e:
                self.avisar("A IA local não respondeu, tento de novo depois:", e)
                vezes = self.adiadas.get(chave, (0, 0))[0] + 1
                self.adiadas[chave] = vezes, time.monotonic() + min(60 * 2 ** vezes, 6 * 3600)
                break
            self.adiadas.pop(chave, None)
            lidas += 1
            if not do_bot:
                with self.b.junto():
                    self.guardar_relatos(relatos)
                    self.b.x("UPDATE mensagens SET ia=? WHERE rowid=?", 2 if relatos is None else 1, chave)
                continue
            textos_lidos += 1
            with self.b.junto():
                self.guardar_relatos(relatos)
                self.b.x("INSERT OR REPLACE INTO textos_bot VALUES(?,?,?,?)", chave, numero, int(time.time()), int(relatos is None))
        if textos and textos_lidos == len(textos):
            self.b.set_meta("textos_bot_ate", topo)
        return lidas

    async def ler_na_anthropic(self, limite) -> int:
        import anthropic
        import ia
        pend = self.por_ler(limite)
        for i, (uid, ultimo) in enumerate(pend):
            if not self.b.meta("ia_ligada", True):
                return i
            try:
                relatos = await ia.ler(self.ia, self.conversa(uid, ultimo))
            except anthropic.AuthenticationError:
                self.avisar("Chave da IA recusada. O monitor segue só com as regras fixas.")
                self.ia = None
                return i
            except anthropic.BadRequestError as e:
                if "credit" in str(e).lower():
                    self.avisar("Acabou o crédito da IA. O monitor segue só com as regras fixas.")
                    self.ia = None
                    return i
                relatos = None  # esta conversa não passa; o relatório avisa quantas ficaram sem leitura
            except (anthropic.APIStatusError, anthropic.APIConnectionError) as e:
                self.avisar("IA fora do ar agora, tento de novo depois:", type(e).__name__)
                return i
            self.guardar_leitura(uid, ultimo, relatos)
        return len(pend)

    async def ciclo(self):
        """A cópia das mensagens anda sozinha: convite ou IA demorando não pode segurar a leitura."""
        partes = [asyncio.create_task(self.tempo_real()), asyncio.create_task(self.tarefas())]
        try:
            await asyncio.gather(*partes)
        finally:
            for t in partes:
                t.cancel()
            await asyncio.gather(*partes, return_exceptions=True)

    async def tentar(self, tarefa, limite=None):
        try:
            await asyncio.wait_for(tarefa(), limite)
            return True
        except (errors.UnauthorizedError, errors.AuthKeyError):
            raise  # o Telegram não aceita mais esta ligação: insistir não adianta
        except Exception as e:
            self.avisar("Falha passageira em", getattr(tarefa, "__name__", ""), type(e).__name__)

    async def tempo_real(self):
        """Busca em ritmo constante. Se o Telegram segura a resposta (limite de pedidos), espaça um pouco mais."""
        volta = 0
        while True:
            inicio = time.monotonic()
            # uma volta revê as últimas mensagens, outra olha mais à frente (caso muitos números seguidos não existam)
            tarefa = {0: self.revisar, 1: self.olhar_longe}.get(volta % 5, self.avancar)
            if await self.tentar(tarefa, 120):
                self.copiado = time.time()
            self.pausa = min(8, self.pausa * 1.4) if time.monotonic() - inicio > 4 else max(2, self.pausa * 0.995)
            volta += 1
            await asyncio.sleep(self.pausa)

    async def olhar_longe(self):
        await self.avancar(frente=LOTE)

    async def tarefas(self):
        volta = 0
        while True:
            for tarefa in (self.ver_links, self.ver_presenca, functools.partial(self.ver_sumidas, (volta % 2,)), self.rodar_ia):
                await self.tentar(tarefa)
            volta += 1
            await asyncio.sleep(30)

    async def bater(self):
        """Avisa o painel de que o monitor está ligado."""
        while True:
            self.b.set_meta("vivo", int(time.time()))
            await asyncio.sleep(20)

    def ouvir(self):
        @self.cli.on(events.NewMessage)
        async def nova(ev):
            if ev.is_private:
                await self.tentar(functools.partial(self.avancar, ev.message.id))

        @self.cli.on(events.MessageEdited)
        async def editada(ev):
            if ev.is_private:
                self.guardar(ev.message)

        @self.cli.on(events.Raw(types.UpdateDeleteMessages))
        async def apagada(u):
            self.apagadas(u.messages)

        @self.cli.on(events.Raw(types.UpdateChannelParticipant))
        async def participante(u):
            await self.entrada(u)


def webhook(token: str) -> str:
    """Só consulta o webhook atual; nunca altera."""
    try:
        with urllib.request.urlopen(f"https://api.telegram.org/bot{token}/getWebhookInfo", timeout=15) as r:
            return json.load(r)["result"].get("url", "")
    except urllib.error.HTTPError as e:
        sys.exit(f"O Telegram recusou o token (erro {e.code}). Confira no BotFather, sem revogar.")
    except urllib.error.URLError:
        sys.exit("Sem acesso ao Telegram neste computador.")


async def principal(cmd: str, b: Banco):
    env = ler_env()
    antes = webhook(env["BOT_TOKEN"])
    cli = TelegramClient(str(AQUI / "sessao_bot"), int(env["TG_API_ID"]), env["TG_API_HASH"])
    await cli.start(bot_token=env["BOT_TOKEN"])
    m = Monitor(b, cli, escolher_ia(env.get("ANTHROPIC_API_KEY")))
    try:
        if cmd == "verificar":
            eu = await cli.get_me()
            await asyncio.sleep(5)
            print(f"Conectado como @{eu.username}.")
            print("Webhook da plataforma: " + ("igual a antes." if webhook(env["BOT_TOKEN"]) == antes
                                           else "MUDOU! Pare e confira se o bot ainda vende."))
            print("Agora mande /start no bot e veja se ele responde normalmente.")
        elif cmd == "historico":
            await m.historico()
            m.espera_ia = 2 * ia_local.CARREGAR + 30  # aqui nada mais espera: dá tempo de o modelo abrir
            while await m.rodar_ia():
                pass
        else:
            if not b.meta("inicio"):
                b.set_meta("inicio", int(time.time()))
            b.set_meta("bot", (await cli.get_me()).username or "")
            m.ouvir()
            sinal = asyncio.create_task(m.bater())
            print("Monitorando. Ctrl+C para parar.")
            try:
                await m.ciclo()
            finally:
                sinal.cancel()
                b.set_meta("vivo", 0)
    finally:
        if isinstance(m.ia, ia_local.Local):
            await asyncio.to_thread(m.ia.desligar)
        await cli.disconnect()


def main():
    cmd = sys.argv[1] if len(sys.argv) > 1 else ""
    b = Banco(str(AQUI / "monitor.db"))
    if cmd == "configurar":
        configurar(b)
    elif cmd in ("verificar", "monitorar", "historico"):
        try:
            asyncio.run(principal(cmd, b))
        except KeyboardInterrupt:
            print("\nParado.")
    elif cmd == "vendas" and len(sys.argv) > 2:
        print(relatorio.importar_vendas(b, sys.argv[2]))
    elif cmd == "relatorio":
        saida = AQUI / "relatorio.html"
        saida.write_text(relatorio.gerar(b), encoding="utf-8")
        print("Relatório salvo em", saida)
    elif cmd == "limpar" and len(sys.argv) > 2 and sys.argv[2].isdigit():
        print(b.limpar(int(sys.argv[2])), "mensagens apagadas.")
    else:
        print(__doc__)


if __name__ == "__main__":
    main()
