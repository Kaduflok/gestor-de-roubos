"""IA que roda neste computador (llama-server + um modelo .gguf). Nada do que ela lê sai daqui.
Tenta a placa de vídeo; se não der, usa só o processador até o monitor ser ligado de novo."""
import asyncio
import contextlib
import ctypes
import http.client
import json
import os
import pathlib
import secrets
import socket
import subprocess
import threading
import time
from ctypes import wintypes

PASTA = pathlib.Path(__file__).resolve().parent.parent / "IA local"
CARREGAR = 180  # segundos: o modelo tem alguns GB e o disco pode ser lento
RESPONDER = 180  # sem a placa, só com o processador, uma leitura pode levar dezenas de segundos
OCIOSA = 120  # sem uso por este tempo, desliga e devolve a memória


class Falha(Exception):
    """A IA local não respondeu agora; vale tentar de novo depois."""


class Interrompida(Falha):
    """Desligada de propósito no meio da leitura: não é defeito."""


def achar():
    """(llama-server.exe, modelo.gguf), ou None se falta algum dos dois. Com vários modelos, vale o menor."""
    procurar = lambda nome: [p for p in PASTA.rglob(nome) if "baixados" not in p.relative_to(PASTA).parts]
    try:
        servidor = min(procurar("llama-server.exe"), default=None)
        modelos = [m for m in procurar("*.gguf") if "mmproj" not in m.name.lower() and ".part" not in m.name.lower()]
        return (servidor, min(modelos, key=lambda m: m.stat().st_size)) if servidor and modelos else None
    except OSError:
        return None


# ---------- o Windows encerra o servidor junto com o painel, mesmo se o painel for fechado à força
class _Basico(ctypes.Structure):
    _fields_ = [("PerProcessUserTimeLimit", ctypes.c_int64), ("PerJobUserTimeLimit", ctypes.c_int64),
                ("LimitFlags", wintypes.DWORD), ("MinimumWorkingSetSize", ctypes.c_size_t),
                ("MaximumWorkingSetSize", ctypes.c_size_t), ("ActiveProcessLimit", wintypes.DWORD),
                ("Affinity", ctypes.c_size_t), ("PriorityClass", wintypes.DWORD), ("SchedulingClass", wintypes.DWORD)]


class _Limites(ctypes.Structure):
    _fields_ = [("Basico", _Basico), ("Io", ctypes.c_uint64 * 6), ("ProcessMemoryLimit", ctypes.c_size_t),
                ("JobMemoryLimit", ctypes.c_size_t), ("PeakProcessMemoryUsed", ctypes.c_size_t),
                ("PeakJobMemoryUsed", ctypes.c_size_t)]


def _kernel():
    k = ctypes.WinDLL("kernel32", use_last_error=True)
    k.CreateJobObjectW.argtypes, k.CreateJobObjectW.restype = [ctypes.c_void_p, wintypes.LPCWSTR], wintypes.HANDLE
    k.SetInformationJobObject.argtypes = [wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD]
    k.SetInformationJobObject.restype = wintypes.BOOL
    k.AssignProcessToJobObject.argtypes, k.AssignProcessToJobObject.restype = [wintypes.HANDLE, wintypes.HANDLE], wintypes.BOOL
    k.CloseHandle.argtypes, k.CloseHandle.restype = [wintypes.HANDLE], wintypes.BOOL
    return k


def prender(processo: subprocess.Popen) -> int:
    """Põe o processo em um grupo que o Windows encerra quando este programa acaba. Devolve o grupo."""
    k = _kernel()
    grupo = k.CreateJobObjectW(None, None)
    if not grupo:
        raise ctypes.WinError(ctypes.get_last_error())
    limites = _Limites()
    limites.Basico.LimitFlags = 0x2000  # KILL_ON_JOB_CLOSE
    if not (k.SetInformationJobObject(grupo, 9, ctypes.byref(limites), ctypes.sizeof(limites))
            and k.AssignProcessToJobObject(grupo, int(processo._handle))):
        erro = ctypes.WinError(ctypes.get_last_error())
        k.CloseHandle(grupo)
        raise erro
    return grupo


def soltar(grupo: int):
    """Fecha o grupo; o que ainda estiver rodando nele é encerrado."""
    _kernel().CloseHandle(grupo)


class Local:
    """Liga o servidor quando há o que ler e desliga sozinho depois de um tempo parado."""

    def __init__(self, servidor, modelo):
        self.comando, self.modelo = [str(servidor)], str(modelo)
        self.nome = pathlib.Path(modelo).stem
        self.trava = threading.RLock()  # protege ligar e desligar o processo; nunca é pedida dentro do laço asyncio
        self.fim = threading.Event()    # um por ligação: avisado, aquela ligação acabou
        self.processo = self.grupo = None
        self.porta, self.chave = 0, ""
        self.permitida = True  # o botão de ligar e desligar da tela
        self.carregando, self.lendo, self.erro = False, 0, ""
        self.usada, self.falhas, self.nao_antes, self.sem_placa = 0.0, 0, 0.0, False

    # ---------- situação
    def viva(self) -> bool:
        p = self.processo
        return p is not None and not self.carregando and p.poll() is None

    @property
    def situacao(self) -> str:
        if self.carregando:
            return "carregando"
        if self.lendo:
            return "lendo"
        if self.erro:
            return "erro"
        return "pronta" if self.viva() else "parada"

    # ---------- ligar e desligar
    async def preparar(self, espera: float) -> bool:
        """Manda ligar, se preciso, e espera só um pouco: carregar o modelo segue por conta própria."""
        if not self.permitida:
            return False
        if self.viva():
            return True
        if not self.carregando:
            if time.monotonic() < self.nao_antes:
                return False
            self.fim, self.carregando = threading.Event(), True
            threading.Thread(target=self._cuidar, args=(self.fim,), daemon=True).start()
        prazo = time.monotonic() + espera
        while self.carregando and time.monotonic() < prazo:
            await asyncio.sleep(0.1)
        return self.viva()

    def desligar(self):
        with self.trava:
            self._encerrar(self.fim)

    def permitir(self, sim: bool):
        """Desligar encerra o servidor na hora. Ligar só libera: o modelo abre quando houver o que ler."""
        with self.trava:
            if sim and not self.permitida:
                self.falhas, self.nao_antes, self.sem_placa = 0, 0.0, False
            self.permitida = sim
            if not sim:
                self.desligar()
            self.erro = ""

    def _encerrar(self, fim):
        with self.trava:
            fim.set()
            if self.fim is not fim:
                return  # já existe uma ligação mais nova
            self._matar()
            self.carregando = False

    def _matar(self):
        p, g, self.processo, self.grupo = self.processo, self.grupo, None, None
        if p:
            with contextlib.suppress(OSError, subprocess.TimeoutExpired):
                p.kill()
                p.wait(5)
        if g:
            soltar(g)

    def _cuidar(self, fim):
        """Uma linha de execução por ligação: carrega o modelo, espera ficar sem uso e desliga."""
        try:
            self._carregar(fim)
        except Exception:
            with self.trava:
                if self.fim is fim and not fim.is_set():
                    self.falhas += 1
                    self.nao_antes = time.monotonic() + min(60 * 2 ** self.falhas, 1800)
                    self.erro = "A IA local não abriu. O monitor tenta de novo em alguns minutos."
            self._encerrar(fim)
            return
        while not fim.wait(min(5, OCIOSA / 5)):
            with self.trava:
                if not self.lendo and time.monotonic() - self.usada > OCIOSA:
                    self._encerrar(fim)
        self._encerrar(fim)  # se o aviso de desligar chegou bem no começo, ainda falta limpar a situação

    def _carregar(self, fim):
        """Primeiro com a placa de vídeo; se não abrir, uma vez só com o processador."""
        if not self.sem_placa:
            try:
                return self._tentar(fim)
            except (Falha, OSError):
                with self.trava:
                    if fim.is_set():
                        return
                    self._matar()
                    self.sem_placa = True
        self._tentar(fim)

    def _tentar(self, fim):
        with self.trava:
            if fim.is_set() or not self.permitida:
                fim.set()
                return
            self._abrir()
            processo = self.processo
        prazo = time.monotonic() + CARREGAR
        while not fim.is_set():
            if processo.poll() is not None or time.monotonic() > prazo:
                raise Falha("não abriu")
            if self._no_ar():
                with self.trava:
                    if not fim.is_set():
                        self.usada, self.falhas, self.erro, self.carregando = time.monotonic(), 0, "", False
                return
            fim.wait(0.3)

    def _abrir(self):
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            self.porta = s.getsockname()[1]
        self.chave = secrets.token_urlsafe(32)
        self.processo = subprocess.Popen(
            [*self.comando, "-m", self.modelo, "--host", "127.0.0.1", "--port", str(self.porta), "-c", "4096", "-np", "1",
             "-t", "4", *(["--device", "none", "-ngl", "0"] if self.sem_placa else ["-ngl", "99"]), "--no-webui", "--jinja", "--reasoning-budget", "0"],
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            env={**os.environ, "LLAMA_API_KEY": self.chave},
            creationflags=subprocess.CREATE_NO_WINDOW | subprocess.BELOW_NORMAL_PRIORITY_CLASS)
        self.grupo = prender(self.processo)

    # ---------- conversa com o servidor
    def _pedir(self, metodo, caminho, prazo, corpo=None):
        """Direto no endereço local, sem passar por proxy configurado no Windows."""
        c = http.client.HTTPConnection("127.0.0.1", self.porta, timeout=prazo)
        try:
            c.request(metodo, caminho, corpo, {"Content-Type": "application/json", "Authorization": "Bearer " + self.chave})
            r = c.getresponse()
            return r.status, r.read()
        finally:
            c.close()

    def _no_ar(self) -> bool:
        try:
            return self._pedir("GET", "/health", 5)[0] == 200
        except (OSError, http.client.HTTPException):
            return False

    def perguntar(self, instrucoes: str, texto: str, esquema: dict, maximo=700) -> dict | None:
        """Resposta já no formato pedido. None = resposta que não serve; Falha = tentar depois. Bloqueia: use em uma thread."""
        corpo = json.dumps({
            "messages": [{"role": "system", "content": instrucoes}, {"role": "user", "content": texto}],
            "temperature": 0, "max_tokens": maximo, "stream": False, "chat_template_kwargs": {"enable_thinking": False},
            "response_format": {"type": "json_schema", "json_schema": {"name": "leitura", "strict": True, "schema": esquema}}})
        with self.trava:
            if not self.viva():
                raise Interrompida("desligada") if self.fim.is_set() or not self.permitida else Falha("caiu")
            self.lendo += 1
            fim, processo = self.fim, self.processo
        try:
            status, bruto = self._pedir("POST", "/v1/chat/completions", RESPONDER, corpo.encode())
            if status != 200 and not (status == 400 and b"context" in bruto):
                raise Falha(f"erro {status}")
        except (OSError, http.client.HTTPException, Falha) as e:
            caiu = False
            with contextlib.suppress(subprocess.TimeoutExpired):
                caiu = processo.wait(1) is not None
            with self.trava:  # quem desliga avisa `fim` antes de encerrar o processo
                if fim.is_set():
                    raise Interrompida("desligada") from None
                self.erro = "A IA local não respondeu. O monitor tenta de novo depois."
                self.sem_placa = self.sem_placa or caiu  # caiu lendo: volta só com o processador
            raise Falha(type(e).__name__) from None
        finally:
            with self.trava:
                self.lendo -= 1
                self.usada = time.monotonic()
        with self.trava:
            if not fim.is_set():
                self.erro = ""
        if status != 200:
            return None  # a conversa não coube na memória do modelo
        try:
            escolha = json.loads(bruto)["choices"][0]
            r = json.loads(escolha["message"]["content"]) if escolha["finish_reason"] == "stop" else None
            return r if isinstance(r, dict) else None
        except (ValueError, KeyError, IndexError, TypeError):
            return None
