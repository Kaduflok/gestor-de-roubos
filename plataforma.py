"""Lê as vendas da conta na plataforma. Só consulta: nunca altera nada lá.

A senha digitada no painel vai direto para a plataforma e não é guardada. O acesso que ela devolve
(vale cerca de 7 dias) fica cifrado pelo Windows: só este usuário, neste computador, consegue abrir.
"""
import ctypes
import hashlib
import json
import os
import pathlib
import re
import sqlite3
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime

from banco import Banco


def endereco(arquivo: pathlib.Path) -> str:
    """Endereço da plataforma, na linha PLATAFORMA_URL do .env. Só https: a senha passa por ele."""
    texto = arquivo.read_text("utf-8") if arquivo.exists() else ""
    m = re.search(r"^\s*PLATAFORMA_URL\s*=\s*(https://\S+?)/?\s*$", texto, re.M)
    return m.group(1) if m else ""


BASE = endereco(pathlib.Path(__file__).resolve().parent / ".env")
STATUS = {3: "aprovada", 4: "reembolsada", 5: "aguardando", 11: "med"}
PAGAS = ("aprovada", "reembolsada", "med")  # reembolso e MED só existem depois do pagamento
MOEDA = {0: "USD", 1: "BRL", 2: "EUR", 3: "GBP"}
POR_PAGINA, MAX_PAGINAS = 100, 200
INTERVALO = 60


class Recusado(ValueError):
    """A plataforma não aceitou o acesso; o texto já vai pronto para a tela."""


class _SemDesvio(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *a, **k):
        return None  # seguir um desvio mandaria o acesso para outro endereço


_abrir = urllib.request.build_opener(_SemDesvio).open


def exigir_endereco():
    if not BASE:
        raise Recusado("Falta o endereço da plataforma. Escreva PLATAFORMA_URL=https://... no arquivo .env e abra o painel de novo.")


def _pedir(url, corpo=None, cabecalhos=None):
    with _abrir(urllib.request.Request(url, corpo, cabecalhos or {}), timeout=30) as r:
        return json.load(r)


def pedir_acesso(email: str, senha: str) -> str:
    exigir_endereco()
    corpo = json.dumps({"email": email, "password": senha}).encode()
    try:
        acesso = _pedir(BASE + "/Sellers/login", corpo, {"Content-Type": "application/json"}).get("authToken")
    except urllib.error.HTTPError as e:
        if e.code in (400, 401, 403, 404):
            raise Recusado("A plataforma recusou a entrada. Confira o e-mail e a senha.") from None
        raise Recusado(f"A plataforma não conseguiu atender agora (código {e.code}). Tente mais tarde.") from None
    except (OSError, ValueError, AttributeError):
        raise Recusado("Não consegui falar com a plataforma. Confira a internet.") from None
    if not acesso or not isinstance(acesso, str):
        raise Recusado("A plataforma não devolveu o acesso.")
    return acesso


def buscar(acesso: str, caminho: str, **parametros):
    exigir_endereco()
    try:
        return _pedir(f"{BASE}{caminho}?{urllib.parse.urlencode(parametros)}", None, {"Authorization": "Bearer " + acesso})
    except urllib.error.HTTPError as e:
        if e.code == 401:
            raise Recusado("O acesso à plataforma venceu. Entre de novo.") from None
        raise


class _Blob(ctypes.Structure):
    _fields_ = [("tamanho", ctypes.c_uint32), ("dados", ctypes.POINTER(ctypes.c_char))]


def _cifra(funcao: str, conteudo: bytes) -> bytes:
    """DPAPI do Windows."""
    buffer = ctypes.create_string_buffer(conteudo, len(conteudo))
    entrada, saida = _Blob(len(conteudo), ctypes.cast(buffer, ctypes.POINTER(ctypes.c_char))), _Blob()
    livrar = ctypes.windll.kernel32.LocalFree
    livrar.argtypes = [ctypes.c_void_p]
    if not getattr(ctypes.windll.crypt32, funcao)(ctypes.byref(entrada), None, None, None, None, 1, ctypes.byref(saida)):
        raise Recusado("O Windows não abriu o acesso guardado da plataforma. Entre de novo.")
    try:
        return ctypes.string_at(saida.dados, saida.tamanho)
    finally:
        livrar(saida.dados)


def _hora(texto) -> int | None:
    try:
        return int(datetime.fromisoformat(re.sub(r"\.\d+", "", str(texto)).replace("Z", "+00:00")).timestamp())
    except (ValueError, OSError, OverflowError):
        return None


class Leitor:
    """Lê a plataforma de tempos em tempos e guarda as vendas no banco do painel."""
    pedir_acesso, buscar = staticmethod(pedir_acesso), staticmethod(buscar)  # trocados nos testes

    def __init__(self, caminho_db: str):
        self.db = caminho_db
        self.arquivo = pathlib.Path(caminho_db).resolve().parent / "plataforma_acesso.bin"
        self.trava = threading.RLock()
        self.acordar = threading.Event()
        self.vez = 0  # muda a cada entrada ou saída: leitura começada antes não grava mais
        self.erro, self.lendo, self.vencido, self.completa, self.linha = "", False, False, 0.0, None

    def ligada(self) -> bool:
        return self.arquivo.exists() and not self.vencido

    def entrar(self, email: str, senha: str):
        email = email.strip()
        if not email or not senha:
            raise Recusado("Preencha o e-mail e a senha da plataforma.")
        acesso = self.pedir_acesso(email, senha)
        conta = hashlib.sha256(email.casefold().encode()).hexdigest()[:16]
        novo = self.arquivo.with_suffix(".novo")
        with self.trava:
            novo.write_bytes(_cifra("CryptProtectData", acesso.encode()))  # primeiro o que pode falhar
            self.vez += 1
            b = Banco(self.db)
            try:
                if b.meta("plataforma_conta") not in (None, conta):
                    self.arquivo.unlink(missing_ok=True)  # o acesso da outra conta não pode sobrar com os dados desta
                if b.meta("plataforma_conta") not in (None, conta):
                    self._esquecer(b)  # outra conta: as vendas não podem se misturar
                b.set_meta("plataforma_conta", conta)
            finally:
                b.c.close()
            os.replace(novo, self.arquivo)
            self.erro, self.vencido, self.completa = "", False, 0.0
        self.iniciar()
        self.acordar.set()

    def sair(self):
        with self.trava:
            self.vez += 1
            b = Banco(self.db)
            try:
                self._esquecer(b)
            finally:
                b.c.close()
            self.arquivo.unlink(missing_ok=True)
            self.erro, self.vencido = "", False

    @staticmethod
    def _esquecer(b: Banco):
        with b.c:
            b.c.execute("DELETE FROM plataforma")
            b.c.execute("DELETE FROM meta WHERE chave IN ('plataforma_lida','plataforma_conta')")

    def iniciar(self):
        with self.trava:
            if self.linha is None:
                self.linha = threading.Thread(target=self._vigiar, daemon=True)
                self.linha.start()

    def _vigiar(self):
        while True:
            espera = INTERVALO
            if self.ligada() and not self.ler():
                espera *= 4
            self.acordar.wait(espera)
            self.acordar.clear()

    def ler(self) -> bool:
        """Uma leitura: o ano todo de hora em hora e, no meio, só a última semana."""
        vez = self.vez
        self.lendo = True
        try:
            acesso = _cifra("CryptUnprotectData", self.arquivo.read_bytes()).decode()
            tudo = time.time() - self.completa > 3600
            linhas, inteiro = self._baixar(acesso, 365 if tudo else 7)
            with self.trava:
                if vez != self.vez:
                    return True
                self._gravar(linhas, inteiro)
                self.erro = ""
                if tudo:
                    self.completa = time.time()
            return True
        except Exception as e:
            with self.trava:
                if vez == self.vez:
                    self.vencido = isinstance(e, Recusado)
                    self.erro = (str(e) if isinstance(e, Recusado)
                                 else "O arquivo de dados está em uso. Tento de novo em alguns minutos." if isinstance(e, sqlite3.Error)
                                 else "A plataforma negou a leitura. Tento de novo em alguns minutos. Se continuar, saia da conta e entre de novo."
                                 if getattr(e, "code", 0) == 403
                                 else "A plataforma não respondeu. Tento de novo em alguns minutos." if isinstance(e, OSError)
                                 else "A plataforma respondeu em um formato que não conheço.")
            return False
        finally:
            self.lendo = False

    def _baixar(self, acesso, dias) -> tuple[list, bool]:
        """As vendas do período e se elas vieram até o fim."""
        linhas = []
        for pagina in range(1, MAX_PAGINAS + 1):
            corpo = self.buscar(acesso, "/sellers/seller-purchases", days=dias, pageNumber=pagina, pageSize=POR_PAGINA)
            if "purchases" not in corpo and "transactions" not in corpo:
                raise ValueError("formato")
            lote = (corpo.get("purchases") or corpo).get("transactions") or []
            linhas += lote
            if len(lote) < POR_PAGINA:
                return linhas, True
        return linhas, False

    def _gravar(self, linhas, inteiro):
        prontas = []
        for v in linhas:
            ts = _hora(v.get("dateCreated"))
            if ts is None:
                continue
            # A plataforma não manda um número da venda; estes campos juntos fazem esse papel.
            partes = [v.get(c) for c in ("dateCreated", "buyerUsername", "buyerName", "groupName", "groupPlanDescription")]
            status = STATUS.get(v.get("status"), "outra")
            prontas.append((hashlib.sha256(json.dumps(partes).encode()).hexdigest()[:24], ts, v.get("buyerName") or "",
                            (v.get("buyerUsername") or "").strip().lstrip("@").lower(), (v.get("groupName") or "").strip(),
                            v.get("groupPlanDescription") or "", float(v.get("sellerAmount") or 0),
                            # a plataforma mostra em reais toda venda aprovada; as outras, na moeda do comprador
                            "BRL" if status == "aprovada" else MOEDA.get(v.get("currencyType"), "BRL"), status))
        if linhas and not prontas:
            raise ValueError("nenhuma data legível")
        b = Banco(self.db)
        try:
            with b.c:
                if inteiro and prontas:
                    # se a plataforma mudar o nome do plano ou do cliente, a linha antiga não pode sobrar em dobro
                    b.c.execute("DELETE FROM plataforma WHERE ts>=?", (min(p[1] for p in prontas),))
                b.c.executemany("INSERT OR REPLACE INTO plataforma VALUES(?,?,?,?,?,?,?,?,?)", prontas)
            b.set_meta("plataforma_lida", int(time.time()))
        finally:
            b.c.close()

    def estado(self, b: Banco) -> dict:
        return {"ligada": self.ligada(), "lendo": self.lendo, "erro": self.erro, "lida": b.meta("plataforma_lida")}


def resumo(b: Banco, dias: int, situacao: str) -> dict:
    """Totais do período, sem misturar moedas, e as vendas mais recentes da situação escolhida."""
    if not 1 <= dias <= 365:
        raise ValueError("Escolha de 1 a 365 dias.")
    desde = int(time.time()) - dias * 86400
    totais = {}
    for r in b.q("SELECT status, moeda, COUNT(*) n, SUM(valor) v FROM plataforma WHERE ts>=? GROUP BY status, moeda", desde):
        t = totais.setdefault(r["status"], {"n": 0, "valor": {}})
        t["n"] += r["n"]
        t["valor"][r["moeda"]] = round(r["v"], 2)
    grupo = {"pagas": PAGAS, "aguardando": ("aguardando",), "devolvidas": ("reembolsada", "med")}.get(situacao)
    filtro = f" AND status IN ({','.join('?' * len(grupo))})" if grupo else ""
    vendas = b.q(f"SELECT * FROM plataforma WHERE ts>=?{filtro} ORDER BY ts DESC LIMIT 200", desde, *(grupo or ()))
    return {"totais": totais, "geradas": sum(t["n"] for t in totais.values()),
            "pagas": sum(t["n"] for s, t in totais.items() if s in PAGAS), "vendas": [dict(v) for v in vendas]}
