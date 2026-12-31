"""Motor do painel: guarda as chaves e liga, desliga e verifica o monitor dentro do próprio painel."""
import asyncio
import concurrent.futures
import ctypes
import os
import pathlib
import re
import sqlite3
import threading
import time

import ia_local
from banco import Banco
from checkouts import Verificador
from plataforma import Leitor
from provas import Guarda

CHAVES = {
    "TG_API_ID": (r"\d{1,12}", "O api_id tem só números."),
    "TG_API_HASH": (r"[0-9a-fA-F]{32}", "O api_hash tem 32 letras e números."),
    "BOT_TOKEN": (r"\d{5,}:[\w-]{30,}", "O token do bot tem números, dois pontos e um código comprido."),
    "ANTHROPIC_API_KEY": (r"[\w-]{20,}", "A chave da IA parece incompleta."),
}
OBRIGATORIAS = ("TG_API_ID", "TG_API_HASH", "BOT_TOKEN")
DO_BOT = ("mensagens", "usuarios", "pix", "sinais", "links", "titulos", "entradas", "presenca",
          "leituras_ia", "vendas", "conferidos", "checkouts", "vistas", "provas", "textos_bot")
MANTER = ("meus_grupos", "frases", "versao_confirmou", "recebedores", "ligar_sozinho", "atividades", "acesso_feito",
          "plataforma_lida", "plataforma_conta", "checkouts_pausados", "ia_ligada")  # a conta da plataforma vale para todos os bots
VIVO = 60  # segundos sem sinal até considerar que o monitor parou


class Falha(ValueError):
    """Problema já explicado em português, pronto para aparecer no painel."""


def sessao_recusada(e: BaseException) -> bool:
    return any(c.__name__ in ("UnauthorizedError", "AuthKeyError") for c in type(e).__mro__)


def explicar(e: BaseException) -> str:
    """Nunca repassa o texto original do erro: ele pode trazer o token no endereço."""
    if isinstance(e, Falha):
        return str(e)
    nome = type(e).__name__
    if sessao_recusada(e):
        return "O Telegram encerrou a ligação do bot. Ligue de novo. Se repetir, o token pode ter sido trocado no BotFather."
    if nome in ("ApiIdInvalidError", "ApiIdPublishedFloodError"):
        return "O Telegram recusou o api_id ou o api_hash. Confira os dois em my.telegram.org."
    if nome.startswith("AccessToken"):
        return "O Telegram recusou o token do bot. Confira no BotFather, sem clicar em Revoke."
    if nome == "FloodWaitError":
        return f"O Telegram pediu para esperar {getattr(e, 'seconds', 60)} segundos. Tente de novo depois."
    if isinstance(e, sqlite3.OperationalError):
        return "O arquivo de dados está em uso por outro programa. Feche outras janelas do monitor e tente de novo."
    if isinstance(e, (OSError, asyncio.TimeoutError)):
        return "Sem ligação com o Telegram. Confira a internet."
    return f"Erro inesperado ({nome})."


class Motor:
    def __init__(self, caminho_db: str):
        self.db = caminho_db
        self.pasta = pathlib.Path(caminho_db).resolve().parent
        self.trava = threading.RLock()  # um comando por vez
        self.trava_env = threading.Lock()
        self.trava_ia = threading.Lock()
        self.parando = False
        self.laco = None
        self.situacao, self.erro, self.desde = "desligado", "", 0
        self.verificando = False
        self.tarefa = self.leitura = self.m = self.cli = None
        self.erro_leitura = ""
        self.webhook0 = None
        self.plataforma = Leitor(caminho_db)
        self.checkouts = Verificador(caminho_db)
        self.provas = Guarda(caminho_db)
        self.passageiro, self.nova_tentativa = False, 30
        self.pausa = 5  # tempo para o webhook mudar, se fosse mudar
        self.achada = (float("-inf"), None)  # quando procurou a IA local, e o que achou

    # ---------- chaves
    def env(self) -> dict:
        arq = self.pasta / ".env"
        with self.trava_env:
            texto = arq.read_text("utf-8") if arq.exists() else ""
        pares = (l.split("=", 1) for l in texto.splitlines() if "=" in l)
        return {k.strip(): v.strip() for k, v in pares}

    def faltam(self) -> list[str]:
        env = self.env()
        return [k for k in OBRIGATORIAS if not env.get(k)]

    def salvar_chaves(self, novas: dict):
        novas = {k: str(v).strip() for k, v in novas.items()}
        for k, v in novas.items():
            if k not in CHAVES:
                raise Falha("Chave desconhecida.")
            if not (v == "" and k not in OBRIGATORIAS) and not re.fullmatch(CHAVES[k][0], v, re.ASCII):
                raise Falha(CHAVES[k][1])
        with self.trava:
            antigo = self.env()
            env = {k: v for k, v in {**antigo, **novas}.items() if v}
            if env == antigo:
                return
            ligado = self.situacao in ("ligado", "ligando")
            self.desligar(lembrar=False)
            try:
                if self.fora():
                    raise Falha("O monitor está ligado em outra janela, ou acabou de ser fechado. Feche a outra e espere um minuto.")
                self._trocar_chaves(antigo, env)
                self._gravar("conexao", None)
            finally:
                if ligado:
                    self.ligar()

    def _trocar_chaves(self, antigo: dict, env: dict):
        """Primeiro o que pode falhar; as conversas só saem do banco no fim. Se algo falha, volta tudo."""
        sessao, velha = self.pasta / "sessao_bot.session", self.pasta / "sessao_bot.session.velha"
        numero = lambda e: e.get("BOT_TOKEN", "").split(":")[0]
        guardou = False
        try:
            if any(antigo.get(k) != env.get(k) for k in OBRIGATORIAS) and sessao.exists():
                os.replace(sessao, velha)  # falha aqui se outro programa estiver usando a sessão
                guardou = True
            self._gravar_env(env)
            try:
                if numero(antigo) and numero(antigo) != numero(env):
                    self._separar_bot(numero(antigo))
            except Exception:
                self._gravar_env(antigo)
                raise
        except Exception as e:
            if guardou:
                os.replace(velha, sessao)
            if isinstance(e, OSError):
                raise Falha("Um arquivo do monitor está em uso por outro programa. Nada foi trocado. Feche outras janelas e tente de novo.") from None
            raise
        velha.unlink(missing_ok=True)

    def _gravar_env(self, env: dict):
        novo = self.pasta / ".env.novo"
        novo.unlink(missing_ok=True)
        with os.fdopen(os.open(novo, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w", encoding="utf-8") as f:
            f.write("".join(f"{k}={v}\n" for k, v in env.items()))
        for tentativa in range(10):
            try:
                with self.trava_env:
                    os.replace(novo, self.pasta / ".env")
                return
            except PermissionError:  # antivírus ou cópia de segurança lendo o arquivo
                if tentativa == 9:
                    novo.unlink(missing_ok=True)
                    raise
                time.sleep(0.1)

    def _separar_bot(self, numero: str):
        """Cada bot tem a própria numeração de mensagens: o que era do outro vai para uma cópia."""
        b = Banco(self.db)
        try:
            if b.q("SELECT 1 FROM mensagens UNION ALL SELECT 1 FROM vendas LIMIT 1"):
                destino, n = self.pasta / f"monitor do bot {numero}.db", 2
                while destino.exists():
                    destino, n = self.pasta / f"monitor do bot {numero} ({n}).db", n + 1
                copia = sqlite3.connect(destino)
                try:
                    b.c.backup(copia)
                finally:
                    copia.close()
            with b.c:
                for t in DO_BOT:
                    b.c.execute(f"DELETE FROM {t}")
                b.c.execute(f"DELETE FROM meta WHERE chave NOT IN ({','.join('?' * len(MANTER))})", MANTER)
        finally:
            b.c.close()

    # ---------- anotações no banco
    def _gravar(self, chave, valor):
        b = Banco(self.db)
        try:
            b.set_meta(chave, valor)
        finally:
            b.c.close()

    def _ler(self, chave, padrao=None):
        b = Banco(self.db)
        try:
            return b.meta(chave, padrao)
        finally:
            b.c.close()

    def anotar(self, texto: str):
        try:
            self._gravar("atividades", [[int(time.time()), texto], *(self._ler("atividades", []))][:20])
        except sqlite3.OperationalError:
            pass  # é só o histórico da tela

    def fora(self) -> bool:
        """O monitor está ligado em outra janela?"""
        return self.situacao not in ("ligado", "ligando") and time.time() - self._ler("vivo", 0) < VIVO

    # ---------- comandos (chamados pelo servidor)
    def _pedir(self, tarefa, espera):
        if not self.laco:
            self.laco = asyncio.new_event_loop()
            threading.Thread(target=self.laco.run_forever, daemon=True).start()
        acabou = threading.Event()

        async def acompanhar():
            try:
                return await tarefa
            finally:
                acabou.set()
        futuro = asyncio.run_coroutine_threadsafe(acompanhar(), self.laco)
        try:
            return futuro.result(espera)
        except concurrent.futures.TimeoutError:
            if futuro.done():
                raise
            futuro.cancel()  # não pode seguir escondida usando a mesma sessão
            acabou.wait(30)
            raise Falha("Demorou demais e foi cancelado. Confira a internet e tente de novo.") from None

    def ligar(self):
        with self.trava:
            if self.situacao in ("ligado", "ligando"):
                return
            if self.faltam():
                raise Falha("Faltam chaves. Preencha em Ajustes.")
            self._gravar("ligar_sozinho", True)
            self.situacao, self.erro, self.parando = "ligando", "", False

            async def iniciar():
                if self.tarefa and not self.tarefa.done():  # estava só esperando para tentar de novo
                    self.tarefa.cancel()
                    await asyncio.wait({self.tarefa}, timeout=5)
                self.tarefa = asyncio.create_task(self._manter())
            try:
                self._pedir(iniciar(), 10)
            except Exception as e:
                self.situacao, self.erro = "erro", explicar(e)
                raise

    def desligar(self, lembrar=True):
        with self.trava:
            if lembrar:
                self._gravar("ligar_sozinho", False)

            async def parar():
                self.parando = True
                if self.tarefa and not self.tarefa.done():
                    self.tarefa.cancel()
                    await asyncio.wait({self.tarefa}, timeout=20)
                    if not self.tarefa.done():
                        raise Falha("O monitor está demorando para desligar. Tente de novo.")
            if self.laco:
                self._pedir(parar(), 30)
            self.situacao, self.erro = "desligado", ""

    def retomar(self):
        """Ao abrir o painel, volta a ligar se estava ligado quando foi fechado."""
        try:
            if self._ler("ligar_sozinho") and not self.faltam():
                self.ligar()
        except Exception as e:  # o painel precisa abrir de qualquer jeito
            self.situacao, self.erro = "erro", explicar(e)

    def verificar(self) -> dict:
        with self.trava:
            if self.faltam():
                raise Falha("Faltam chaves. Preencha em Ajustes.")
            if self.situacao == "ligando":
                raise Falha("O monitor ainda está ligando. Espere um instante.")
            if self.fora():
                raise Falha("O monitor está ligado em outra janela, ou acabou de ser fechado. Espere um minuto.")
            self.verificando = True
            try:
                r = {"quando": int(time.time()), "itens": self._pedir(self._verificar(), 200)}
            finally:
                self.verificando = False
            self._gravar("conexao", r)
            self.anotar("Conexão verificada" if all(i["certo"] for i in r["itens"]) else "Conexão verificada, com algo para conferir")
            return r

    def ligar_ia(self, ligar: bool):
        """Vale na hora, sem religar o monitor, e continua valendo depois de fechar o painel."""
        with self.trava_ia:
            self._gravar("ia_ligada", bool(ligar))  # antes de olhar o monitor: se ele estiver ligando agora, já lê a escolha nova
            m = self.m
            if not m:
                return
            if ligar:
                m.adiadas = {}
                if not m.ia:  # a chave tinha sido recusada, ou a IA foi instalada depois
                    import monitor
                    m.ia = monitor.escolher_ia(self.env().get("ANTHROPIC_API_KEY"))
            if isinstance(m.ia, ia_local.Local):
                m.ia.permitir(bool(ligar))

    def ler_antigas(self, ler: bool):
        with self.trava:
            if self.situacao != "ligado":
                raise Falha("Ligue o monitor para ler as mensagens antigas.")

            async def mudar():
                andando = self.leitura and not self.leitura.done()
                if ler and not andando:
                    if not self.m.b.meta("primeiro_id"):
                        raise Falha("Mande /start no seu bot e espere alguns segundos. Depois tente de novo.")
                    self.erro_leitura = ""
                    self.leitura = asyncio.create_task(self._ler_antigas())
                elif not ler and andando:
                    self.leitura.cancel()
                    await asyncio.wait({self.leitura}, timeout=10)
            self._pedir(mudar(), 20)

    # ---------- dentro do laço
    @staticmethod
    def _webhook(token):
        import monitor
        try:
            return monitor.webhook(token)
        except SystemExit as e:
            raise Falha(str(e)) from None

    def _cliente(self, env):
        from telethon import TelegramClient
        return TelegramClient(str(self.pasta / "sessao_bot"), int(env["TG_API_ID"]), env["TG_API_HASH"])

    async def _conectar(self, env):
        antes = await asyncio.to_thread(self._webhook, env["BOT_TOKEN"])
        cli = self._cliente(env)
        try:
            await asyncio.wait_for(cli.start(bot_token=env["BOT_TOKEN"]), 60)
        except BaseException:
            await cli.disconnect()
            raise
        return cli, antes

    async def _esperar_outro(self, b):
        """Um sinal recente pode ser de outra janela ou do painel que acabou de fechar."""
        visto = b.meta("vivo", 0)
        while time.time() - visto < VIVO:
            await asyncio.sleep(2)
            agora = b.meta("vivo", 0)
            if agora == 0:
                return
            if agora != visto:
                raise Falha("O monitor já está ligado em outra janela. Feche a outra e ligue aqui.")

    async def _manter(self):
        """Se a internet cair e o monitor parar, tenta ligar de novo sozinho."""
        while True:
            self.passageiro = False
            await self._rodar()
            if self.parando or not self.passageiro:
                return
            while True:
                await asyncio.sleep(self.nova_tentativa)
                if self.trava.acquire(blocking=False):  # ocupado: o usuário está mexendo no painel agora
                    try:
                        self.situacao, self.erro = "ligando", ""
                    finally:
                        self.trava.release()
                    break

    @staticmethod
    def _acordado(sim: bool):
        """Com o monitor ligado, o Windows não suspende o computador por falta de uso. A tela pode apagar."""
        if hasattr(ctypes, "windll"):
            ctypes.windll.kernel32.SetThreadExecutionState(0x80000001 if sim else 0x80000000)

    async def _rodar(self):
        b = cli = None
        vigias, recusada, ia = [], False, None
        try:
            b = Banco(self.db)
            await self._esperar_outro(b)
            monitor = await asyncio.to_thread(__import__, "monitor")
            env = self.env()
            numero = env["BOT_TOKEN"].split(":")[0]
            if b.meta("dono") not in (None, numero):
                self._separar_bot(b.meta("dono"))  # a troca foi feita por fora do painel
            b.set_meta("dono", numero)
            cli, self.webhook0 = await self._conectar(env)
            b.set_meta("bot", (await cli.get_me()).username or "")
            if not b.meta("inicio"):
                b.set_meta("inicio", int(time.time()))
            ia = await asyncio.to_thread(monitor.escolher_ia, env.get("ANTHROPIC_API_KEY"))
            m = monitor.Monitor(b, cli, ia)
            m.avisar = lambda *a, **k: None
            m.ouvir()
            vigias = [asyncio.create_task(self._bater(b)), asyncio.create_task(self._religar(cli))]
            self.m, self.cli, self.desde, self.situacao = m, cli, int(time.time()), "ligado"
            self.anotar("Monitor ligado")
            self._acordado(True)
            while True:
                try:
                    await m.ciclo()
                except asyncio.CancelledError:
                    if self.parando:
                        raise
                    await asyncio.sleep(5)  # foi a queda da conexão que cancelou o pedido, não o usuário
        except asyncio.CancelledError:
            if not self.parando:
                self.erro, self.passageiro = "A ligação com o Telegram caiu. Tento de novo em instantes.", True
        except Exception as e:
            self.erro, recusada = explicar(e), sessao_recusada(e)
            self.passageiro = not recusada and (isinstance(e, (OSError, asyncio.TimeoutError)) or "Sem acesso ao Telegram" in str(e))
            self.anotar("O monitor parou: " + self.erro)
        finally:
            self._acordado(False)
            if self.leitura:
                vigias.append(self.leitura)
            for t in vigias:
                t.cancel()
            await asyncio.gather(*vigias, return_exceptions=True)
            estava = self.m is not None
            ia = self.m.ia if estava else ia  # a tela pode ter trocado
            self.m = self.cli = self.leitura = None
            if isinstance(ia, ia_local.Local):
                await asyncio.to_thread(ia.desligar)
            try:
                if b and estava:
                    b.set_meta("vivo", 0)
            except sqlite3.OperationalError:
                pass  # o sinal vence sozinho em um minuto
            try:
                if cli:
                    await cli.disconnect()
                if recusada:  # sem isto, ligar de novo usaria a mesma sessão recusada
                    (self.pasta / "sessao_bot.session").unlink(missing_ok=True)
            except Exception:
                pass
            if b:
                b.c.close()
            if estava and not self.erro:
                self.anotar("Monitor desligado")
            self.situacao = "erro" if self.erro else "desligado"

    @staticmethod
    async def _bater(b):
        while True:
            try:
                b.set_meta("vivo", int(time.time()))
            except sqlite3.OperationalError:
                pass  # banco ocupado: tenta na próxima
            await asyncio.sleep(15)

    @staticmethod
    async def _religar(cli):
        """Depois de uma queda longa a biblioteca desiste de reconectar; aqui ela tenta de novo."""
        while True:
            await asyncio.sleep(15)
            if not cli.is_connected():
                try:
                    await cli.connect()
                except Exception:
                    pass  # tenta de novo na próxima volta

    async def _ler_antigas(self):
        try:
            await self.m.historico()
            self.anotar("Mensagens antigas lidas")
        except Exception as e:
            self.erro_leitura = explicar(e) + " A leitura continua de onde parou."

    async def _verificar(self) -> list[dict]:
        env, itens = self.env(), []

        def item(nome, texto, certo=True):
            itens.append({"nome": nome, "texto": texto, "certo": certo})

        temporario = self.situacao != "ligado"
        cli = None
        try:
            if temporario:
                cli, antes = await self._conectar(env)
            else:
                cli, antes = self.cli, self.webhook0
            eu = await asyncio.wait_for(cli.get_me(), 30)
            item("Telegram", f"Conectado como @{eu.username}")
            if temporario:
                await asyncio.sleep(self.pausa)
            depois = await asyncio.to_thread(self._webhook, env["BOT_TOKEN"])
            if depois != antes:
                item("Webhook da plataforma", "Mudou. Mande /start no bot e veja se ele ainda vende", False)
            elif depois:
                item("Webhook da plataforma", "Igual a antes. Mande /start no bot para confirmar que ele responde")
            else:
                item("Webhook da plataforma", "O bot não usa webhook, e nada mudou")
        except Exception as e:
            item("Webhook da plataforma" if itens else "Telegram", explicar(e), False)
        finally:
            if temporario and cli:
                await cli.disconnect()
        item("IA", *await self._ver_ia(env.get("ANTHROPIC_API_KEY")))
        b = Banco(self.db)
        try:
            meus = b.meta("meus_grupos", [])
            vistos = {r[0].casefold() for r in b.q("SELECT DISTINCT titulo FROM entradas")}
        finally:
            b.c.close()
        sem = [g for g in meus if g.casefold() not in vistos]
        if not meus:
            item("Seus grupos", "Nenhum grupo informado. Links de outros grupos não são apontados", False)
        elif sem:
            item("Seus grupos", "Ainda sem nenhuma entrada vista: " + ", ".join(sem) + ". Confira o nome e se o bot é administrador", False)
        else:
            item("Seus grupos", "Todos já tiveram entradas vistas")
        return itens

    async def _ver_ia(self, chave):
        if not self._ler("ia_ligada", True):
            return "Desligada em Ajustes", True
        usando = self.m and self.m.ia
        if isinstance(usando, ia_local.Local):
            return (usando.erro, False) if usando.erro else (f"Local ({usando.nome}). Nada sai deste computador", True)
        if achada := await asyncio.to_thread(ia_local.achar):
            nome = achada[1].stem
            return (f"Local ({nome}) encontrada. Desligue e ligue o monitor para usar" if self.m
                    else f"Local ({nome}) pronta para usar. Nada sai deste computador"), True
        if not chave:
            return "Nenhuma IA configurada. Os relatos dos clientes não são lidos", True
        if self.m and not self.m.ia:
            return "Parou: chave recusada ou crédito esgotado", False
        import anthropic
        import ia
        try:
            async with anthropic.AsyncAnthropic(api_key=chave, timeout=20, max_retries=1) as c:
                await c.models.retrieve(ia.MODELO)
        except (anthropic.AuthenticationError, anthropic.PermissionDeniedError):
            return "Chave recusada. Troque em Ajustes", False
        except anthropic.APIError:
            return "Sem resposta agora. O monitor tenta de novo sozinho", False
        return "Chave aceita", True

    # ---------- o que a tela mostra
    def _estado_ia(self, b: Banco, env: dict) -> dict:
        m = self.m
        usando = m and m.ia
        if usando:
            local, nome = isinstance(usando, ia_local.Local), getattr(usando, "nome", "")
        else:
            if time.monotonic() - self.achada[0] > 30:  # a tela pergunta a cada 3 segundos; o disco é lento
                self.achada = time.monotonic(), ia_local.achar()
            local, nome = bool(self.achada[1]), self.achada[1][1].stem if self.achada[1] else ""
        erro, situacao, ligada = "", "parada", b.meta("ia_ligada", True)
        if not ligada:
            pass
        elif local and m:
            situacao, erro = usando.situacao, usando.erro
        elif usando:
            situacao = "lendo" if m.lendo_ia else "pronta"
        elif m and env.get("ANTHROPIC_API_KEY"):
            situacao, erro = "erro", "A Anthropic recusou a chave ou o crédito acabou."
        # cada cliente conta uma vez só: na fila, se há texto novo; sem leitura, se a IA não conseguiu ler algum
        n = b.q("SELECT COALESCE(SUM(a=0),0) na_fila, COALESCE(SUM(a>0 AND z=2),0) sem_leitura, COALESCE(SUM(a>0 AND z<2),0) lidas FROM"
                " (SELECT MIN(ia) a, MAX(ia) z FROM mensagens WHERE do_bot=0 AND length(texto)>3 AND texto NOT LIKE '/%' GROUP BY user_id)")[0]
        return {"ligada": ligada, "tipo": "local" if local else "anthropic" if env.get("ANTHROPIC_API_KEY") else "nenhuma",
                "modelo": nome if local else "", "situacao": situacao, "erro": erro, **dict(n)}

    def estado(self, b: Banco) -> dict:
        env = self.env()
        fim = lambda k: env[k][-2:] if env.get(k) else ""
        primeiro = b.meta("primeiro_id", 0)
        ate = b.meta("historico_ate") or primeiro
        cli = self.cli
        return {
            "situacao": "fora" if self.fora() else self.situacao, "erro": self.erro, "desde": self.desde,
            "conectado": bool(cli and cli.is_connected()), "verificando": self.verificando,
            "bot": b.meta("bot", ""), "primeira_mensagem": bool(primeiro),
            "leitura": {"total": max(primeiro - 1, 0), "faltam": max(ate - 1, 0), "erro": self.erro_leitura,
                        "andando": bool(self.leitura and not self.leitura.done())},
            "conexao": b.meta("conexao"), "frases": b.meta("frases", []), "acesso_feito": bool(b.meta("acesso_feito") or b.meta("inicio")), "atividades": b.meta("atividades", []),
            "chaves": {k: fim(k) for k in CHAVES}, "faltam": self.faltam(),
            "plataforma": self.plataforma.estado(b), "checkouts": self.checkouts.estado(b), "provas": self.provas.estado(b),
                "sem_copiar": int(time.time() - m.copiado) if (m := self.m) else 0,
            "ia": self._estado_ia(b, env),
            "grupos": b.meta("meus_grupos", []), "recebedores": b.meta("recebedores", []),
        }
